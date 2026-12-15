"""Non-LLM Baselines Runner across JOB (113q), TPC-H (22q), and STATS-CEB (146q).

Baselines supported (--baseline):
  pg_default    : Unmodified PostgreSQL 16 (warm-up + 3 timed runs, median)
  pg_dp         : PostgreSQL with exhaustive DP join search (join_collapse_limit=20, from_collapse_limit=20)
  bao_oracle    : 49-arm theoretical upper bound over PG's 6 binary join/scan switches (plan-hash deduplicated + arm_latencies.jsonl)
  llmsteer      : LLMSteer (Akioyamen et al., 2024) — 10-fold CV PCA + RBF-SVM over SQL embeddings + Bao arm latencies
  random_hints  : Budget-matched K-round random valid pg_hint_plan search (proves LLM reasoning > blind search)
  dta           : Non-LLM greedy HypoPG -> *_eval index advisor (DatabaseTuningAdvisor)
  rule_rewriter : Deterministic rule-based SQL rewriter (IN->EXISTS / ANY(ARRAY) / CTE pushdown) with equivalence check
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import itertools
import json
import os
import random
import re
import subprocess
import sys
import time
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

import psycopg
from dotenv import load_dotenv
from psycopg.rows import dict_row

from postgres_mcp.advisory import cleanup_orphan_eval_indexes
from postgres_mcp.advisory import evaluate_real_indexes
from postgres_mcp.advisory import evaluate_sql_rewrite
from postgres_mcp.advisory import explain_with_hints
from postgres_mcp.advisory.ground_truth import valid_ground_truth
from postgres_mcp.index.dta_calc import DatabaseTuningAdvisor
from postgres_mcp.sql import DbConnPool
from postgres_mcp.sql import SqlDriver

ROOT = Path(__file__).resolve().parents[2]
BENCHMARKS = ROOT / "benchmarks"
GT_DIR = ROOT / "results" / "cache" / "ground_truth"
OUT_ROOT = ROOT / "results" / "baselines"

BAO_FLAGS = [
    "enable_hashjoin",
    "enable_mergejoin",
    "enable_nestloop",
    "enable_seqscan",
    "enable_indexscan",
    "enable_indexonlyscan",
]


def git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except Exception:
        return "unknown"


def pg_url(db: str, password: str) -> str:
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "postgres")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


def load_queries(benchmark: str, subset: list[str] | None = None) -> list[tuple[str, str]]:
    qdir = BENCHMARKS / benchmark / "queries"
    qs = [(p.stem, p.read_text(encoding="utf-8")) for p in sorted(qdir.glob("*.sql"))]
    if subset:
        want = set(subset)
        qs = [(q, s) for q, s in qs if q in want]
    return qs


def extract_aliases(sql: str) -> list[str]:
    """Extract table aliases from FROM / JOIN clauses (returns base table name if unaliased)."""
    aliases: list[str] = []
    # Match: FROM/JOIN table [AS] alias
    for m in re.finditer(
        r"\b(?:FROM|JOIN|,)\s+([a-zA-Z_][a-zA-Z0-9_]*)(?:\s+(?:AS\s+)?([a-zA-Z_][a-zA-Z0-9_]*))?",
        sql,
        flags=re.IGNORECASE,
    ):
        tbl, al = m.group(1), m.group(2)
        kw = {"WHERE", "ON", "JOIN", "INNER", "LEFT", "RIGHT", "FULL", "CROSS", "GROUP", "ORDER", "HAVING", "LIMIT", "UNION", "AND", "OR", "SELECT", "SET"}
        if tbl.upper() in kw:
            continue
        chosen = al if (al and al.upper() not in kw) else tbl
        if chosen not in aliases:
            aliases.append(chosen)
    return aliases


def timed_explain(cur: psycopg.Cursor, sql: str, timeout_ms: int, warmup: int, runs: int, extra_sets: list[str] | None = None) -> tuple[float | None, float | None, bool]:
    clean = sql.strip().rstrip(";")
    try:
        with cur.connection.transaction():
            cur.execute("SET LOCAL TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            for stmt in (extra_sets or []):
                cur.execute(stmt)
            for _ in range(warmup):
                cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {clean}")
                cur.fetchone()
            lats: list[float] = []
            cost: float | None = None
            for _ in range(runs):
                cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {clean}")
                pj = cur.fetchone()[0][0]
                lats.append(float(pj["Execution Time"]))
                cost = float(pj["Plan"].get("Total Cost", 0.0))
            lats.sort()
            return round(lats[len(lats) // 2], 3), cost, False
    except Exception as exc:
        if "timeout" in str(exc).lower() or "canceling" in str(exc).lower():
            return float(timeout_ms), None, True
        raise


def run_pg_baseline(benchmark: str, db: str, password: str, mode: str, timeout_s: int, out_path: Path, subset: list[str] | None, resume: bool) -> None:
    done = set()
    if resume and out_path.exists():
        done = {json.loads(l)["query_id"] for l in out_path.read_text(encoding="utf-8").splitlines() if l.strip()}
    extra = ["SET LOCAL join_collapse_limit = 20", "SET LOCAL from_collapse_limit = 20"] if mode == "pg_dp" else []
    commit = git_commit()
    run_id = out_path.parent.name
    queries = load_queries(benchmark, subset)
    if resume and queries and all(qid in done for qid, _ in queries):
        print(f"=== {run_id} already complete ({len(done)}/{len(queries)}q), skipping ===")
        return
    print(f"=== {run_id} ({len(queries)}q, timeout={timeout_s}s) ===")
    with psycopg.connect(pg_url(db, password)) as conn, out_path.open("a" if resume else "w", encoding="utf-8") as fh:
        with conn.cursor() as cur:
            for qid, sql in queries:
                if qid in done:
                    continue
                lat, cost, to = timed_explain(cur, sql, timeout_s * 1000, warmup=1, runs=3, extra_sets=extra)
                rec = {
                    "run_id": run_id, "git_commit": commit, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "benchmark": benchmark, "query_id": qid, "method_id": mode, "round_index": 0,
                    "proposed_action": "; ".join(extra) if extra else None, "action_valid": True,
                    "estimated_cost": cost, "execution_latency_ms": lat, "timed_out": to,
                    "llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                }
                fh.write(json.dumps(rec) + "\n")
                fh.flush()
                print(f"  [{qid:6s}] {lat:9.1f} ms {'[TO]' if to else ''}")


def run_bao_oracle(benchmark: str, db: str, password: str, timeout_s: int, out_path: Path, subset: list[str] | None, resume: bool) -> None:
    done = set()
    if resume and out_path.exists():
        done = {json.loads(l)["query_id"] for l in out_path.read_text(encoding="utf-8").splitlines() if l.strip()}
    # 49 non-empty flag arms (at least one join & one scan enabled)
    arms: list[dict[str, bool]] = []
    for bits in itertools.product([True, False], repeat=6):
        cfg = dict(zip(BAO_FLAGS, bits))
        if any(cfg[f] for f in BAO_FLAGS[:3]) and any(cfg[f] for f in BAO_FLAGS[3:]):
            arms.append(cfg)
    commit = git_commit()
    run_id = out_path.parent.name
    queries = load_queries(benchmark, subset)
    if resume and queries and all(qid in done for qid, _ in queries):
        print(f"=== {run_id} already complete ({len(done)}/{len(queries)}q), skipping ===")
        return
    arm_path = out_path.parent / "arm_latencies.jsonl"
    print(f"=== {run_id} ({len(queries)}q x {len(arms)} arms, plan-dedup + arm_latencies.jsonl) ===")
    mode = "a" if resume else "w"
    with psycopg.connect(pg_url(db, password)) as conn, out_path.open(mode, encoding="utf-8") as fh, arm_path.open(mode, encoding="utf-8") as afh:
        with conn.cursor() as cur:
            for qid, sql in queries:
                if qid in done:
                    continue
                clean = sql.strip().rstrip(";")
                seen_hashes: dict[str, tuple[float, str]] = {}
                default_ms: float | None = None
                best_ms: float = float(timeout_s * 1000)
                best_arm = "default"
                arm_rows: list[dict[str, Any]] = []
                for idx, cfg in enumerate(arms):
                    sets = [f"SET LOCAL {k} = {'on' if v else 'off'}" for k, v in cfg.items()]
                    disabled = ",".join(f"no_{k.replace('enable_', '')}" for k, v in cfg.items() if not v) or "default"
                    # Fast EXPLAIN plan hash deduplication
                    try:
                        with conn.transaction():
                            cur.execute("SET LOCAL TRANSACTION READ ONLY")
                            for s in sets:
                                cur.execute(s)
                            cur.execute(f"EXPLAIN (FORMAT JSON) {clean}")
                            plan_struct = cur.fetchone()[0][0]["Plan"]
                    except Exception:
                        continue
                    def _strip_costs(node: Any) -> Any:
                        if isinstance(node, dict):
                            return {k: _strip_costs(v) for k, v in node.items() if k in ("Node Type", "Relation Name", "Alias", "Index Name", "Join Type", "Plans")}
                        if isinstance(node, list):
                            return [_strip_costs(x) for x in node]
                        return node
                    ph = hashlib.md5(json.dumps(_strip_costs(plan_struct), sort_keys=True).encode()).hexdigest()
                    if ph in seen_hashes:
                        lat = seen_hashes[ph][0]
                    else:
                        if idx == 0 or default_ms is None:
                            lat, _, _ = timed_explain(cur, sql, timeout_s * 1000, warmup=1, runs=1, extra_sets=sets)
                        else:
                            # Fast bad-arm short-circuit: if single warm-up already exceeds 1.25x best_ms (or cap), skip redundant 2nd run
                            cap_ms = int(min(timeout_s * 1000, max(5_000, best_ms * 2.0)))
                            w_lat, _, w_to = timed_explain(cur, sql, cap_ms, warmup=0, runs=1, extra_sets=sets)
                            if w_to or w_lat is None or w_lat > best_ms * 1.25:
                                lat = w_lat if w_lat is not None else float(cap_ms)
                            else:
                                lat, _, _ = timed_explain(cur, sql, cap_ms, warmup=0, runs=1, extra_sets=sets)
                        lat = lat if lat is not None else float(timeout_s * 1000)
                        seen_hashes[ph] = (lat, disabled)
                    if idx == 0:
                        default_ms = lat
                    if lat < best_ms:
                        best_ms = lat
                        best_arm = disabled
                    arm_rows.append({
                        "query_id": qid, "arm_index": idx, "arm_label": disabled,
                        "execution_latency_ms": round(float(lat), 3),
                    })
                for ar in arm_rows:
                    afh.write(json.dumps(ar) + "\n")
                afh.flush()
                rec = {
                    "run_id": run_id, "git_commit": commit, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "benchmark": benchmark, "query_id": qid, "method_id": "bao_oracle", "round_index": 0,
                    "proposed_action": best_arm, "action_valid": True,
                    "default_latency_ms": default_ms, "execution_latency_ms": best_ms,
                    "unique_plans_tested": len(seen_hashes), "timed_out": best_ms >= timeout_s * 1000,
                    "llm_calls": 0, "prompt_tokens": 0, "completion_tokens": 0,
                }
                fh.write(json.dumps(rec) + "\n")
                fh.flush()
                print(f"  [{qid:6s}] {default_ms:8.1f} -> {best_ms:8.1f} ms ({default_ms/max(best_ms,0.01):5.2f}x) | uniq={len(seen_hashes)} | {best_arm}")


def run_llmsteer(
    benchmark: str,
    out_path: Path,
    bao_arm_jsonl: str | None,
    embed_model: str,
    folds: int,
    seed: int,
    resume: bool,
) -> None:
    """LLMSteer baseline (Akioyamen et al., 2024): PCA + RBF-SVM 10-fold CV over SQL embeddings & Bao arm latencies."""
    from collections import defaultdict
    import numpy as np
    from sklearn.decomposition import PCA
    from sklearn.metrics import accuracy_score
    from sklearn.metrics import precision_score
    from sklearn.metrics import recall_score
    from sklearn.metrics import roc_auc_score
    from sklearn.model_selection import KFold
    from sklearn.pipeline import make_pipeline
    from sklearn.preprocessing import StandardScaler
    from sklearn.svm import SVC

    queries = load_queries(benchmark, None)
    run_id = out_path.parent.name
    if resume and out_path.exists():
        done = {json.loads(l)["query_id"] for l in out_path.read_text(encoding="utf-8").splitlines() if l.strip()}
        if queries and done == {qid for qid, _ in queries} and (out_path.parent / "summary.json").exists():
            summary = json.loads((out_path.parent / "summary.json").read_text(encoding="utf-8"))
            if summary.get("cv_protocol") != "leakage_free_nested_arm_selection_kfold" or summary.get("embed_model") != embed_model:
                raise ValueError(f"{run_id}: existing LLMSteer protocol or embedding model differs")
            print(f"=== {run_id} already complete ({len(done)}/{len(queries)}q), skipping ===")
            return

    if bao_arm_jsonl:
        arm_path = Path(bao_arm_jsonl)
    else:
        arm_path = OUT_ROOT / f"bao_oracle_{benchmark}" / "arm_latencies.jsonl"
    if not arm_path.exists():
        raise FileNotFoundError(f"Missing Bao per-arm latencies file: {arm_path}. Run --baseline bao_oracle --benchmark {benchmark} first.")

    by_q: dict[str, dict[int, tuple[str, float]]] = defaultdict(dict)
    for line in arm_path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            row = json.loads(line)
            by_q[row["query_id"]][int(row["arm_index"])] = (row["arm_label"], float(row["execution_latency_ms"]))

    query_ids = sorted(by_q.keys())
    sql_map = dict(queries)
    if set(query_ids) != set(sql_map) or any(0 not in arms for arms in by_q.values()):
        raise ValueError(f"{arm_path}: expected a default arm for every workload query")
    sqls = [sql_map[qid] for qid in query_ids]

    complete_arm_ids = [
        arm_id
        for arm_id in sorted({a for m in by_q.values() for a in m if a != 0})
        if all(arm_id in by_q[q] for q in query_ids)
    ]
    if not complete_arm_ids:
        raise RuntimeError(f"No complete alternative Bao arm found across all {len(query_ids)} queries in {arm_path}.")

    pg_ms = np.array([by_q[q][0][1] for q in query_ids], dtype=np.float64)
    print(f"=== {run_id} ({len(query_ids)}q, {len(complete_arm_ids)} candidate arms, leakage-free {folds}-fold nested CV) ===")

    cache_path = ROOT / "results" / "cache" / f"{benchmark}_embeddings_{embed_model}.npz"
    if cache_path.exists():
        data = np.load(cache_path, allow_pickle=True)
        if list(data["query_ids"]) == query_ids and str(data["model"]) == embed_model:
            X = np.asarray(data["embeddings"], dtype=np.float32)
            print(f"Loaded cached embeddings from {cache_path}")
        else:
            X = None
    else:
        X = None

    if X is None:
        if not os.environ.get("GEMINI_API_KEY"):
            raise RuntimeError("Missing GEMINI_API_KEY and no cached embeddings file found.")
        from google import genai

        client = genai.Client()
        vecs: list[list[float]] = []
        for i in range(0, len(sqls), 20):
            batch = sqls[i : i + 20]
            for attempt in range(5):
                try:
                    resp = client.models.embed_content(model=embed_model, contents=batch)
                    break
                except Exception as exc:
                    if "429" in str(exc) or "RESOURCE_EXHAUSTED" in str(exc):
                        time.sleep(30 * (attempt + 1))
                    else:
                        raise
            for emb in resp.embeddings:
                vecs.append(list(emb.values))
        X = np.asarray(vecs, dtype=np.float32)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        np.savez(cache_path, query_ids=np.asarray(query_ids), model=embed_model, embeddings=X)
        print(f"Computed and cached {X.shape} embeddings to {cache_path}")

    n_splits = min(folds, len(query_ids))
    kf = KFold(n_splits=n_splits, shuffle=True, random_state=seed)
    oof_pred = np.zeros(len(query_ids), dtype=int)
    oof_score = np.zeros(len(query_ids), dtype=np.float64)
    alt_ms = np.zeros(len(query_ids), dtype=np.float64)
    y = np.zeros(len(query_ids), dtype=int)
    chosen_arm_ids: list[int] = [0] * len(query_ids)
    chosen_arm_labels: list[str] = [""] * len(query_ids)
    fold_arms: list[dict[str, Any]] = []

    for fold_idx, (train_idx, test_idx) in enumerate(kf.split(X)):
        # Select alternative arm strictly on training fold to prevent test-set leakage.
        train_qids = [query_ids[i] for i in train_idx]
        fold_arm = min(
            complete_arm_ids,
            key=lambda a: sum(min(by_q[q][0][1], by_q[q][a][1]) for q in train_qids),
        )
        fold_label = by_q[train_qids[0]][fold_arm][0]
        fold_arms.append({"fold": fold_idx, "arm_index": fold_arm, "arm_label": fold_label})

        train_alt = np.array([by_q[query_ids[i]][fold_arm][1] for i in train_idx], dtype=np.float64)
        y_train = (train_alt < pg_ms[train_idx]).astype(int)
        test_alt = np.array([by_q[query_ids[i]][fold_arm][1] for i in test_idx], dtype=np.float64)
        alt_ms[test_idx] = test_alt
        y[test_idx] = (test_alt < pg_ms[test_idx]).astype(int)
        for i in test_idx:
            chosen_arm_ids[i] = fold_arm
            chosen_arm_labels[i] = fold_label

        if 0 < int(y_train.sum()) < len(y_train):
            n_comp = min(50, len(train_idx) - 1, X.shape[1])
            clf = make_pipeline(
                StandardScaler(),
                PCA(n_components=n_comp, random_state=seed),
                SVC(kernel="rbf", C=1.0, class_weight="balanced", probability=True, random_state=seed),
            )
            clf.fit(X[train_idx], y_train)
            oof_pred[test_idx] = clf.predict(X[test_idx])
            oof_score[test_idx] = clf.predict_proba(X[test_idx])[:, 1]
        else:
            const_cls = int(y_train[0]) if len(y_train) else 0
            oof_pred[test_idx] = const_cls
            oof_score[test_idx] = float(const_cls)

    steer_ms = np.where(oof_pred == 1, alt_ms, pg_ms)
    opt_binary_ms = np.minimum(pg_ms, alt_ms)
    modal_arm = max({f["arm_index"] for f in fold_arms}, key=lambda a: sum(1 for f in fold_arms if f["arm_index"] == a))
    modal_label = next(f["arm_label"] for f in fold_arms if f["arm_index"] == modal_arm)
    commit = git_commit()

    with out_path.open("w", encoding="utf-8") as fh:
        for i, qid in enumerate(query_ids):
            fh.write(json.dumps({
                "run_id": run_id, "git_commit": commit, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                "benchmark": benchmark, "query_id": qid, "method_id": "llmsteer_baseline", "round_index": 0,
                "proposed_action": chosen_arm_labels[i] if oof_pred[i] == 1 else "default",
                "fold_alt_arm_index": chosen_arm_ids[i],
                "fold_alt_arm_label": chosen_arm_labels[i],
                "action_valid": True,
                "execution_latency_ms": round(float(steer_ms[i]), 3),
                "pg_default_latency_ms": round(float(pg_ms[i]), 3),
                "alt_latency_ms": round(float(alt_ms[i]), 3),
                "true_label": int(y[i]), "pred_label": int(oof_pred[i]), "pred_prob": round(float(oof_score[i]), 4),
                "timed_out": False, "llm_calls": 1, "prompt_tokens": 0, "completion_tokens": 0,
            }) + "\n")

    summary = {
        "run_id": run_id, "git_commit": commit, "benchmark": benchmark, "method_id": "llmsteer_baseline",
        "cv_protocol": "leakage_free_nested_arm_selection_kfold",
        "embed_model": embed_model, "alt_arm_index": modal_arm, "alt_arm_label": modal_label,
        "fold_alt_arms": fold_arms,
        "query_count": len(query_ids),
        "pg_default_total_s": round(float(pg_ms.sum()) / 1000.0, 3),
        "llmsteer_total_s": round(float(steer_ms.sum()) / 1000.0, 3),
        "binary_optimal_total_s": round(float(opt_binary_ms.sum()) / 1000.0, 3),
        "accuracy": round(float(accuracy_score(y, oof_pred)), 4),
        "precision": round(float(precision_score(y, oof_pred, zero_division=0)), 4),
        "recall": round(float(recall_score(y, oof_pred, zero_division=0)), 4),
        "auroc": round(float(roc_auc_score(y, oof_score)), 4) if len(set(y)) > 1 else None,
    }
    (out_path.parent / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(f"  Summary: pg_default={summary['pg_default_total_s']}s -> llmsteer={summary['llmsteer_total_s']}s (acc={summary['accuracy']}, auroc={summary['auroc']})")


async def run_random_hints(benchmark: str, db: str, password: str, fixed_k: int, timeout_s: int, skip_fast_ms: float, out_path: Path, subset: list[str] | None, resume: bool, seed: int = 42) -> None:
    rng = random.Random(seed)
    done_by_q: dict[str, dict[int, dict[str, Any]]] = {}
    if resume and out_path.exists():
        for l in out_path.read_text(encoding="utf-8").splitlines():
            if l.strip():
                r = json.loads(l)
                done_by_q.setdefault(r["query_id"], {})[r["round_index"]] = r
    pool = DbConnPool(pg_url(db, password))
    await pool.pool_connect()
    commit = git_commit()
    run_id = out_path.parent.name
    queries = load_queries(benchmark, subset)
    print(f"=== {run_id} ({len(queries)}q x K={fixed_k} random valid hints, seed={seed}) ===")
    try:
        with out_path.open("a" if resume else "w", encoding="utf-8") as fh:
            for qid, sql in queries:
                prev = done_by_q.get(qid, {})
                if 0 in prev:
                    r0 = prev[0]
                    base_ms = float(r0["execution_latency_ms"])
                    base_to = bool(r0.get("timed_out"))
                    if skip_fast_ms > 0 and not base_to and base_ms <= skip_fast_ms:
                        continue
                else:
                    with psycopg.connect(pg_url(db, password)) as c0:
                        with c0.cursor() as cur0:
                            base_ms, base_cost, base_to = timed_explain(cur0, sql, timeout_s * 1000, warmup=1, runs=1)
                    base_ms = base_ms or float(timeout_s * 1000)
                    fh.write(json.dumps({
                        "run_id": run_id, "git_commit": commit, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        "benchmark": benchmark, "query_id": qid, "method_id": "random_hints", "round_index": 0,
                        "proposed_action": None, "action_valid": True, "estimated_cost": base_cost,
                        "execution_latency_ms": base_ms, "timed_out": base_to,
                    }) + "\n")
                    fh.flush()
                    if skip_fast_ms > 0 and not base_to and base_ms <= skip_fast_ms:
                        continue
                aliases = extract_aliases(sql)
                best_ms = min(
                    [base_ms]
                    + [
                        float(pr["execution_latency_ms"])
                        for ri, pr in prev.items()
                        if ri > 0 and pr.get("action_valid") and not pr.get("timed_out") and pr.get("execution_latency_ms") is not None
                    ]
                )
                for r in range(1, fixed_k + 1):
                    parts: list[str] = []
                    if len(aliases) >= 2:
                        perm = list(aliases)
                        rng.shuffle(perm)
                        parts.append(f"Leading({' '.join(perm)})")
                        jtype = rng.choice(["HashJoin", "MergeJoin", "NestLoop", "NoNestLoop"])
                        pair = rng.sample(aliases, 2)
                        parts.append(f"{jtype}({pair[0]} {pair[1]})")
                    if aliases and rng.random() < 0.5:
                        stype = rng.choice(["SeqScan", "IndexScan", "BitmapScan", "NoSeqScan"])
                        parts.append(f"{stype}({rng.choice(aliases)})")
                    hint_str = f"/*+ {' '.join(parts)} */"
                    # Replay the original seeded draws, including fully completed queries.
                    if r in prev:
                        if prev[r].get("proposed_action") != hint_str:
                            raise ValueError(f"{qid} round {r}: random hints differ. Check the original seed and workload.")
                        continue
                    cap_ms = int(min(timeout_s * 1000, max(15_000, best_ms * 2.5))) if not base_to else timeout_s * 1000
                    try:
                        await explain_with_hints(pool, sql, hint_str, analyze=True, timeout_ms=cap_ms)
                        res = await explain_with_hints(pool, sql, hint_str, analyze=True, timeout_ms=cap_ms)
                        hr = res["hint_report"]
                        valid = bool(hr.get("used")) and not hr.get("errors")
                        lat = res["execution_time_ms"]
                        to = False
                        if valid and lat is not None and lat < best_ms:
                            best_ms = lat
                    except Exception as exc:
                        valid = False
                        to = "timeout" in str(exc).lower()
                        lat = float(cap_ms) if to else None
                    fh.write(json.dumps({
                        "run_id": run_id, "git_commit": commit, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        "benchmark": benchmark, "query_id": qid, "method_id": "random_hints", "round_index": r,
                        "proposed_action": hint_str, "action_valid": valid, "execution_latency_ms": lat, "timed_out": to,
                    }) + "\n")
                    fh.flush()
                print(f"  [{qid:6s}] {base_ms:8.1f} -> {best_ms:8.1f} ms ({base_ms/max(best_ms,0.01):5.2f}x)")
    finally:
        await pool.close()


async def run_dta(benchmark: str, db: str, eval_db: str, password: str, timeout_s: int, out_path: Path, subset: list[str] | None, resume: bool) -> None:
    done = set()
    if resume and out_path.exists():
        done = {json.loads(l)["query_id"] for l in out_path.read_text(encoding="utf-8").splitlines() if l.strip()}
    pool = DbConnPool(pg_url(db, password))
    eval_pool = DbConnPool(pg_url(eval_db, password))
    await pool.pool_connect()
    await eval_pool.pool_connect()
    await cleanup_orphan_eval_indexes(eval_pool)
    driver = SqlDriver(conn=pool)
    commit = git_commit()
    run_id = out_path.parent.name
    queries = load_queries(benchmark, subset)
    print(f"=== {run_id} ({len(queries)}q, Greedy DTA -> {eval_db}) ===")
    try:
        with out_path.open("a" if resume else "w", encoding="utf-8") as fh:
            for qid, sql in queries:
                if qid in done:
                    continue
                with psycopg.connect(pg_url(db, password)) as c0:
                    with c0.cursor() as cur0:
                        base_ms, base_cost, base_to = timed_explain(cur0, sql, timeout_s * 1000, warmup=1, runs=1)
                base_ms = base_ms or float(timeout_s * 1000)
                dta = DatabaseTuningAdvisor(driver, budget_mb=10_000, min_time_improvement=0.05)
                try:
                    session = await dta.analyze_workload(query_list=[sql], max_index_size_mb=10_000)
                    if session.error:
                        print(f"  [WARN] DTA error on {qid}: {session.error}")
                    recs = [
                        {"table": rec.table, "columns": list(rec.columns), "using": getattr(rec, "using", "btree") or "btree"}
                        for rec in (session.recommendations or [])[:3]
                    ]
                except Exception as exc:
                    print(f"  [WARN] DTA exception on {qid}: {exc}")
                    recs = []
                best_ms = base_ms
                best_to = base_to
                if recs:
                    try:
                        ev = await evaluate_real_indexes(eval_pool, sql, recs, warmup_runs=1, timed_runs=1, timeout_ms=timeout_s * 1000)
                        if ev["median_execution_ms"] < best_ms:
                            best_ms = ev["median_execution_ms"]
                            best_to = False
                    except Exception as exc:
                        print(f"  [WARN] DTA eval exception on {qid}: {exc}")
                fh.write(json.dumps({
                    "run_id": run_id, "git_commit": commit, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "benchmark": benchmark, "query_id": qid, "method_id": "dta", "round_index": 0,
                    "proposed_action": recs, "action_valid": True, "default_latency_ms": base_ms,
                    "execution_latency_ms": best_ms, "timed_out": best_to,
                }) + "\n")
                fh.flush()
                print(f"  [{qid:6s}] {base_ms:8.1f} -> {best_ms:8.1f} ms ({base_ms/max(best_ms,0.01):5.2f}x) | idxs={len(recs)}")
    finally:
        await pool.close()
        await eval_pool.close()


def _rule_rewrite_candidates(sql: str) -> list[tuple[str, str]]:
    """Deterministic classic SQL rewrite rules: (rule_name, candidate_sql)."""
    cands: list[tuple[str, str]] = []
    # Rule 1: Convert IN ('a', 'b', ...) lists to = ANY(ARRAY[...]) (often enables better Bitmap/Index plans)
    r1 = re.sub(r"\bIN\s*\(([^()]*'[^()]*)\)", r"= ANY(ARRAY[\1])", sql, flags=re.IGNORECASE)
    if r1 != sql:
        cands.append(("in_to_any_array", r1))
    # Rule 2: Convert CTE `WITH x AS (` -> `WITH x AS MATERIALIZED (` and `NOT MATERIALIZED`
    if re.search(r"\bWITH\b", sql, flags=re.IGNORECASE):
        r2a = re.sub(r"\bAS\s*\(", "AS MATERIALIZED (", sql, count=1, flags=re.IGNORECASE)
        r2b = re.sub(r"\bAS\s*\(", "AS NOT MATERIALIZED (", sql, count=1, flags=re.IGNORECASE)
        if r2a != sql:
            cands.append(("cte_materialized", r2a))
        if r2b != sql:
            cands.append(("cte_not_materialized", r2b))
    # Rule 3: Simple subquery decorrelation hint via OFFSET 0 barrier removal or explicit CROSS/INNER normalization
    if re.search(r"\bOR\b", sql, flags=re.IGNORECASE) and not re.search(r"\bUNION\b", sql, flags=re.IGNORECASE):
        # Convert `col = 'a' OR col = 'b'` -> `col IN ('a', 'b')`
        r3 = re.sub(
            r"([a-zA-Z0-9_.]+)\s*=\s*('[^']*')\s+OR\s+\1\s*=\s*('[^']*')",
            r"\1 IN (\2, \3)",
            sql,
            flags=re.IGNORECASE,
        )
        if r3 != sql:
            cands.append(("or_to_in", r3))
    return cands


async def run_rule_rewriter(benchmark: str, db: str, password: str, timeout_s: int, out_path: Path, subset: list[str] | None, resume: bool) -> None:
    gt_path = GT_DIR / f"{benchmark}.json"
    gt = json.loads(gt_path.read_text(encoding="utf-8"))
    queries = load_queries(benchmark, subset)
    for qid, sql in queries:
        if not valid_ground_truth(gt.get(qid), sql):
            raise ValueError(f"{gt_path}: missing or invalid ground truth for {qid}")
    done = set()
    if resume and out_path.exists():
        done = {json.loads(l)["query_id"] for l in out_path.read_text(encoding="utf-8").splitlines() if l.strip()}
    pool = DbConnPool(pg_url(db, password))
    await pool.pool_connect()
    commit = git_commit()
    run_id = out_path.parent.name
    print(f"=== {run_id} ({len(queries)}q, Deterministic Rule-Based Rewriter) ===")
    try:
        with out_path.open("a" if resume else "w", encoding="utf-8") as fh:
            for qid, sql in queries:
                if qid in done:
                    continue
                with psycopg.connect(pg_url(db, password)) as c0:
                    with c0.cursor() as cur0:
                        base_ms, _, base_to = timed_explain(cur0, sql, timeout_s * 1000, warmup=1, runs=1)
                base_ms = base_ms or float(timeout_s * 1000)
                best_ms = base_ms
                best_rule: str | None = None
                gt_e = gt.get(qid)
                if gt_e and gt_e.get("rows") is not None:
                    for rname, csql in _rule_rewrite_candidates(sql):
                        cap_ms = int(min(timeout_s * 1000, max(15_000, best_ms * 2.5))) if not base_to else timeout_s * 1000
                        try:
                            ev = await evaluate_sql_rewrite(pool, csql, expected_rows=gt_e["rows"], check_order=bool(gt_e.get("check_order")), timeout_ms=cap_ms)
                            if ev["equivalent"] and ev["median_execution_ms"] is not None and ev["median_execution_ms"] < best_ms * 0.98:
                                best_ms = ev["median_execution_ms"]
                                best_rule = rname
                        except Exception:
                            continue
                fh.write(json.dumps({
                    "run_id": run_id, "git_commit": commit, "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                    "benchmark": benchmark, "query_id": qid, "method_id": "rule_rewriter", "round_index": 0,
                    "proposed_action": best_rule, "action_valid": True, "default_latency_ms": base_ms,
                    "execution_latency_ms": best_ms, "timed_out": best_ms >= timeout_s * 1000,
                }) + "\n")
                fh.flush()
                print(f"  [{qid:6s}] {base_ms:8.1f} -> {best_ms:8.1f} ms ({base_ms/max(best_ms,0.01):5.2f}x) | rule={best_rule}")
    finally:
        await pool.close()


def main() -> None:
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    load_dotenv(ROOT / ".env")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    ap = argparse.ArgumentParser(description="Non-LLM Baselines Runner")
    ap.add_argument("--baseline", required=True, choices=["pg_default", "pg_dp", "bao_oracle", "llmsteer", "random_hints", "dta", "rule_rewriter"])
    ap.add_argument("--benchmark", required=True, choices=["job", "tpch", "stats_ceb"])
    ap.add_argument("--fixed-rounds", type=int, default=20)
    ap.add_argument("--skip-fast-ms", type=float, default=50.0)
    ap.add_argument("--timeout-s", type=int, default=180)
    ap.add_argument("--bao-arm-jsonl", default=None, help="Optional explicit arm_latencies.jsonl for llmsteer")
    ap.add_argument("--embed-model", default="gemini-embedding-001")
    ap.add_argument("--folds", type=int, default=10)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--queries", nargs="*", default=None)
    ap.add_argument("--run-id", default=None)
    ap.add_argument("--resume", action="store_true")
    args = ap.parse_args()

    db_map = {"job": "imdb", "tpch": "tpch", "stats_ceb": "stats_ceb"}
    eval_map = {"tpch": "tpch_eval", "stats_ceb": "stats_ceb_eval"}
    db = db_map[args.benchmark]
    default_id = f"{args.baseline}_{args.benchmark}_k{args.fixed_rounds}" if args.baseline == "random_hints" else f"{args.baseline}_{args.benchmark}"
    run_id = args.run_id or default_id
    out_dir = OUT_ROOT / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / "queries.jsonl"

    if args.baseline in ("pg_default", "pg_dp"):
        run_pg_baseline(args.benchmark, db, password, args.baseline, args.timeout_s, out_path, args.queries, args.resume)
    elif args.baseline == "bao_oracle":
        run_bao_oracle(args.benchmark, db, password, args.timeout_s, out_path, args.queries, args.resume)
    elif args.baseline == "llmsteer":
        run_llmsteer(args.benchmark, out_path, args.bao_arm_jsonl, args.embed_model, args.folds, args.seed, args.resume)
    elif args.baseline == "random_hints":
        asyncio.run(run_random_hints(args.benchmark, db, password, args.fixed_rounds, args.timeout_s, args.skip_fast_ms, out_path, args.queries, args.resume, seed=args.seed))
    elif args.baseline == "dta":
        asyncio.run(run_dta(args.benchmark, db, eval_map[args.benchmark], password, args.timeout_s, out_path, args.queries, args.resume))
    elif args.baseline == "rule_rewriter":
        asyncio.run(run_rule_rewriter(args.benchmark, db, password, args.timeout_s, out_path, args.queries, args.resume))


if __name__ == "__main__":
    main()
