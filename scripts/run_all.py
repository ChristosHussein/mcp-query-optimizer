"""Plan, check and resume v4 benchmark runs from the measurement contract."""

from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

import psycopg
import yaml

if __package__:
    from . import run_experiment, verify_ci_gate
    from .setup.check_setup import check_local
else:
    import run_experiment
    import verify_ci_gate
    from setup.check_setup import check_local

ROOT = Path(__file__).resolve().parents[1]

BASELINES = [
    # Existing frozen baselines are checked before any commands are launched.
    ["scripts/baselines/run_baselines.py", "--baseline", "pg_default", "--benchmark", "job", "--timeout-s", "180", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "pg_default", "--benchmark", "tpch", "--timeout-s", "180", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "bao_oracle", "--benchmark", "job", "--timeout-s", "180", "--resume"],
    ["scripts/baselines/run_baselines.py", "--baseline", "llmsteer", "--benchmark", "job", "--resume"],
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


def experiment_commands(
    contract: dict, stability: bool, *, benchmarks: list[str] | None = None,
    phases: list[str] | None = None, exclude: tuple[str, ...] | list[str] = (),
) -> list[list[str]]:
    model = contract["local_llm_configuration"]
    protocol = contract["protocol"]
    commands = []
    # Apply the same selection to primary and stability seeds.
    runs = [
        run for run in contract["planned_llm_runs"]
        if (not benchmarks or run["benchmark"] in benchmarks)
        and (not phases or run["phase"] in phases)
        and f"{run['benchmark']}:{run['phase']}" not in exclude
    ]
    for seed in ([model["seed"], 137, 2026] if stability else [model["seed"]]):
        for run in sorted(runs, key=lambda x: x["benchmark"] != "tpch"):
            bm = run["benchmark"]
            if seed != model["seed"] and bm != "tpch":
                continue
            run_id = run["run_id"] if seed == model["seed"] else f"{run['run_id']}_seed{seed}"
            commands.append([
                "scripts/run_experiment.py", "--benchmark", bm, "--phase", run["phase"],
                "--run-id", run_id, "--model", model["model"], "--seed", str(seed),
                "--temperature", str(model["temperature"]), "--concurrency", str(model["concurrency"]),
                "--fixed-rounds", str(run["K"]), "--skip-fast-ms", str(protocol["skip_fast_ms"]),
                "--timeout-s", str(contract["benchmarks"][bm]["timeout_s"]), "--resume",
            ])
    return commands


def frozen_baseline(cmd: list[str]) -> bool:
    method = cmd[cmd.index("--baseline") + 1]
    bm = cmd[cmd.index("--benchmark") + 1]
    suffix = "_k" + cmd[cmd.index("--fixed-rounds") + 1] if method == "random_hints" else ""
    folder = f"results/baselines/{method}_{bm}{suffix}/"
    files = [rel for rel in verify_ci_gate.FROZEN_HASHES if rel.startswith(folder)]
    if not files or not any((ROOT / rel).exists() for rel in files):
        return False
    for rel in files:
        path = ROOT / rel
        if not path.exists() or verify_ci_gate.sha256_file(path) != verify_ci_gate.FROZEN_HASHES[rel][0]:
            raise ValueError(f"{rel}: incomplete or changed frozen baseline. Check the snapshot before resuming.")
    return True


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    contract = yaml.safe_load((ROOT / "contracts/measurement_contract.yaml").read_text(encoding="utf-8"))
    pairs = [f"{r['benchmark']}:{r['phase']}" for r in contract["planned_llm_runs"]]
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--only", choices=["all", "baselines", "experiments"], default="all")
    ap.add_argument("--benchmarks", nargs="+", choices=["tpch", "job", "stats_ceb"])
    ap.add_argument("--phases", nargs="+", type=str.upper, choices=list(contract["optimization_phases"]),
                    help="Select advisor phases across the selected benchmarks. Baselines are unaffected.")
    ap.add_argument("--exclude-phase", action="append", default=[], choices=pairs, metavar="BENCHMARK:PHASE",
                    help="Skip a specific advisor phase for every seed, e.g. tpch:A. Repeatable.")
    ap.add_argument("--include-stability", action="store_true", help="Include TPC-H seeds 137 and 2026")
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--check-only", action="store_true", help="Offline check, no services or writes")
    mode.add_argument("--preflight", action="store_true", help="Also check local services, no experiments")
    args = ap.parse_args()
    selected = args.benchmarks or list(contract["benchmarks"])
    commands = [] if args.only == "experiments" else list(BASELINES)
    if args.only == "baselines":
        if args.phases or args.exclude_phase:
            ap.error("Phase filters apply only to advisor experiments.")
    else:
        experiments = experiment_commands(contract, args.include_stability, benchmarks=selected,
                                          phases=args.phases, exclude=args.exclude_phase)
        if not experiments:
            ap.error("No planned advisor runs match the benchmark and phase filters.")
        if args.only == "experiments":
            selected = list(dict.fromkeys(cmd[cmd.index("--benchmark") + 1] for cmd in experiments))
        commands.extend(experiments)
        print(f"[SCOPE] {len(experiments)} advisor runs selected")
        if args.exclude_phase:
            print(f"[SCOPE] Excluded for every seed: {', '.join(args.exclude_phase)}")
    for bm in selected:
        count = len(list((ROOT / "benchmarks" / bm / "queries").glob("*.sql")))
        if count != contract["benchmarks"][bm]["total_queries"]:
            raise ValueError(f"{bm}: found {count} SQL files, inconsistent with the contract")

    queue = []
    for cmd in commands:
        if cmd[cmd.index("--benchmark") + 1] not in selected:
            continue
        if "--baseline" in cmd:
            if frozen_baseline(cmd):
                print(f"[FROZEN] {cmd[2]} {cmd[4]} verified, skipping")
                continue
            print(f"[PLAN] {cmd[2]} {cmd[4]} pending")
        else:
            _, _, pending, *_ = run_experiment.prepare_run(run_experiment.parse_args(cmd[1:]))
            if not pending:
                continue
        queue.append(cmd)

    print(f"[PLAN] {len(queue)} commands pending")
    if args.check_only:
        return
    if queue or args.preflight:
        need_model = any("--phase" in cmd for cmd in queue)
        check_local(selected, contract["local_llm_configuration"]["model"] if need_model else None)
    if args.preflight:
        return

    for i, cmd in enumerate(queue, 1):
        print(f"\n[{i}/{len(queue)}] {' '.join(cmd)}")
        rc = subprocess.run([sys.executable, "-u", *cmd], cwd=ROOT).returncode
        if rc != 0:
            sys.exit(f"[STOP] Command exited with code {rc}. Repeat the same command to resume.")

    print("All requested runs complete.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, RuntimeError, OSError, psycopg.Error) as exc:
        sys.exit(f"[STOP] {exc}")
