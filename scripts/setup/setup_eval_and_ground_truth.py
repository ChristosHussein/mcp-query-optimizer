"""Setup isolated *_eval clones (stats_ceb_eval) and precompute exact ground-truth result sets for Phase D SQL rewrite equivalence checks."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import sys
import time
from pathlib import Path
from typing import Any

import pglast
import psycopg
from dotenv import load_dotenv
from pglast.ast import SelectStmt

from postgres_mcp.advisory import serialize_result_rows

ROOT = Path(__file__).resolve().parents[2]
BENCHMARKS = ROOT / "benchmarks"
GT_DIR = ROOT / "results" / "cache" / "ground_truth"


def has_ordered_limit(sql: str) -> bool:
    """Return True if the top-level SELECT has an explicit ORDER BY (meaning row order may be semantically required)."""
    try:
        stmts = pglast.parse_sql(sql)
        if len(stmts) == 1 and isinstance(stmts[0].stmt, SelectStmt):
            stmt: SelectStmt = stmts[0].stmt
            return bool(stmt.sortClause and stmt.limitCount)
    except Exception:
        pass
    return False


def pg_url(db: str, password: str) -> str:
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "postgres")
    return f"postgresql://{user}:{password}@{host}:{port}/{db}"


def ensure_stats_ceb_eval(password: str) -> None:
    with psycopg.connect(pg_url("postgres", password), autocommit=True) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM pg_database WHERE datname = 'stats_ceb_eval'")
            if cur.fetchone():
                print("[OK] stats_ceb_eval already exists.")
            else:
                print("[SETUP] Cloning stats_ceb -> stats_ceb_eval ...")
                cur.execute(
                    "SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE datname = 'stats_ceb' AND pid <> pg_backend_pid()"
                )
                cur.execute("CREATE DATABASE stats_ceb_eval WITH TEMPLATE stats_ceb")
                print("[OK] Created stats_ceb_eval.")

    # Verify extensions & clean orphan temp indexes on both *_eval DBs
    for eval_db in ("tpch_eval", "stats_ceb_eval"):
        with psycopg.connect(pg_url(eval_db, password), autocommit=True) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT indexname FROM pg_indexes WHERE schemaname = 'public' AND indexname LIKE 'tmp_adv_idx_%'")
                orphans = [r[0] for r in cur.fetchall()]
                for idx in orphans:
                    cur.execute(f"DROP INDEX IF EXISTS {idx}")
                print(f"[OK] {eval_db}: ready (dropped {len(orphans)} orphan tmp_adv_idx_* indexes)")


def load_queries(benchmark: str) -> list[tuple[str, str]]:
    qdir = BENCHMARKS / benchmark / "queries"
    return [(p.stem, p.read_text(encoding="utf-8")) for p in sorted(qdir.glob("*.sql"))]


def fetch_ground_truth(benchmark: str, db: str, password: str, timeout_s: int, tpch_fast_index: bool = True) -> None:
    GT_DIR.mkdir(parents=True, exist_ok=True)
    out_path = GT_DIR / f"{benchmark}.json"
    existing: dict[str, Any] = json.loads(out_path.read_text(encoding="utf-8")) if out_path.exists() else {}

    queries = load_queries(benchmark)
    print(f"\n[GT] Computing ground truth for {benchmark} ({len(queries)} queries on {db}, timeout={timeout_s}s)...")

    # For TPC-H q17 & q20 (which time out on PK-only tpch), compute exact ground truth on tpch_eval with temp lineitem(l_partkey) index
    temp_idx_created = False
    target_db = "tpch_eval" if (benchmark == "tpch" and tpch_fast_index) else db
    with psycopg.connect(pg_url(target_db, password), autocommit=True) as conn:
        with conn.cursor() as cur:
            try:
                if benchmark == "tpch" and tpch_fast_index and any(q not in existing for q in ("q17", "q20")):
                    print("  [TPC-H] Building temporary lineitem(l_partkey) on tpch_eval to fetch exact q17/q20 ground truth...")
                    cur.execute("CREATE INDEX IF NOT EXISTS tmp_gt_l_partkey ON lineitem (l_partkey)")
                    cur.execute("ANALYZE lineitem")
                    temp_idx_created = True

                for qid, sql in queries:
                    if qid in existing and not existing[qid].get("timed_out"):
                        continue
                    t0 = time.perf_counter()
                    try:
                        with conn.transaction():
                            cur.execute("SET LOCAL TRANSACTION READ ONLY")
                            cur.execute(f"SET LOCAL statement_timeout = {int(timeout_s * 1000)}")
                            cur.execute(sql.strip().rstrip(";"))
                            rows = cur.fetchmany(100_001)
                            if len(rows) > 100_000:
                                raise RuntimeError("Exceeded 100k row ground-truth limit")
                        srows = serialize_result_rows(rows)
                        digest = hashlib.sha256(json.dumps(srows, sort_keys=True).encode("utf-8")).hexdigest()[:16]
                        existing[qid] = {
                            "row_count": len(srows),
                            "check_order": has_ordered_limit(sql),
                            "timed_out": False,
                            "sha256_16": digest,
                            "rows": srows,
                        }
                        elapsed = time.perf_counter() - t0
                        print(f"  [OK] {qid:6s} | rows={len(srows):5d} | {elapsed:6.2f}s | sha={digest}")
                    except Exception as exc:
                        elapsed = time.perf_counter() - t0
                        is_to = "statement timeout" in str(exc).lower()
                        existing[qid] = {
                            "row_count": None,
                            "check_order": has_ordered_limit(sql),
                            "timed_out": is_to,
                            "error": str(exc)[:200],
                            "rows": None,
                        }
                        print(f"  [{'TO' if is_to else 'ERR'}] {qid:6s} | {elapsed:6.2f}s | {str(exc)[:100]}")
                    out_path.write_text(json.dumps(existing, ensure_ascii=False), encoding="utf-8")
            finally:
                if temp_idx_created:
                    cur.execute("DROP INDEX IF EXISTS tmp_gt_l_partkey")
                    print("  [TPC-H] Dropped temporary tmp_gt_l_partkey index on tpch_eval.")

    ok_cnt = sum(1 for v in existing.values() if not v.get("timed_out") and v.get("rows") is not None)
    print(f"[GT DONE] {benchmark}: {ok_cnt}/{len(queries)} exact ground truths cached -> {out_path}")


def main() -> None:
    load_dotenv(ROOT / ".env")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    ap = argparse.ArgumentParser()
    ap.add_argument("--benchmarks", nargs="+", default=["job", "tpch", "stats_ceb"], choices=["job", "tpch", "stats_ceb"])
    ap.add_argument("--timeout-s", type=int, default=180)
    ap.add_argument("--stats-timeout-s", type=int, default=300)
    args = ap.parse_args()

    ensure_stats_ceb_eval(password)
    db_map = {"job": "imdb", "tpch": "tpch", "stats_ceb": "stats_ceb"}
    for bm in args.benchmarks:
        to_s = args.stats_timeout_s if bm == "stats_ceb" else args.timeout_s
        fetch_ground_truth(bm, db_map[bm], password, timeout_s=to_s)


if __name__ == "__main__":
    main()
