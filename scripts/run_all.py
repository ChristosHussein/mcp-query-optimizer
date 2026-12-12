"""One-command resumable orchestrator for all non-LLM baselines and Phase A/B/C/D Gemma 4 12B runs.

Safe to Ctrl+C or shut down PC anytime — rerunning `uv run python -u scripts/run_all.py` automatically skips
completed baselines/queries and resumes the exact unfinished query & round.
"""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]

BASELINES = [
    # Full end-to-end reproducibility: pre-existing frozen baselines auto-skip via --resume when already present,
    # and run cleanly from scratch on any fresh clone of the repository!
    ["scripts/baselines/run_baselines.py", "--baseline", "pg_default", "--benchmark", "job", "--timeout-s", "180", "--run-id", "pg_default_job_v1", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "pg_default", "--benchmark", "tpch", "--timeout-s", "180", "--run-id", "pg_default_tpch_v1", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "bao_oracle", "--benchmark", "job", "--timeout-s", "180", "--run-id", "bao_oracle_all48_job_v1", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "llmsteer", "--benchmark", "job", "--bao-arm-jsonl", "results/baselines/bao_oracle_all48_job_v1/arm_latencies.jsonl", "--run-id", "llmsteer_job_v1", "--resume"],
    # Fast PostgreSQL defaults & exhaustive DP planner
    ["scripts/baselines/run_baselines.py", "--baseline", "pg_default", "--benchmark", "stats_ceb", "--timeout-s", "60", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "pg_dp", "--benchmark", "job", "--timeout-s", "180", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "pg_dp", "--benchmark", "stats_ceb", "--timeout-s", "60", "--resume"],
    # Deterministic rule-based SQL rewriter (Phase D baseline)
    ["scripts/baselines/run_baselines.py", "--baseline", "rule_rewriter", "--benchmark", "job", "--timeout-s", "180", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "rule_rewriter", "--benchmark", "tpch", "--timeout-s", "180", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "rule_rewriter", "--benchmark", "stats_ceb", "--timeout-s", "60", "--resume"],
    # Non-LLM Greedy DTA index advisor (Phase B/C baseline)
    ["scripts/baselines/run_baselines.py", "--baseline", "dta", "--benchmark", "tpch", "--timeout-s", "180", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "dta", "--benchmark", "stats_ceb", "--timeout-s", "60", "--resume"],
    # Bao Oracle (49 arms + arm_latencies.jsonl) & LLMSteer (10-fold CV) on STATS-CEB
    ["scripts/baselines/run_baselines.py", "--baseline", "bao_oracle", "--benchmark", "stats_ceb", "--timeout-s", "60", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "llmsteer", "--benchmark", "stats_ceb", "--bao-arm-jsonl", "results/baselines/bao_oracle_stats_ceb/arm_latencies.jsonl", "--resume"],
    # Budget-matched K=20 Random Hints (Phase A baseline)
    ["scripts/baselines/run_baselines.py", "--baseline", "random_hints", "--benchmark", "job", "--fixed-rounds", "20", "--timeout-s", "180", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "random_hints", "--benchmark", "stats_ceb", "--fixed-rounds", "20", "--timeout-s", "60", "--resume"],
]

EXPERIMENTS = [
    # TPC-H (22q) — fastest complete 4-phase matrix first!
    ["scripts/run_experiment.py", "--benchmark", "tpch", "--phase", "A", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "180", "--resume"],
    ["scripts/run_experiment.py", "--benchmark", "tpch", "--phase", "B", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "180", "--resume"],
    ["scripts/run_experiment.py", "--benchmark", "tpch", "--phase", "C", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "180", "--resume"],
    ["scripts/run_experiment.py", "--benchmark", "tpch", "--phase", "D", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "180", "--resume"],
    # JOB (113q) — Phases A & D (standard PK+FK schema)
    ["scripts/run_experiment.py", "--benchmark", "job", "--phase", "A", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "180", "--resume"],
    ["scripts/run_experiment.py", "--benchmark", "job", "--phase", "D", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "180", "--resume"],
    # STATS-CEB (146q) — Full 4-phase matrix
    ["scripts/run_experiment.py", "--benchmark", "stats_ceb", "--phase", "A", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "60", "--resume"],
    ["scripts/run_experiment.py", "--benchmark", "stats_ceb", "--phase", "B", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "60", "--resume"],
    ["scripts/run_experiment.py", "--benchmark", "stats_ceb", "--phase", "C", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "60", "--resume"],
    ["scripts/run_experiment.py", "--benchmark", "stats_ceb", "--phase", "D", "--model", "gemma4:12b", "--fixed-rounds", "20", "--timeout-s", "60", "--resume"],
]


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    ap = argparse.ArgumentParser(description="Resumable Master Experiment Orchestrator")
    ap.add_argument("--only", choices=["all", "baselines", "experiments"], default="all")
    args = ap.parse_args()

    queue = []
    if args.only in ("all", "baselines"):
        queue.extend(BASELINES)
    if args.only in ("all", "experiments"):
        queue.extend(EXPERIMENTS)

    for i, cmd in enumerate(queue, 1):
        print(f"\n==================== [{i}/{len(queue)}] {' '.join(cmd)} ====================")
        rc = subprocess.run([sys.executable, "-u", *cmd], cwd=ROOT).returncode
        if rc != 0:
            print(f"[STOP] Command exited with code {rc}. Re-run scripts/run_all.py to resume cleanly.")
            sys.exit(rc)

    print("\n=== ALL REQUESTED BASELINES AND EXPERIMENTS COMPLETED ===")


if __name__ == "__main__":
    main()
