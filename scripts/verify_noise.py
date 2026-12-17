"""Post-Hoc Interleaved Paired A/B Noise Verifier for DB & LLM Optimization Runs.

Methodology grounded in:
  - Hoefler & Belli (SC '15): interleaved A/B execution + non-parametric CIs
  - Raasveldt et al. (DBTest @ SIGMOD '18): warm-up separation, repeated runs, medians
  - Maricq et al. (OSDI '18, CONFIRM): non-normal latencies, median CIs, Wilcoxon rank tests
  - Li et al. (LLM-R2, PVLDB '24) & Sun et al. (R-Bot, PVLDB '25): 5x runs dropping min/max

Usage:
  uv run python -u scripts/verify_noise.py --input results/experiments/<run_id>/queries.jsonl --pairs 5 --resume
  uv run python scripts/verify_noise.py --knees-only --input results/verified/<run_id>/verified_curves_k1_20.json
  uv run python scripts/verify_noise.py --compare-gains --input results/experiments/<run_id>/queries.jsonl
  uv run python -u scripts/verify_noise.py --self-test
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import random
import statistics
import sys
from collections import defaultdict
from contextlib import closing
from datetime import datetime
from datetime import timezone
from pathlib import Path
from typing import Any

import psycopg
from dotenv import load_dotenv

from postgres_mcp.advisory.advisor_tools import format_and_validate_index_ddl
from postgres_mcp.advisory.advisor_tools import normalize_hint_block
from postgres_mcp.advisory.advisor_tools import validate_readonly_select

ROOT = Path(__file__).resolve().parents[1]
BENCHMARKS = ROOT / "benchmarks"
OUT_ROOT = ROOT / "results" / "verified"


def pg_url(db: str, password: str) -> str:
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "postgres")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


def trimmed_mean(xs: list[float]) -> float:
    """Drop single min and max when len >= 3 (LLM-R2 / R-Bot 5-run protocol), else mean."""
    if not xs:
        return 0.0
    s = sorted(xs)
    core = s[1:-1] if len(s) >= 3 else s
    return sum(core) / len(core)


def quantile_linear(xs: list[float], q: float) -> float:
    s = sorted(xs)
    if len(s) == 1:
        return s[0]
    pos = q * (len(s) - 1)
    lo = int(math.floor(pos))
    hi = min(len(s) - 1, lo + 1)
    frac = pos - lo
    return s[lo] * (1.0 - frac) + s[hi] * frac


def mad(xs: list[float]) -> float:
    med = statistics.median(xs)
    return statistics.median([abs(x - med) for x in xs])


def iqr(xs: list[float]) -> float:
    return quantile_linear(xs, 0.75) - quantile_linear(xs, 0.25)


def cv_pct(xs: list[float]) -> float:
    if len(xs) < 2:
        return 0.0
    mu = statistics.mean(xs)
    if mu <= 0:
        return 0.0
    return 100.0 * statistics.stdev(xs) / mu


def paired_bootstrap_ci(
    base_runs: list[float],
    best_runs: list[float],
    n_resamples: int = 10_000,
    seed: int = 42,
) -> tuple[float, float]:
    """Non-parametric 95% percentile bootstrap CI on paired speedup ratio median(Base)/median(Best)."""
    rng = random.Random(seed)
    n = min(len(base_runs), len(best_runs))
    if n == 0:
        return (1.0, 1.0)
    ratios: list[float] = []
    for _ in range(n_resamples):
        idxs = [rng.randrange(n) for _ in range(n)]
        b_med = statistics.median([base_runs[i] for i in idxs])
        o_med = statistics.median([best_runs[i] for i in idxs])
        ratios.append(b_med / max(o_med, 1e-6))
    ratios.sort()
    return (round(ratios[int(0.025 * n_resamples)], 4), round(ratios[int(0.975 * n_resamples)], 4))


def wilcoxon_signed_rank(base_vals: list[float], opt_vals: list[float]) -> dict[str, Any]:
    """Two-sided paired Wilcoxon signed-rank test (exact DP for n<=25 without ties, tie-corrected normal approx otherwise)."""
    diffs = [b - o for b, o in zip(base_vals, opt_vals) if abs(b - o) > 1e-9]
    n = len(diffs)
    if n == 0:
        return {"n_nonzero": 0, "w_plus": 0.0, "w_minus": 0.0, "p_value": 1.0, "method": "none"}

    # Assign average ranks to |d|
    indexed = sorted(enumerate(diffs), key=lambda kv: abs(kv[1]))
    ranks = [0.0] * n
    tie_groups: list[int] = []
    i = 0
    while i < n:
        j = i + 1
        while j < n and abs(abs(indexed[j][1]) - abs(indexed[i][1])) <= 1e-9:
            j += 1
        avg_r = (i + 1 + j) / 2.0
        for k in range(i, j):
            ranks[indexed[k][0]] = avg_r
        if j - i > 1:
            tie_groups.append(j - i)
        i = j

    w_plus = sum(r for r, d in zip(ranks, diffs) if d > 0)
    w_minus = sum(r for r, d in zip(ranks, diffs) if d < 0)
    w_stat = min(w_plus, w_minus)

    # Exact DP when n <= 25 and no ties
    if n <= 25 and not tie_groups:
        max_sum = n * (n + 1) // 2
        dp = [0] * (max_sum + 1)
        dp[0] = 1
        for r in range(1, n + 1):
            for s in range(max_sum, r - 1, -1):
                dp[s] += dp[s - r]
        tail = sum(dp[: int(round(w_stat)) + 1])
        p_val = min(1.0, 2.0 * tail / (2**n))
        return {"n_nonzero": n, "w_plus": w_plus, "w_minus": w_minus, "p_value": round(p_val, 6), "method": "exact"}

    mu = n * (n + 1) / 4.0
    var = n * (n + 1) * (2 * n + 1) / 24.0 - sum(t**3 - t for t in tie_groups) / 48.0
    if var <= 0:
        return {"n_nonzero": n, "w_plus": w_plus, "w_minus": w_minus, "p_value": 1.0, "method": "normal_degenerate"}
    z = max(0.0, abs(w_plus - mu) - 0.5) / math.sqrt(var)
    p_val = math.erfc(z / math.sqrt(2.0))
    return {"n_nonzero": n, "w_plus": w_plus, "w_minus": w_minus, "z": round(z, 4), "p_value": round(p_val, 6), "method": "normal_approx"}


def _exec_timed(cur: psycopg.Cursor, sql: str, timeout_ms: int, extra_sets: list[str] | None = None) -> tuple[float, bool]:
    clean = sql.strip().rstrip(";")
    try:
        with cur.connection.transaction():
            cur.execute("SET LOCAL TRANSACTION READ ONLY")
            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_ms)}")
            for st in (extra_sets or []):
                cur.execute(st)
            cur.execute(f"EXPLAIN (ANALYZE, FORMAT JSON) {clean}")
            pj = cur.fetchone()[0][0]
            return float(pj["Execution Time"]), False
    except Exception as exc:
        if "timeout" in str(exc).lower() or "canceling" in str(exc).lower():
            return float(timeout_ms), True
        raise


def _load_best_actions(jsonl_path: Path) -> tuple[str, str, str, dict[str, dict[str, Any]]]:
    """Parse any baseline or Phase A-D queries.jsonl into per-query {base_ms, best_ms, best_action, ...}."""
    by_q: dict[str, list[dict[str, Any]]] = defaultdict(list)
    benchmark = ""
    phase = ""
    method_id = ""
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        by_q[rec["query_id"]].append(rec)
        benchmark = benchmark or rec.get("benchmark", "")
        phase = phase or rec.get("phase", "")
        method_id = method_id or rec.get("method_id", "")

    if not by_q:
        raise ValueError(f"No completed queries in {jsonl_path}")
    summary: dict[str, dict[str, Any]] = {}
    for qid, rows in sorted(by_q.items()):
        rows.sort(key=lambda x: x.get("round_index", 0))
        r0 = rows[0]
        if any((r.get("benchmark"), r.get("phase", ""), r.get("method_id", "")) != (benchmark, phase, method_id)
               or r.get("round_index") != i for i, r in enumerate(rows)):
            raise ValueError(f"Mixed run or non-contiguous rounds for {qid}")
        if phase and "settings" in r0:
            config = r0["settings"]
            skipped = not r0["timed_out"] and config["skip_fast_ms"] > 0 and r0["execution_latency_ms"] <= config["skip_fast_ms"]
            if len(rows) != (1 if skipped else config["fixed_rounds"] + 1):
                raise ValueError(f"Incomplete input for {qid}. Resume the experiment before verification.")
        if method_id == "llmsteer_baseline":
            base_ms = float(r0["pg_default_latency_ms"])
            best_ms = float(r0["execution_latency_ms"])
            # Replay every non-default prediction, including original regressions.
            best_action = r0["proposed_action"] if r0["proposed_action"] != "default" else None
            base_to = base_ms >= (60000 if benchmark == "stats_ceb" else 180000)
            best_to = bool(r0.get("timed_out"))
        elif method_id in ("bao_oracle", "dta", "rule_rewriter"):
            base_ms = float(r0.get("default_latency_ms") or r0["execution_latency_ms"])
            best_ms = float(r0["execution_latency_ms"])
            best_action = r0.get("proposed_action") if best_ms < base_ms * 0.98 else None
            base_to = base_ms >= (60000 if benchmark == "stats_ceb" else 180000)
            best_to = bool(r0.get("timed_out"))
        elif method_id == "pg_dp":
            base_ms = float(r0["execution_latency_ms"])
            best_ms = base_ms
            best_action = r0.get("proposed_action")
            base_to = bool(r0.get("timed_out"))
            best_to = base_to
        else:
            # Multi-round format (Phase A/B/C/D or random_hints)
            base_ms = float(r0["execution_latency_ms"])
            base_to = bool(r0.get("timed_out"))
            best_ms = base_ms
            best_to = base_to
            best_action = None
            for rec in rows[1:]:
                lat = rec.get("execution_latency_ms")
                if rec.get("action_valid") and not rec.get("timed_out") and lat is not None and float(lat) < best_ms * 0.98:
                    best_ms = float(lat)
                    best_action = rec.get("proposed_action")
                    best_to = False
        summary[qid] = {
            "base_ms": base_ms,
            "best_ms": best_ms,
            "best_action": best_action,
            "base_to": base_to,
            "best_to": best_to,
            "claimed_improved": (best_action is not None) and (best_ms < base_ms * 0.95 or (base_to and not best_to)),
        }
    kind = f"phase_{phase}" if phase else method_id
    return benchmark, kind, jsonl_path.parent.name, summary


def _prepare_opt_execution(kind: str, sql: str, action: Any) -> tuple[str, list[str], list[dict[str, Any]]]:
    """Return (opt_sql, extra_sets, indexes_to_build) for the winning action."""
    if action is None:
        return sql, [], []
    if kind in ("phase_A", "random_hints"):
        hint_block = normalize_hint_block(str(action))
        return f"{hint_block}\n{sql.strip().rstrip(';')}", ["SET LOCAL pg_hint_plan.enable_hint = on"], []
    if kind in ("phase_B", "dta"):
        return sql, [], list(action) if isinstance(action, list) else []
    if kind == "phase_C":
        idxs = list(action.get("indexes") or []) if isinstance(action, dict) else []
        h = str(action.get("hints") or "").strip() if isinstance(action, dict) else ""
        if h:
            return f"{normalize_hint_block(h)}\n{sql.strip().rstrip(';')}", ["SET LOCAL pg_hint_plan.enable_hint = on"], idxs
        return sql, [], idxs
    if kind == "phase_D":
        return validate_readonly_select(str(action)), [], []
    if kind == "pg_dp":
        sets = [s.strip() for s in str(action).split(";") if s.strip()]
        return sql, sets, []
    if kind in ("bao_oracle", "llmsteer_baseline"):
        if str(action) == "default":
            return sql, [], []
        flags = str(action).split(",")
        allowed = {"no_hashjoin", "no_mergejoin", "no_nestloop", "no_seqscan", "no_indexscan", "no_indexonlyscan"}
        if not set(flags) <= allowed:
            raise ValueError(f"Unknown planner arm: {action}")
        sets = [f"SET LOCAL enable_{tok[3:]} = off" for tok in flags]
        return sql, sets, []
    if kind == "rule_rewriter":
        # Lazy import to avoid circular dependency
        sys.path.insert(0, str(ROOT / "scripts" / "baselines"))
        from run_baselines import _rule_rewrite_candidates  # type: ignore

        for rname, csql in _rule_rewrite_candidates(sql):
            if rname == str(action):
                return validate_readonly_select(csql), [], []
        raise ValueError(f"Cannot reconstruct rewrite {action}")
    raise ValueError(f"Unsupported run kind: {kind}")


def measure_candidates(
    benchmark,
    kind,
    run_id,
    source_hash,
    sql_by_q,
    targets,
    timeout_ms,
    pairs,
    *,
    reusable_timeout_baselines: dict[str, dict[str, Any]] | None = None,
):
    """Measure each supplied (query ID, recommendation) with the same paired protocol."""
    load_dotenv(ROOT / ".env")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    db_map = {"job": "imdb", "tpch": "tpch", "stats_ceb": "stats_ceb"}
    eval_map = {"tpch": "tpch_eval", "stats_ceb": "stats_ceb_eval"}
    db_name = db_map[benchmark]
    eval_db = eval_map.get(benchmark)
    needs_eval = kind in ("phase_B", "phase_C", "dta")
    if needs_eval and not eval_db:
        raise RuntimeError(f"Run kind '{kind}' requires *_eval DB, none configured for '{benchmark}'.")

    with psycopg.connect(pg_url(db_name, password)) as base_conn:
        eval_conn = psycopg.connect(pg_url(eval_db, password)) if needs_eval and eval_db else None
        try:
            with base_conn.cursor() as base_cur:
                eval_cur = eval_conn.cursor() if eval_conn else None
                for qid, info in targets:
                    sql = sql_by_q[qid]
                    action = info["best_action"]
                    opt_sql, extra_sets, idxs = _prepare_opt_execution(kind, sql, action)
                    prior_to = (reusable_timeout_baselines or {}).get(qid)
                    reuse_to = (
                        prior_to is not None
                        and action is not None
                        and prior_to.get("baseline_timeouts") == pairs
                        and len(prior_to.get("base_runs_ms") or []) == pairs
                        and min(prior_to["base_runs_ms"]) >= timeout_ms
                    )
                    created_names: list[str] = []
                    analyzed_tables: set[str] = set()
                    try:
                        # Materialize winning index(es) once on *_eval for interleaved pairs
                        if idxs and eval_cur is not None:
                            eval_conn.autocommit = True  # type: ignore[union-attr]
                            for spec in idxs:
                                tbl = str(spec["table"]).strip().lower()
                                cols = [str(c).strip() for c in spec["columns"]]
                                using = str(spec.get("using", "btree")).strip().lower()
                                where = spec.get("where")
                                h = hashlib.md5(f"{tbl}:{cols}:{using}:{where}".encode()).hexdigest()[:10]
                                iname = f"tmp_adv_idx_{h}"
                                ddl = format_and_validate_index_ddl(iname, tbl, cols, using=using, where=where)
                                eval_cur.execute(f"DROP INDEX IF EXISTS {iname}")
                                eval_cur.execute(ddl)
                                created_names.append(iname)
                                analyzed_tables.add(tbl)
                            for tbl in sorted(analyzed_tables):
                                eval_cur.execute(f"ANALYZE {tbl}")
                            eval_conn.autocommit = False  # type: ignore[union-attr]

                        opt_cursor = eval_cur if (idxs and eval_cur is not None) else base_cur
                        base_runs: list[float] = []
                        best_runs: list[float] = []
                        base_tos = 0
                        best_tos = 0
                        if reuse_to:
                            base_runs = [round(float(x), 3) for x in prior_to["base_runs_ms"]]
                            base_tos = int(prior_to["baseline_timeouts"])
                            # 1 warm-up + N fresh timed Opt runs against proven N/N timeout baseline
                            _exec_timed(opt_cursor, opt_sql, timeout_ms, extra_sets=extra_sets)
                            for _ in range(pairs):
                                o_lat, o_to = _exec_timed(opt_cursor, opt_sql, timeout_ms, extra_sets=extra_sets)
                                best_runs.append(round(o_lat, 3))
                                best_tos += int(o_to)
                        else:
                            # 1 warm-up pair + N interleaved pairs (Hoefler & Belli SC'15)
                            _exec_timed(base_cur, sql, timeout_ms)
                            if action is not None:
                                _exec_timed(opt_cursor, opt_sql, timeout_ms, extra_sets=extra_sets)
                            for _ in range(pairs):
                                b_lat, b_to = _exec_timed(base_cur, sql, timeout_ms)
                                base_runs.append(round(b_lat, 3))
                                base_tos += int(b_to)
                                if action is not None:
                                    o_lat, o_to = _exec_timed(opt_cursor, opt_sql, timeout_ms, extra_sets=extra_sets)
                                    best_runs.append(round(o_lat, 3))
                                    best_tos += int(o_to)
                                else:
                                    best_runs.append(round(b_lat, 3))
                                    best_tos += int(b_to)
                                # Short-circuit if baseline timed out every run so we don't waste 5x timeout
                                if b_to and base_tos >= 2 and (action is None or best_tos >= 2):
                                    break
                    finally:
                        if created_names and eval_cur is not None and eval_conn is not None:
                            eval_conn.rollback()
                            eval_conn.autocommit = True
                            for iname in created_names:
                                eval_cur.execute(f"DROP INDEX IF EXISTS {iname}")
                            for tbl in sorted(analyzed_tables):
                                eval_cur.execute(f"ANALYZE {tbl}")
                            eval_conn.autocommit = False

                    b_med = round(statistics.median(base_runs), 3)
                    o_med = round(statistics.median(best_runs), 3)
                    b_mad = round(mad(base_runs), 3)
                    b_iqr = round(iqr(base_runs), 3)
                    b_cv = round(cv_pct(base_runs), 2)
                    o_iqr = round(iqr(best_runs), 3)
                    o_cv = round(cv_pct(best_runs), 2)
                    ci_lo, ci_hi = paired_bootstrap_ci(base_runs, best_runs) if action is not None else (1.0, 1.0)
                    speedup = round(b_med / max(o_med, 1e-6), 4)
                    # A timeout rescue is a separate observation, not an exemption from the contract.
                    noise_sig = (
                        action is not None and best_tos == 0 and len(base_runs) == pairs
                        and o_med < b_med * 0.95 and (b_med - o_med) > 2.0 * max(b_mad, 0.5) and ci_lo > 1.0
                    )
                    rec = {
                        "run_id": run_id,
                        "benchmark": benchmark,
                        "kind": kind,
                        "query_id": qid,
                        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
                        "source_sha256": source_hash,
                        "requested_pairs": pairs,
                        "timeout_ms": timeout_ms,
                        "baseline_timeouts": base_tos,
                        "candidate_timeouts": best_tos,
                        "has_candidate_action": action is not None,
                        "pairs": len(base_runs),
                        "base_runs_ms": base_runs,
                        "best_runs_ms": best_runs,
                        "base_median_ms": b_med,
                        "best_median_ms": o_med,
                        "base_trimmed_mean_ms": round(trimmed_mean(base_runs), 3),
                        "best_trimmed_mean_ms": round(trimmed_mean(best_runs), 3),
                        "base_iqr_ms": b_iqr,
                        "base_mad_ms": b_mad,
                        "base_cv_pct": b_cv,
                        "best_iqr_ms": o_iqr,
                        "best_cv_pct": o_cv,
                        "speedup_median": speedup,
                        "speedup_ci95": [ci_lo, ci_hi],
                        "noise_significant": noise_sig,
                        "claimed_base_ms": info["base_ms"],
                        "claimed_best_ms": info["best_ms"],
                    }
                    if "action_key" in info:
                        rec["action_key"] = info["action_key"]
                        rec["first_round"] = info.get("first_round")
                        rec["reused_timeout_baseline"] = bool(reuse_to)
                    yield rec
                if eval_cur is not None:
                    eval_cur.close()
        finally:
            if eval_conn is not None:
                eval_conn.close()

def verify_run(args: argparse.Namespace) -> None:
    jsonl_path = Path(args.input).resolve()
    if args.pairs < 1:
        raise ValueError("--pairs must be positive")
    source_hash = hashlib.sha256(jsonl_path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    benchmark, kind, run_id, q_summary = _load_best_actions(jsonl_path)

    timeout_s = args.timeout_s or (60 if benchmark == "stats_ceb" else 180)
    timeout_ms = timeout_s * 1000

    qdir = BENCHMARKS / benchmark / "queries"
    sql_by_q = {p.stem: p.read_text(encoding="utf-8") for p in sorted(qdir.glob("*.sql"))}

    if not q_summary.keys() <= sql_by_q.keys() or (args.queries and not set(args.queries) <= q_summary.keys()):
        raise ValueError("Unknown verification queries or missing SQL files")
    out_dir = OUT_ROOT / run_id
    out_dir.mkdir(parents=True, exist_ok=True)
    out_jsonl = out_dir / "paired_ab.jsonl"
    out_summary = out_dir / "summary.json"

    done_rows: dict[str, dict[str, Any]] = {}
    if args.resume and out_jsonl.exists():
        for line in out_jsonl.read_text(encoding="utf-8").splitlines():
            if line.strip():
                r = json.loads(line)
                if (r.get("source_sha256"), r.get("requested_pairs"), r.get("timeout_ms")) != (source_hash, args.pairs, timeout_ms):
                    raise ValueError("Verification input or settings changed. Preserve the previous verification separately.")
                if r["query_id"] in done_rows:
                    raise ValueError(f"Duplicate verification for {r['query_id']}")
                done_rows[r["query_id"]] = r

    # Select queries to verify: all queries with a candidate winning action (+ optional baseline noise calibration sample)
    to_verify: list[tuple[str, bool]] = []
    unchanged_slow: list[str] = []
    for qid, info in sorted(q_summary.items()):
        if args.queries and qid not in set(args.queries):
            continue
        if args.verify_all or info["best_action"] is not None:
            to_verify.append((qid, True))
        elif info["base_ms"] > 50.0 and not info["base_to"]:
            unchanged_slow.append(qid)
    if not args.verify_all and args.noise_sample > 0 and unchanged_slow:
        step = max(1, len(unchanged_slow) // args.noise_sample)
        for qid in unchanged_slow[::step][: args.noise_sample]:
            to_verify.append((qid, False))

    print(f"=== Paired A/B Noise Verifier: {run_id} ({kind}, benchmark={benchmark}) | targets={len(to_verify)}q x {args.pairs} pairs ===")

    targets = ((qid, q_summary[qid]) for qid, _ in to_verify if qid not in done_rows)
    records = measure_candidates(benchmark, kind, run_id, source_hash, sql_by_q, targets, timeout_ms, args.pairs)
    with closing(records), out_jsonl.open("a" if args.resume else "w", encoding="utf-8") as fh:
        for rec in records:
            qid = rec["query_id"]
            fh.write(json.dumps(rec) + "\n")
            fh.flush()
            done_rows[qid] = rec
            tag = "SIG" if rec["noise_significant"] else ("NOISE_REJ" if q_summary[qid]["claimed_improved"] else "CAL")
            print(
                f"  [{qid:6s}] base={rec['base_median_ms']:8.1f}ms (CV={rec['base_cv_pct']:4.1f}%, "
                f"IQR={rec['base_iqr_ms']:5.1f}ms) -> best={rec['best_median_ms']:8.1f}ms "
                f"({rec['speedup_median']:5.2f}x, 95%CI={rec['speedup_ci95']}) [{tag}]"
            )

    # Build workload-level summary across ALL queries in run:
    # - raw_opt_all keeps every measured candidate median, including regressions.
    # - gated_opt_all conservatively reverts noise-rejected queries back to baseline median (reported separately)
    base_all: list[float] = []
    raw_opt_all: list[float] = []
    gated_opt_all: list[float] = []
    cvs: list[float] = []
    claimed_wins = 0
    rejected_claims = 0
    verified_wins = 0
    for qid, info in sorted(q_summary.items()):
        if info["claimed_improved"]:
            claimed_wins += 1
        vr = done_rows.get(qid)
        if vr:
            if info["claimed_improved"] and not vr["noise_significant"]:
                rejected_claims += 1
            cvs.append(float(vr["base_cv_pct"]))
            base_all.append(float(vr["base_median_ms"]))
            raw_opt_all.append(float(vr["best_median_ms"]))
            if vr["noise_significant"]:
                verified_wins += 1
                gated_opt_all.append(float(vr["best_median_ms"]))
            else:
                gated_opt_all.append(float(vr["base_median_ms"]))
        else:
            base_all.append(float(info["base_ms"]))
            raw_opt_all.append(float(info["base_ms"]))
            gated_opt_all.append(float(info["base_ms"]))

    b_tot = sum(base_all)
    raw_o_tot = sum(raw_opt_all)
    raw_red_pct = round(100.0 * (b_tot - raw_o_tot) / max(b_tot, 1e-6), 2)
    raw_gm = round(math.exp(sum(math.log(max(b, 1e-6) / max(o, 1e-6)) for b, o in zip(base_all, raw_opt_all)) / max(len(base_all), 1)), 4)
    gated_o_tot = sum(gated_opt_all)
    gated_red_pct = round(100.0 * (b_tot - gated_o_tot) / max(b_tot, 1e-6), 2)
    gated_gm = round(math.exp(sum(math.log(max(b, 1e-6) / max(o, 1e-6)) for b, o in zip(base_all, gated_opt_all)) / max(len(base_all), 1)), 4)
    # Wilcoxon MUST run on uncensored paired measurements (base_all vs raw_opt_all) to avoid selection bias.
    wilcox = wilcoxon_signed_rank(base_all, raw_opt_all)
    summary_obj = {
        "run_id": run_id,
        "benchmark": benchmark,
        "kind": kind,
        "total_queries": len(q_summary),
        "verified_queries": len(done_rows),
        "claimed_improved": claimed_wins,
        "noise_verified_improved": verified_wins,
        "rejected_as_noise": rejected_claims,
        "source_sha256": source_hash,
        "unverified_candidates": sum(info["best_action"] is not None and qid not in done_rows
                                     for qid, info in q_summary.items()),
        "verified_base_total_ms": round(b_tot, 2),
        "raw_verified_opt_total_ms": round(raw_o_tot, 2),
        "raw_verified_reduction_pct": raw_red_pct,
        "raw_verified_geo_mean_speedup": raw_gm,
        "conservative_gated_opt_total_ms": round(gated_o_tot, 2),
        "conservative_gated_reduction_pct": gated_red_pct,
        "conservative_gated_geo_mean_speedup": gated_gm,
        "pg_noise_median_cv_pct": round(statistics.median(cvs), 2) if cvs else None,
        "pg_noise_p90_cv_pct": round(quantile_linear(cvs, 0.90), 2) if cvs else None,
        "wilcoxon_signed_rank_uncensored": wilcox,
    }
    tmp = out_summary.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(summary_obj, indent=2), encoding="utf-8")
    tmp.replace(out_summary)
    print(f"\n=== Summary -> {out_summary} ===")
    print(json.dumps(summary_obj, indent=2))


def kneedle_knee(xs: list[float], ys: list[float], *, rounds: list[int] | None = None) -> int | None:
    """Return the original K at maximum positive distance above the normalized endpoint chord."""
    if len(xs) != len(ys) or (rounds is not None and len(rounds) != len(xs)):
        raise ValueError("Costs, reductions and round IDs must have equal lengths")
    if not xs:
        return None
    if rounds is None:
        start = 0 if xs[0] == 0 else 1
        rounds = list(range(start, start + len(xs)))
    if rounds[0] == 0 and max(ys) <= 0:
        return 0  # No positive reduction relative to PostgreSQL.
    dx, dy = xs[-1] - xs[0], ys[-1] - ys[0]
    if len(xs) < 3 or dx <= 1e-12 or dy <= 1e-12:
        return None
    best_k, best_dist = None, 0.0
    for k, x, y in zip(rounds[1:-1], xs[1:-1], ys[1:-1]):
        distance = ((y - ys[0]) / dy - (x - xs[0]) / dx) / math.sqrt(2)
        if distance > best_dist + 1e-12:
            best_k, best_dist = k, distance
    return best_k


def _pareto_rounds(cost: list[float], gain: list[float]) -> list[int]:
    """Minimize cost and maximize reduction. Keep the earliest K for identical points."""
    frontier = []
    for k in sorted(range(len(cost)), key=lambda i: (cost[i], -gain[i], i)):
        if not frontier or gain[k] > gain[frontier[-1]] + 1e-12:
            frontier.append(k)
    return frontier


def knee_analysis(curve: list[dict[str, Any]]) -> dict[str, Any]:
    """Analyze verified workload reductions. K=0 is implicit and never shifts the stored K=1..N rows."""
    ks = list(range(len(curve) + 1))
    if not curve or [r["k"] for r in curve] != ks[1:]:
        raise ValueError("Expected one verified point per round starting at K=1")
    tokens = [0] + [r["cumulative_tokens"] for r in curve]
    if any(b < a for a, b in zip(tokens, tokens[1:])):
        raise ValueError("Cumulative token counts cannot decrease")
    contract, baseline, pareto, targets, frontiers = {}, {}, {}, {}, {}
    for label, field in (("raw", "raw_verified_opt_total_ms"), ("gated", "conservative_gated_opt_total_ms")):
        # Derive percentages from totals to avoid rounding small differences to two decimal places.
        base = curve[0]["verified_base_total_ms"]
        if base <= 0 or any(r["verified_base_total_ms"] != base for r in curve):
            raise ValueError("A fixed positive verified baseline is required")
        gain = [0.0] + [100.0 * (base - r[field]) / base for r in curve]
        peak = max(gain)
        targets[label] = {
            f"k{pct}": next(k for k in ks if gain[k] >= peak * pct / 100 - 1e-12)
            for pct in (90, 95)
        }
        for axis, cost in (("rounds", ks), ("tokens", tokens)):
            name = f"{label}_{axis}_k_star"
            contract[name] = kneedle_knee(cost[1:], gain[1:], rounds=ks[1:])
            baseline[name] = kneedle_knee(cost, gain, rounds=ks)
            frontier = _pareto_rounds(cost, gain)
            frontiers[f"{label}_{axis}"] = frontier
            pareto[name] = kneedle_knee([cost[k] for k in frontier], [gain[k] for k in frontier], rounds=frontier)
    return {
        "kneedle": contract,  # Retain the original K=1..N field for existing report readers.
        "kneedle_from_k0": baseline,
        "pareto_knee_from_k0": pareto,
        "pareto_frontier_rounds": frontiers,
        "target_rounds_from_k0": targets,
        "knee_method": {
            "criterion": "Maximum positive perpendicular distance above the normalized endpoint chord",
            "kneedle": "All rounds from K=1 through the last round",
            "kneedle_from_k0": "All rounds including PostgreSQL at zero cost and zero reduction",
            "pareto_knee_from_k0": "Nondominated points only, ending at the earliest maximum reduction",
            "targets": "Earliest K reaching 90% or 95% of peak verified reduction",
            "values": "Original round IDs. Zero means no gain over PostgreSQL. Null means no interior knee.",
        },
    }


def reduction_percentages(base: list[float], opt: list[float]) -> dict[str, float]:
    """Same query population for both estimands. Keep unchanged queries and regressions."""
    if not base or len(base) != len(opt) or any(b <= 0 or not math.isfinite(b) for b in base):
        raise ValueError("Expected matched latency vectors with positive finite baselines")
    if any(o < 0 or not math.isfinite(o) for o in opt):
        raise ValueError("Invalid candidate latency")
    return {
        "total": 100 * (1 - math.fsum(opt) / math.fsum(base)),
        "normalized": 100 * statistics.fmean((b - o) / b for b, o in zip(base, opt)),
    }


def gain_profile(gain_pct: list[float], tokens: list[int]) -> dict[str, Any]:
    """Use absolute K values, including PostgreSQL at K=0, for either workload weighting."""
    if len(tokens) != len(gain_pct) or len(tokens) < 2 or tokens[0] != 0 or gain_pct[0] != 0:
        raise ValueError("Expected aligned gains and token counts starting at zero")
    if any(a > b for a, b in zip(tokens, tokens[1:])):
        raise ValueError("Cumulative token counts cannot decrease")
    result: dict[str, Any] = {"gain_pct": gain_pct}
    for start in (0, 1):
        ks = list(range(start, len(tokens)))
        gains = gain_pct[start:]
        peak = max(gains)
        remaining = peak - gains[0]
        entry: dict[str, Any] = {}
        for axis, costs in (("rounds", ks), ("tokens", tokens[start:])):
            ids = _pareto_rounds(costs, gains)
            entry[axis] = {
                "pareto_k_star": kneedle_knee(
                    [costs[i] for i in ids], [gains[i] for i in ids], rounds=[ks[i] for i in ids]
                ),
                "all_rounds_k_star": kneedle_knee(costs, gains, rounds=ks),
            }
        entry["targets"] = {
            f"k{pct}": next(k for k in ks if gain_pct[k] >= gains[0] + remaining * pct / 100 - 1e-12)
            if remaining > 1e-12 else None
            for pct in (50, 90, 95)
        }
        result[f"from_k{start}"] = entry
    return result


def extract_milestone_plan(jsonl_path: Path) -> dict[str, Any]:
    """Step 1: Extract every distinct best-so-far recommendation and K=1..max_k active map from queries.jsonl."""
    by_q: dict[str, list[dict[str, Any]]] = defaultdict(list)
    benchmark = ""
    run_id = jsonl_path.parent.name
    phase = ""
    method_id = ""
    for line in jsonl_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        rec = json.loads(line)
        by_q[rec["query_id"]].append(rec)
        benchmark = benchmark or rec.get("benchmark", "")
        phase = phase or rec.get("phase", "")
        method_id = method_id or rec.get("method_id", "")

    if not by_q:
        raise ValueError(f"No completed queries in {jsonl_path}")
    kind = f"phase_{phase}" if phase else method_id
    max_k = 0
    queries_plan: dict[str, dict[str, Any]] = {}
    for qid, rows in sorted(by_q.items()):
        rows.sort(key=lambda x: x.get("round_index", 0))
        r0 = rows[0]
        if any((r.get("benchmark"), r.get("phase", ""), r.get("method_id", "")) != (benchmark, phase, method_id)
               or r.get("round_index") != i for i, r in enumerate(rows)):
            raise ValueError(f"Mixed run or non-contiguous rounds for {qid}")
        if phase and "settings" in r0:
            config = r0["settings"]
            skipped = not r0["timed_out"] and config["skip_fast_ms"] > 0 and r0["execution_latency_ms"] <= config["skip_fast_ms"]
            if len(rows) != (1 if skipped else config["fixed_rounds"] + 1):
                raise ValueError(f"Incomplete input for {qid}. Resume the experiment before verification.")
            max_k = max(max_k, int(config["fixed_rounds"]))
        else:
            max_k = max(max_k, rows[-1]["round_index"])

    if max_k < 1:
        raise ValueError(f"{jsonl_path}: expected multi-round experiment (max_k >= 1), got {max_k}")

    for qid, rows in sorted(by_q.items()):
        rows.sort(key=lambda x: x.get("round_index", 0))
        r0 = rows[0]
        base_ms = float(r0["execution_latency_ms"])
        best_ms = base_ms
        milestones: list[dict[str, Any]] = []
        seen_keys: dict[str, dict[str, Any]] = {}
        active_at_k: dict[int, str | None] = {}
        search_ms_at_k: dict[int, float] = {}
        claimed_impr_at_k: dict[int, bool] = {}
        cum_tok_at_k: dict[int, int] = {}
        cur_key: str | None = None
        by_round = {r["round_index"]: r for r in rows}
        last_tok = 0
        for k in range(1, max_k + 1):
            r = by_round.get(k)
            if r is not None:
                last_tok = int(r.get("prompt_tokens") or 0) + int(r.get("completion_tokens") or 0)
                lat = r.get("execution_latency_ms")
                if r.get("action_valid") and not r.get("timed_out") and lat is not None and float(lat) < best_ms * 0.98:
                    best_ms = float(lat)
                    act = r.get("proposed_action")
                    akey = r.get("action_key") or json.dumps(act, sort_keys=True)
                    cur_key = akey
                    if akey not in seen_keys:
                        m = {
                            "action_key": akey,
                            "best_action": act,
                            "first_round": k,
                            "base_ms": base_ms,
                            "best_ms": best_ms,
                            "claimed_improved": best_ms < base_ms * 0.95,
                        }
                        seen_keys[akey] = m
                        milestones.append(m)
            active_at_k[k] = cur_key
            search_ms_at_k[k] = best_ms
            claimed_impr_at_k[k] = best_ms < base_ms * 0.95
            cum_tok_at_k[k] = last_tok
        queries_plan[qid] = {
            "base_ms": base_ms,
            "base_to": bool(r0.get("timed_out")),
            "milestones": milestones,
            "active_at_k": active_at_k,
            "search_ms_at_k": search_ms_at_k,
            "claimed_improved_at_k": claimed_impr_at_k,
            "cum_tokens_at_k": cum_tok_at_k,
        }
    return {
        "benchmark": benchmark,
        "kind": kind,
        "run_id": run_id,
        "max_k": max_k,
        "queries": queries_plan,
    }


def reconstruct_verified_curves(
    plan: dict[str, Any],
    source_hash: str,
    k20_rows: dict[str, dict[str, Any]],
    verified_by_key: dict[tuple[str, str], dict[str, Any]],
    *,
    reused_k20_count: int = 0,
    newly_measured_count: int = 0,
    reused_timeout_baseline_count: int = 0,
) -> dict[str, Any]:
    """Reconstruct verified K=1..max_k curves and calculate geometric knees."""
    qplan = plan["queries"]
    max_k = int(plan["max_k"])
    qids = sorted(qplan.keys())

    # Fixed verified baseline vector across K=1..max_k (paired_ab.jsonl base_median_ms when available, else R0)
    base_vec = {qid: float(k20_rows[qid]["base_median_ms"]) if qid in k20_rows else float(qplan[qid]["base_ms"]) for qid in qids}
    base_total_ms = sum(base_vec.values())
    base_p50 = quantile_linear(list(base_vec.values()), 0.50)
    base_p90 = quantile_linear(list(base_vec.values()), 0.90)

    search_base = [qplan[q]["base_ms"] for q in qids]
    verified_base = [base_vec[q] for q in qids]
    gains = {stage: {"total": [0.0], "normalized": [0.0]} for stage in ("original", "paired", "denoised")}
    curve: list[dict[str, Any]] = []
    for k in range(1, max_k + 1):
        raw_opt: list[float] = []
        gated_opt: list[float] = []
        paired_base: list[float] = []
        paired_opt: list[float] = []
        paired_gated_opt: list[float] = []
        claimed_cnt = 0
        ver_cnt = 0
        cum_tok = 0
        for qid in qids:
            qinfo = qplan[qid]
            cum_tok += int(qinfo["cum_tokens_at_k"][k])
            if qinfo["claimed_improved_at_k"][k]:
                claimed_cnt += 1
            akey = qinfo["active_at_k"][k]
            b_fixed = base_vec[qid]
            if akey is None:
                raw_opt.append(b_fixed)
                gated_opt.append(b_fixed)
                paired_base.append(b_fixed)
                paired_opt.append(b_fixed)
                paired_gated_opt.append(b_fixed)
            else:
                vr = verified_by_key.get((qid, akey))
                if vr is None:
                    raise ValueError(f"Missing verified measurement for {qid} milestone at K={k}")
                o_med = float(vr["best_median_ms"])
                b_pair = float(vr["base_median_ms"])
                raw_opt.append(o_med)
                paired_base.append(b_pair)
                paired_opt.append(o_med)
                if vr["noise_significant"]:
                    ver_cnt += 1
                    gated_opt.append(o_med)
                    paired_gated_opt.append(o_med)
                else:
                    gated_opt.append(b_fixed)
                    paired_gated_opt.append(b_pair)

        # "raw_verified" below is a repeated median, distinct from the original search result.
        # Keep a fixed workload baseline for summed total latency, but use each milestone's
        # own same-session interleaved baseline for per-query normalized reductions and geo-mean.
        search_opt = [qplan[q]["search_ms_at_k"][k] for q in qids]
        orig_pct = reduction_percentages(search_base, search_opt)
        gains["original"]["total"].append(orig_pct["total"])
        gains["original"]["normalized"].append(orig_pct["normalized"])
        gains["paired"]["total"].append(reduction_percentages(verified_base, raw_opt)["total"])
        gains["paired"]["normalized"].append(reduction_percentages(paired_base, paired_opt)["normalized"])
        gains["denoised"]["total"].append(reduction_percentages(verified_base, gated_opt)["total"])
        gains["denoised"]["normalized"].append(reduction_percentages(paired_base, paired_gated_opt)["normalized"])
        raw_tot = sum(raw_opt)
        gated_tot = sum(gated_opt)
        raw_red = round(100.0 * (base_total_ms - raw_tot) / max(base_total_ms, 1e-6), 2)
        gated_red = round(100.0 * (base_total_ms - gated_tot) / max(base_total_ms, 1e-6), 2)
        raw_gm = round(math.exp(sum(math.log(max(b, 1e-6) / max(o, 1e-6)) for b, o in zip(paired_base, paired_opt)) / max(len(qids), 1)), 4)
        gated_gm = round(math.exp(sum(math.log(max(b, 1e-6) / max(o, 1e-6)) for b, o in zip(paired_base, paired_gated_opt)) / max(len(qids), 1)), 4)
        wilcox = wilcoxon_signed_rank(paired_base, paired_opt)
        raw_saved_s = (base_total_ms - raw_tot) / 1000.0
        gated_saved_s = (base_total_ms - gated_tot) / 1000.0
        ktok = cum_tok / 1000.0
        curve.append({
            "k": k,
            "verified_base_total_ms": round(base_total_ms, 2),
            "raw_verified_opt_total_ms": round(raw_tot, 2),
            "raw_verified_reduction_pct": raw_red,
            "raw_verified_p50_ms": round(quantile_linear(raw_opt, 0.50), 2),
            "raw_verified_p90_ms": round(quantile_linear(raw_opt, 0.90), 2),
            "raw_verified_geo_mean_speedup": raw_gm,
            "conservative_gated_opt_total_ms": round(gated_tot, 2),
            "conservative_gated_reduction_pct": gated_red,
            "conservative_gated_p50_ms": round(quantile_linear(gated_opt, 0.50), 2),
            "conservative_gated_p90_ms": round(quantile_linear(gated_opt, 0.90), 2),
            "conservative_gated_geo_mean_speedup": gated_gm,
            "claimed_improved": claimed_cnt,
            "noise_verified_improved": ver_cnt,
            "wilcoxon_signed_rank_uncensored": wilcox,
            "cumulative_tokens": cum_tok,
            "ktok_per_pct_reduction_raw": round(ktok / raw_red, 2) if raw_red > 0 else None,
            "ktok_per_pct_reduction_gated": round(ktok / gated_red, 2) if gated_red > 0 else None,
            "ktok_per_sec_saved_raw": round(ktok / raw_saved_s, 2) if raw_saved_s > 0 else None,
            "ktok_per_sec_saved_gated": round(ktok / gated_saved_s, 2) if gated_saved_s > 0 else None,
        })

    tokens = [0] + [point["cumulative_tokens"] for point in curve]
    return {
        "run_id": plan["run_id"],
        "benchmark": plan["benchmark"],
        "kind": plan["kind"],
        "source_sha256": source_hash,
        "total_queries": len(qids),
        "max_k": max_k,
        "verified_base_total_ms": round(base_total_ms, 2),
        "verified_base_p50_ms": round(base_p50, 2),
        "verified_base_p90_ms": round(base_p90, 2),
        "milestone_counts": {
            "total_distinct_milestones": len(verified_by_key),
            "reused_from_paired_ab": reused_k20_count,
            "newly_verified_milestones": newly_measured_count,
            "reused_timeout_baselines": reused_timeout_baseline_count,
        },
        **knee_analysis(curve),
        "gain_comparison": {
            "cumulative_tokens": tokens,
            "definitions": {
                "total": "Percent reduction in summed latency",
                "normalized": "Arithmetic mean of same-session paired per-query percent reductions",
                "original": "Search timings against original baselines",
                "paired": "Repeated medians before the noise gate",
                "denoised": "Repeated medians with fallback to the fixed baseline",
                "targets": "Absolute round reaching a share of the gain remaining from the chosen start",
            },
            **{
                stage: {metric: gain_profile(values, tokens) for metric, values in series.items()}
                for stage, series in gains.items()
            },
        },
        "curve": curve,
    }


def verify_curves(args: argparse.Namespace) -> None:
    """5-step milestone curve verifier: extract -> reuse paired_ab -> verify remaining -> save separately -> reconstruct K=1..20."""
    offline = args.compare_gains
    jsonl_path = Path(args.input).resolve()
    if args.pairs < 1:
        raise ValueError("--pairs must be positive")
    source_hash = hashlib.sha256(jsonl_path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()
    plan = extract_milestone_plan(jsonl_path)
    benchmark, kind, run_id, max_k = plan["benchmark"], plan["kind"], plan["run_id"], plan["max_k"]
    timeout_s = args.timeout_s or (60 if benchmark == "stats_ceb" else 180)
    timeout_ms = timeout_s * 1000

    qdir = BENCHMARKS / benchmark / "queries"
    sql_by_q = {p.stem: p.read_text(encoding="utf-8") for p in sorted(qdir.glob("*.sql"))}
    if not plan["queries"].keys() <= sql_by_q.keys():
        raise ValueError("Unknown verification queries or missing SQL files")

    out_dir = OUT_ROOT / run_id
    if not offline:
        out_dir.mkdir(parents=True, exist_ok=True)
    k20_jsonl = out_dir / "paired_ab.jsonl"
    extra_jsonl = out_dir / "milestones_paired_ab.jsonl"
    curves_json = out_dir / "verified_curves_k1_20.json"

    # Step 2: Load compatible existing K=20 paired_ab.jsonl measurements (strictly read-only!)
    k20_rows: dict[str, dict[str, Any]] = {}
    if offline and not k20_jsonl.is_file():
        raise ValueError(f"Missing paired measurements: {k20_jsonl}")
    if k20_jsonl.exists():
        for line in k20_jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if (r.get("source_sha256"), r.get("requested_pairs"), r.get("timeout_ms")) == (source_hash, args.pairs, timeout_ms):
                if offline and (r["query_id"] in k20_rows or r["query_id"] not in plan["queries"]):
                    raise ValueError(f"Unexpected or duplicate baseline for {r['query_id']}")
                k20_rows[r["query_id"]] = r
            elif offline:
                raise ValueError("Paired measurement input, pair count or timeout mismatch")

    verified_by_key: dict[tuple[str, str], dict[str, Any]] = {}
    reused_k20_count = 0
    for qid, qinfo in plan["queries"].items():
        final_key = qinfo["active_at_k"][max_k]
        if final_key is not None and qid in k20_rows and k20_rows[qid].get("has_candidate_action"):
            verified_by_key[(qid, final_key)] = k20_rows[qid]
            reused_k20_count += 1

    # Step 4 (resume): Load any already-measured additional milestones from separate file
    extra_rows: dict[tuple[str, str], dict[str, Any]] = {}
    if (args.resume or offline) and extra_jsonl.exists():
        for line in extra_jsonl.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            r = json.loads(line)
            if (r.get("source_sha256"), r.get("requested_pairs"), r.get("timeout_ms")) != (source_hash, args.pairs, timeout_ms):
                raise ValueError("Milestone verification input or settings changed. Preserve the previous file separately.")
            mk = (r["query_id"], r["action_key"])
            if mk in extra_rows or (offline and mk in verified_by_key):
                raise ValueError(f"Duplicate milestone verification for {mk}")
            extra_rows[mk] = r
            verified_by_key[mk] = r

    # Step 3: Queue ONLY remaining distinct intermediate milestones
    pending_targets: list[tuple[str, dict[str, Any]]] = []
    for qid, qinfo in sorted(plan["queries"].items()):
        for m in qinfo["milestones"]:
            mk = (qid, m["action_key"])
            if mk not in verified_by_key:
                pending_targets.append((qid, m))

    if offline:
        if pending_targets:
            raise ValueError(f"Missing {len(pending_targets)} milestone measurements. No database work performed.")
        expected = {(q, m["action_key"]) for q, info in plan["queries"].items() for m in info["milestones"]}
        if set(verified_by_key) != expected:
            raise ValueError("Unexpected milestone in saved measurements")
        for row in [*k20_rows.values(), *extra_rows.values()]:
            if row["run_id"] != run_id or row["pairs"] != args.pairs:
                raise ValueError(f"Incompatible paired measurements for {row['query_id']}")
            for side in ("base", "best"):
                samples = row[f"{side}_runs_ms"]
                if len(samples) != args.pairs or round(statistics.median(samples), 3) != row[f"{side}_median_ms"]:
                    raise ValueError(f"Invalid {side} samples for {row['query_id']}")
        report = reconstruct_verified_curves(plan, source_hash, k20_rows, verified_by_key)
        print(json.dumps({key: report[key] for key in ("run_id", "source_sha256", "total_queries", "gain_comparison")}, indent=2))
        return

    reusable_to = (
        {q: r for q, r in k20_rows.items() if r.get("baseline_timeouts") == args.pairs}
        if args.reuse_timeout_baseline
        else None
    )
    print(
        f"=== Curve Milestone Verifier: {run_id} ({kind}, benchmark={benchmark}) | "
        f"reused_k20={reused_k20_count} already_extra={len(extra_rows)} pending={len(pending_targets)} x {args.pairs} pairs ==="
    )
    if pending_targets:
        records = measure_candidates(
            benchmark, kind, run_id, source_hash, sql_by_q, pending_targets, timeout_ms, args.pairs,
            reusable_timeout_baselines=reusable_to,
        )
        with closing(records), extra_jsonl.open("a" if args.resume else "w", encoding="utf-8") as fh:
            for rec in records:
                mk = (rec["query_id"], rec["action_key"])
                fh.write(json.dumps(rec) + "\n")
                fh.flush()
                extra_rows[mk] = rec
                verified_by_key[mk] = rec
                tag = "SIG" if rec["noise_significant"] else "NOISE_REJ"
                to_tag = " [REUSED_TO_BASE]" if rec.get("reused_timeout_baseline") else ""
                print(
                    f"  [{rec['query_id']:6s} R{rec['first_round']:02d}] base={rec['base_median_ms']:8.1f}ms -> "
                    f"opt={rec['best_median_ms']:8.1f}ms ({rec['speedup_median']:5.2f}x, 95%CI={rec['speedup_ci95']}) [{tag}]{to_tag}"
                )

    reused_to_cnt = sum(1 for r in extra_rows.values() if r.get("reused_timeout_baseline"))
    curves_obj = reconstruct_verified_curves(
        plan,
        source_hash,
        k20_rows,
        verified_by_key,
        reused_k20_count=reused_k20_count,
        newly_measured_count=len(extra_rows),
        reused_timeout_baseline_count=reused_to_cnt,
    )
    tmp = curves_json.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(curves_obj, indent=2), encoding="utf-8")
    tmp.replace(curves_json)
    k1 = curves_obj["curve"][0]
    k20 = curves_obj["curve"][-1]
    print(f"\n=== Verified K=1..{max_k} Curves -> {curves_json} ===")
    print(
        f"  K=1 reduction: raw={k1['raw_verified_reduction_pct']}% gated={k1['conservative_gated_reduction_pct']}% | "
        f"K={max_k} reduction: raw={k20['raw_verified_reduction_pct']}% gated={k20['conservative_gated_reduction_pct']}%"
    )
    for field in ("pareto_knee_from_k0", "kneedle_from_k0", "kneedle", "target_rounds_from_k0"):
        print(f"  {field}: {json.dumps(curves_obj[field])}")


def _self_test() -> None:
    import tempfile

    assert abs(trimmed_mean([100.0, 102.0, 101.0, 500.0, 99.0]) - 101.0) < 1e-9
    assert abs(mad([10.0, 12.0, 14.0, 16.0, 18.0]) - 2.0) < 1e-9
    assert abs(iqr([10.0, 12.0, 14.0, 16.0, 18.0]) - 4.0) < 1e-9
    lo, hi = paired_bootstrap_ci([1000.0, 1010.0, 990.0, 1005.0, 995.0], [500.0, 505.0, 495.0, 502.0, 498.0])
    assert 1.9 < lo <= hi < 2.1, (lo, hi)
    lo_n, hi_n = paired_bootstrap_ci([1000.0, 880.0, 1020.0, 950.0, 990.0], [990.0, 960.0, 1010.0, 910.0, 1000.0])
    assert lo_n < 1.0 < hi_n, (lo_n, hi_n)
    w_sig = wilcoxon_signed_rank([100, 200, 300, 400, 500, 600, 700, 800], [50, 100, 150, 200, 250, 300, 350, 400])
    assert w_sig["p_value"] < 0.01 and w_sig["method"] == "exact", w_sig
    w_tie = wilcoxon_signed_rank([100.0] * 30, [90.0] * 30)
    assert w_tie["p_value"] < 0.001 and w_tie["method"] == "normal_approx", w_tie
    # Balanced symmetric noise must remain non-significant (unbiasedness check)
    w_null = wilcoxon_signed_rank([100.0] * 10, [95.0, 105.0, 96.0, 104.0, 97.0, 103.0, 98.0, 102.0, 99.0, 101.0])
    assert w_null["p_value"] > 0.5, w_null
    # Geometric knees, including a flat curve and a zero-cost reference.
    assert kneedle_knee([1, 2, 3, 4, 5, 6], [10, 40, 85, 88, 89, 90]) == 3
    assert kneedle_knee([1, 2, 3, 4], [50, 50, 50, 50]) is None
    assert kneedle_knee([0, 1, 2], [0, -1, 0]) == 0
    assert kneedle_knee([0, 1, 2], [0, 10, 20]) is None
    assert kneedle_knee([0, 1, 2], [0, 10, 1]) == 1
    assert _pareto_rounds([0, 10, 10, 20, 30], [0, 1, 3, 3, 2]) == [0, 2]
    demo = [
        dict(k=k, cumulative_tokens=t, verified_base_total_ms=100,
             raw_verified_opt_total_ms=100-raw, conservative_gated_opt_total_ms=100-gated)
        for k, (t, raw, gated) in enumerate([(10, 45, 0), (12, 48, 0), (15, 50, 45),
                                              (90, 51, 50), (100, 52, 48)], 1)
    ]
    report = knee_analysis(demo)
    weighted = reduction_percentages([900, 100], [450, 100])
    assert math.isclose(weighted["total"], 45.0) and weighted["normalized"] == 25.0
    assert reduction_percentages([100, 100], [150, 100])["normalized"] == -25.0
    profile = gain_profile([0, 60, 70, 95, 100], [0, 10, 20, 30, 40])
    assert profile["from_k0"]["rounds"]["pareto_k_star"] == 1
    assert profile["from_k1"]["tokens"]["pareto_k_star"] == 3
    assert profile["from_k0"]["targets"]["k50"] == 1
    assert profile["from_k1"]["targets"]["k50"] == 3
    assert gain_profile([0, 50, 50], [0, 10, 20])["from_k1"]["targets"]["k90"] is None
    assert report["kneedle"]["raw_rounds_k_star"] == 3
    assert report["kneedle_from_k0"]["raw_rounds_k_star"] == 1
    assert report["kneedle_from_k0"]["raw_tokens_k_star"] == 3
    assert report["pareto_frontier_rounds"]["gated_rounds"] == [0, 3, 4]
    assert report["pareto_knee_from_k0"]["gated_rounds_k_star"] == 3
    assert report["target_rounds_from_k0"]["gated"] == {"k90": 3, "k95": 4}
    # Milestone extraction & K=1..3 curve reconstruction check
    with tempfile.TemporaryDirectory() as td:
        p = Path(td) / "queries.jsonl"
        synth = [
            {"query_id": "q1", "benchmark": "tpch", "phase": "B", "round_index": 0, "execution_latency_ms": 1000.0, "timed_out": False, "settings": {"fixed_rounds": 3, "skip_fast_ms": 50.0}},
            {"query_id": "q1", "benchmark": "tpch", "phase": "B", "round_index": 1, "action_valid": True, "timed_out": False, "execution_latency_ms": 500.0, "proposed_action": [{"table": "t", "columns": ["a"]}], "action_key": "k1", "prompt_tokens": 1000, "completion_tokens": 500},
            {"query_id": "q1", "benchmark": "tpch", "phase": "B", "round_index": 2, "action_valid": True, "timed_out": False, "execution_latency_ms": 600.0, "proposed_action": [{"table": "t", "columns": ["b"]}], "action_key": "k2", "prompt_tokens": 2000, "completion_tokens": 1000},
            {"query_id": "q1", "benchmark": "tpch", "phase": "B", "round_index": 3, "action_valid": True, "timed_out": False, "execution_latency_ms": 200.0, "proposed_action": [{"table": "t", "columns": ["c"]}], "action_key": "k3", "prompt_tokens": 3000, "completion_tokens": 1500},
            {"query_id": "q2", "benchmark": "tpch", "phase": "B", "round_index": 0, "execution_latency_ms": 20.0, "timed_out": False, "settings": {"fixed_rounds": 3, "skip_fast_ms": 50.0}},
        ]
        p.write_text("\n".join(json.dumps(r) for r in synth) + "\n", encoding="utf-8")
        plan = extract_milestone_plan(p)
        assert [m["action_key"] for m in plan["queries"]["q1"]["milestones"]] == ["k1", "k3"]
        assert plan["queries"]["q1"]["active_at_k"] == {1: "k1", 2: "k1", 3: "k3"}
        k20_mock = {"q1": {"base_median_ms": 1000.0, "best_median_ms": 200.0, "noise_significant": True}}
        vmap = {
            ("q1", "k1"): {"base_median_ms": 1000.0, "best_median_ms": 520.0, "noise_significant": True},
            ("q1", "k3"): k20_mock["q1"],
        }
        curves = reconstruct_verified_curves(plan, "abc", k20_mock, vmap, reused_k20_count=1, newly_measured_count=1)
        assert curves["curve"][0]["raw_verified_opt_total_ms"] == 540.0
        assert curves["curve"][1]["raw_verified_opt_total_ms"] == 540.0
        assert curves["curve"][2]["raw_verified_opt_total_ms"] == 220.0
        assert curves["kneedle_from_k0"]["gated_rounds_k_star"] == 1
        vmap["q1", "k1"]["noise_significant"] = False
        changed = reconstruct_verified_curves(plan, "abc", k20_mock, vmap)
        comparison = changed["gain_comparison"]
        assert comparison["original"]["normalized"]["gain_pct"] == [0, 25, 25, 40]
        assert comparison["paired"]["normalized"]["gain_pct"] == [0, 24, 24, 40]
        assert comparison["denoised"]["normalized"]["gain_pct"] == [0, 0, 0, 40]
        assert math.isclose(comparison["denoised"]["total"]["gain_pct"][-1], 100 * 800 / 1020)
        assert changed["kneedle_from_k0"]["gated_rounds_k_star"] is None
        assert changed["kneedle_from_k0"]["raw_rounds_k_star"] == 1
        # Cross-session baseline drift (e.g. cold vs warm cache between K=20 and milestone session)
        # must not invert per-query normalized gain or geo-mean speedup.
        vmap["q1", "k1"] = {"base_median_ms": 2000.0, "best_median_ms": 1200.0, "noise_significant": True}
        shifted = reconstruct_verified_curves(plan, "abc", k20_mock, vmap)
        assert math.isclose(shifted["gain_comparison"]["denoised"]["normalized"]["gain_pct"][1], 20.0)
        assert math.isclose(shifted["gain_comparison"]["paired"]["normalized"]["gain_pct"][1], 20.0)
        assert shifted["curve"][0]["conservative_gated_geo_mean_speedup"] > 1.25
    print("[PASS] verify_noise.py statistical & curve self-tests passed!")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(description="Post-Hoc Interleaved Paired A/B Noise Verifier")
    ap.add_argument("--input", help="Path to queries.jsonl or a verified curve JSON for --knees-only")
    ap.add_argument("--knees-only", action="store_true", help="Print knee analysis from an existing curve JSON without DB work or writes")
    ap.add_argument(
        "--compare-gains", action="store_true",
        help="Read queries.jsonl and saved pairs offline. Print total and normalized gains, knees and milestones without writes.",
    )
    ap.add_argument("--pairs", type=int, default=5, help="Interleaved A/B pairs per query (default: 5)")
    ap.add_argument("--noise-sample", type=int, default=10, help="Unchanged queries >50ms to sample for baseline noise floor")
    ap.add_argument("--timeout-s", type=int, default=None)
    ap.add_argument("--queries", nargs="*", default=None)
    ap.add_argument("--verify-all", action="store_true", help="Verify every query, not just improved + sample")
    ap.add_argument("--curves", action="store_true", help="Verify all distinct K=1..max_k milestones & reconstruct denoised curves")
    ap.add_argument("--reuse-timeout-baseline", action="store_true", help="With --curves, reuse proven N/N timeout baselines from paired_ab.jsonl")
    ap.add_argument("--resume", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        _self_test()
        return
    if not args.input:
        ap.error("--input is required unless --self-test is passed.")
    if args.compare_gains and (args.curves or args.knees_only):
        ap.error("Use --compare-gains alone with the original queries.jsonl")
    if args.knees_only:
        if args.curves:
            ap.error("--knees-only takes an existing verified curve file. Omit --curves.")
        report = json.loads(Path(args.input).read_text(encoding="utf-8"))
        if len(report["curve"]) != report["max_k"]:
            ap.error("Incomplete verified curve")
        analysis = {"run_id": report["run_id"], **knee_analysis(report["curve"])}
        if "gain_comparison" in report:
            analysis["gain_comparison"] = report["gain_comparison"]
        print(json.dumps(analysis, indent=2))
    elif args.curves or args.compare_gains:
        verify_curves(args)
    else:
        verify_run(args)


if __name__ == "__main__":
    main()
