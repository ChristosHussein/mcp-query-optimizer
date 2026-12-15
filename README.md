# MCP-Driven Query Optimization Advisor for Relational Databases

This MSc thesis extends [crystaldba/postgres-mcp](https://github.com/crystaldba/postgres-mcp) (MIT) with a PostgreSQL 16 query advisor. The advisor reads execution plans and table statistics, proposes changes, and measures candidates. It uses `pg_hint_plan` for hints and HypoPG to screen proposed indexes before measuring real indexes on isolated `*_eval` clones. Rewrites are checked against cached query results.

The [v4 measurement contract](contracts/measurement_contract.yaml) defines ten primary runs with Gemma 4 12B, seed 42, and up to 20 rounds per query. Queries at or below 50 ms still get a baseline record.

| Workload | Queries | A · Hints | B · Indexes | C · Both | D · Rewrites |
| --- | ---: | :---: | :---: | :---: | :---: |
| JOB on IMDb | 113 | Yes | — | — | Yes |
| TPC-H SF 10 | 22 | Yes | Yes | Yes | Yes |
| STATS-CEB | 146 | Yes | Yes | Yes | Yes |

## Check an existing setup

Run these commands from the repository root. The offline checks read the workload, ground truth, saved baselines, checkpoints and historical evidence. They do not run benchmark queries or send model prompts.

```powershell
uv run --frozen python scripts/verify_ci_gate.py
uv run --frozen python scripts/run_all.py --check-only --exclude-phase tpch:A
```

For the prepared snapshot, expect 16 verified baselines to be skipped. A missing baseline directory is queued for computation. A partially missing or changed snapshot stops the run. Restore the matching files before continuing a frozen campaign. Computing LLMSteer from scratch can call Gemini if the embedding cache is missing.

Start PostgreSQL and Ollama with `gemma4:12b` installed. The contract specifies a 24,576-token context, flash attention and `q8_0` KV cache. The preflight checks PostgreSQL metadata, clone table names and model availability. It does not measure GPU placement, inspect the active context size or make an inference request.

```powershell
uv run --frozen python scripts/run_all.py --preflight --exclude-phase tpch:A
```

## Start or resume

The commands here select nine primary runs. They omit TPC-H hints alone following earlier trials and retain phase A for JOB and STATS-CEB. Record this selection when reporting results. Omit `--exclude-phase tpch:A` to run the full ten-run contract.

```powershell
uv run --frozen python -u scripts/run_all.py --exclude-phase tpch:A
```

Repeat the same command after an interruption. Only run one copy at a time. The runner skips completed queries and restores the last saved round from `results/experiments/<run_id>/queries.jsonl`. It validates the settings, prompt, SQL and rewrite cache before appending. It preserves an incomplete final record in a `.partial` file before repairing the log. A duplicate round, internal corruption or incompatible settings stop the run. Use a separate `--run-id` with `scripts/run_experiment.py` for a changed protocol.

- Add `--benchmarks tpch`, `--benchmarks job` or `--benchmarks stats_ceb` to limit the workload.
- Use `--phases B C D` to select advisor phases across all chosen benchmarks. Use `--exclude-phase tpch:A` to omit a single benchmark and phase pair. Both filters apply to all seeds and leave baselines unchanged.
- Add `--include-stability` to include TPC-H seeds 137 and 2026. With TPC-H phase A excluded, this adds six runs. The full contract adds eight.
- Use `--only experiments` to skip baseline planning, or `--only baselines` to omit the advisor.
- Run the paired noise check separately on each complete log. For example, after TPC-H phase B finishes, run the following command.

```powershell
uv run --frozen python scripts/verify_noise.py --input results/experiments/gemma4_12b_tpch_phaseB_indexes_k20/queries.jsonl --resume
```

## Prepare a fresh machine

Install Python 3.12 with uv, Docker Compose and Ollama. Configure `.env` with the local PostgreSQL password before starting the database.

```powershell
uv sync --frozen --python 3.12
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

**Use these loaders only for a fresh setup.** They can drop tables, recreate databases and replace workload files. Place the IMDb CSVs in `data/imdb/csv/` and the Stats source tree in `data/stats_ceb/` with its `datasets`, `scripts` and `workloads` directories. DuckDB generates TPC-H. Wait until PostgreSQL is ready before loading.

```powershell
docker compose up -d --build
uv run --frozen python scripts/setup/load_imdb.py
uv run --frozen python scripts/setup/load_tpch.py --sf 10
uv run --frozen python scripts/setup/load_stats_ceb.py
uv run --frozen python scripts/setup/setup_eval_and_ground_truth.py
```

The last command prepares the STATS-CEB evaluation clone and caches reference results under `results/cache/ground_truth/`. These caches are local. Keep each cache with its original dataset and workload. Follow the checks above before launching.

## Reproducibility and tests

The [v4 baseline snapshot](contracts/baseline_snapshot_v4.json) records hashes of existing evidence. The corrected JOB and STATS-CEB LLMSteer baselines select the alternative arm within each training fold. The [historical ledger](THESIS_LOG.md) and archived v1 reports use the original JOB files under `archive/results/v1/llmsteer_job_v1/`. Keep the snapshot, its referenced baseline files and the archived files together in version control. The integrity check covers frozen evidence and available historical reports. Live v4 experiment logs are outside that snapshot.

```powershell
uv run --frozen python tests/test_mcp_advisory.py --unit-only
uv run --frozen python tests/test_experiment_workflow.py
uv run --frozen python scripts/verify_noise.py --self-test
```
