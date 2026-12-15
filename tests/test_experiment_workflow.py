"""Offline runner checks. Synthetic responses and temporary checkpoints only."""

import asyncio
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import numpy as np
import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from postgres_mcp.advisory.ground_truth import rows_digest, sql_digest, valid_ground_truth
from postgres_mcp.explain import ExplainPlanTool
from scripts import run_all, run_experiment as runner, verify_ci_gate, verify_noise
from scripts.baselines import run_baselines as baselines


def response(payload):
    message = SimpleNamespace(content=json.dumps(payload), tool_calls=[])
    return SimpleNamespace(usage=None, choices=[SimpleNamespace(message=message)])


class WorkflowTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.enterContext(patch.object(runner, "OUT_ROOT", self.root))
        self.args = runner.parse_args([
            "--benchmark", "tpch", "--phase", "B", "--model", "offline", "--fixed-rounds", "2",
            "--queries", "q01", "--resume",
        ])

    def test_contract_coverage(self):
        contract = yaml.safe_load((ROOT / "contracts/measurement_contract.yaml").read_text(encoding="utf-8"))
        main = [runner.parse_args(cmd[1:]) for cmd in run_all.experiment_commands(contract, False)]
        self.assertEqual({a.run_id for a in main}, {r["run_id"] for r in contract["planned_llm_runs"]})
        for a in main:
            self.assertEqual(a.timeout_s, contract["benchmarks"][a.benchmark]["timeout_s"])
        expanded = run_all.experiment_commands(contract, True)
        self.assertEqual(len({runner.parse_args(cmd[1:]).run_id for cmd in expanded}), len(main) + 8)
        self.assertEqual(runner.parse_args(["--phase", "A", "--benchmark", "stats_ceb", "--model", "m"]).timeout_s, 60)

    def test_phase_filters_apply_to_each_seed(self):
        contract = yaml.safe_load((ROOT / "contracts/measurement_contract.yaml").read_text(encoding="utf-8"))
        for stability, expected in ((False, 9), (True, 15)):
            cmds = run_all.experiment_commands(contract, stability, exclude=["tpch:A"])
            selected = [runner.parse_args(cmd[1:]) for cmd in cmds]
            self.assertEqual(len(selected), expected)
            self.assertEqual({a.benchmark for a in selected if a.phase == "A"}, {"job", "stats_ceb"})
        cmds = run_all.experiment_commands(contract, True, benchmarks=["tpch"], phases=["B", "D"])
        selected = [runner.parse_args(cmd[1:]) for cmd in cmds]
        self.assertEqual({(a.benchmark, a.phase, a.seed) for a in selected},
                         {("tpch", p, s) for p in ("B", "D") for s in (42, 137, 2026)})
        self.assertEqual(run_all.experiment_commands(contract, False, benchmarks=["job"], phases=["B"]), [])

    def test_versions_are_separate(self):
        old = verify_ci_gate.resolve_run_jsonl("llmsteer_job_v1")
        current = verify_ci_gate.resolve_run_jsonl("llmsteer_job")
        self.assertNotEqual(old, current)
        self.assertTrue(all("fold_alt_arm_index" in r for r in verify_ci_gate.load_jsonl(current)))
        self.assertTrue(all("fold_alt_arm_index" not in r for r in verify_ci_gate.load_jsonl(old)))

    def test_changed_baseline_blocks_launch(self):
        cmd = next(c for c in run_all.BASELINES if c[2:5] == ["llmsteer", "--benchmark", "job"])
        self.assertTrue(run_all.frozen_baseline(cmd))
        with patch.object(verify_ci_gate, "sha256_file", return_value="changed"):
            with self.assertRaisesRegex(ValueError, "changed frozen baseline"):
                run_all.frozen_baseline(cmd)

    def test_llmsteer_arms_exclude_held_out_queries(self):
        for bm in ("job", "stats_ceb"):
            base = ROOT / "results/baselines"
            arms = {}
            for row in verify_ci_gate.load_jsonl(base / f"bao_oracle_{bm}/arm_latencies.jsonl"):
                arms.setdefault(row["query_id"], {})[row["arm_index"]] = row["execution_latency_ms"]
            ids = sorted(arms)
            saved = {r["query_id"]: r["fold_alt_arm_index"] for r in
                     verify_ci_gate.load_jsonl(base / f"llmsteer_{bm}/queries.jsonl")}
            self.assertEqual(set(saved), set(ids))
            for held_out in np.array_split(np.random.RandomState(42).permutation(len(ids)), 10):
                test = {ids[i] for i in held_out}
                train = [arms[q] for q in ids if q not in test]
                best = max(range(1, 49), key=lambda a: sum(max(0, r[0] - r[a]) for r in train))
                self.assertEqual({saved[q] for q in test}, {best})

    async def test_random_hints_resume_replays_seeded_draws(self):
        path = self.root / "queries.jsonl"
        sql = "SELECT * FROM foo a JOIN bar b ON a.id=b.id"
        fake = AsyncMock(return_value={"hint_report": {"used": ["HashJoin"]}, "execution_time_ms": 70})
        with (
            patch.object(baselines, "load_queries", return_value=[("q1", sql), ("q2", sql)]),
            patch.object(baselines, "DbConnPool", return_value=AsyncMock()),
            patch.object(baselines.psycopg, "connect"),
            patch.object(baselines, "timed_explain", return_value=(150, 100, False)),
            patch.object(baselines, "explain_with_hints", fake),
        ):
            args = ("job", "mock", "", 4, 180, 50, path, None)
            await baselines.run_random_hints(*args, resume=False, seed=137)
            rows = verify_ci_gate.load_jsonl(path)
            self.assertEqual(len(rows), 10)
            path.write_text("".join(json.dumps(r) + "\n" for r in rows[:7]))
            fake.reset_mock()
            await baselines.run_random_hints(*args, resume=True, seed=137)
            self.assertEqual(fake.await_count, 6)
            self.assertEqual([r["proposed_action"] for r in rows],
                             [r["proposed_action"] for r in verify_ci_gate.load_jsonl(path)])

    def test_reference_cache_integrity(self):
        sql = "SELECT 1 ORDER BY 1 LIMIT 1"
        entry = dict(row_count=1, rows=[[1]], check_order=True, sha256_16=rows_digest([[1]]))
        self.assertTrue(valid_ground_truth(entry, sql))
        self.assertFalse(valid_ground_truth(entry, "SELECT 1"))
        entry["sql_sha256"] = sql_digest(sql)
        self.assertTrue(valid_ground_truth(entry, sql))
        self.assertFalse(valid_ground_truth(entry, "SELECT 2 ORDER BY 1 LIMIT 1"))
        self.assertFalse(valid_ground_truth(dict(entry, rows=[[2]]), sql))
        self.assertFalse(valid_ground_truth(dict(entry, timed_out=True), sql))

    def test_partial_tail_and_incompatible_settings(self):
        rid, path, _, _, _, key = runner.prepare_run(self.args)
        path.parent.mkdir()
        r0 = dict(run_id=rid, query_id="q01", round_index=0, phase="B", benchmark="tpch", model="offline",
                  seed=42, config_hash=key, plan_text="plan", timed_out=False, execution_latency_ms=150)
        line = json.dumps(r0).encode() + b"\n"
        tail = b'{"query_id":"q01","partial":"\xe2'
        path.write_bytes(line + tail)
        runner.prepare_run(self.args)
        self.assertEqual(path.read_bytes(), line + tail)
        self.args.temperature = 0.9
        with self.assertRaises(ValueError):
            runner.prepare_run(self.args, repair_tail=True)
        self.assertEqual(path.read_bytes(), line + tail)
        self.args.temperature = 0.2
        runner.prepare_run(self.args, repair_tail=True)
        self.assertEqual(path.read_bytes(), line)
        self.assertEqual(next(path.parent.glob("*.partial")).read_bytes(), tail)
        for damaged in (line + line, line + b"bad\n" + line):
            path.write_bytes(damaged)
            with self.assertRaises(ValueError):
                runner.prepare_run(self.args, repair_tail=True)
            self.assertEqual(path.read_bytes(), damaged)

    async def test_resume_reuses_context_and_action_after_outage(self):
        rid, path, queries, _, _, key = runner.prepare_run(self.args)
        path.parent.mkdir()
        baseline = "Execution Time: 150.0 ms\nSeq Scan (Cost: 0.00..500.00) [Actual: rows]"
        proposal = {"indexes": [{"table": "lineitem", "columns": ["l_orderkey"]}]}
        db = AsyncMock(side_effect=[
            baseline, baseline, "Index Scan (Cost: 0.00..100.00)",
            json.dumps({"plan_text": "Index Scan using tmp", "median_execution_ms": 70}),
        ])
        llm = AsyncMock(side_effect=[response(proposal), ConnectionError("offline"), response(proposal)])

        async def run(prior):
            with path.open("a", encoding="utf-8") as fh:
                await runner.run_query(*queries[0], prior, self.args, None, None, [], asyncio.Lock(),
                                       asyncio.Lock(), fh, rid, "mock", None, key)

        with patch.object(runner, "call_mcp", db), patch.object(runner, "call_llm_with_retry", llm):
            with self.assertRaisesRegex(RuntimeError, "round 2"):
                await run([])
            prior = runner.prepare_run(self.args)[3]["q01"]
            self.assertEqual(len(prior), 2)
            await run(prior)
        self.assertEqual(llm.await_args_list[1].args[1]["messages"], llm.await_args_list[2].args[1]["messages"])
        self.assertEqual(db.await_count, 4)
        _, _, remaining, rows, _, _ = runner.prepare_run(self.args)
        self.assertFalse(remaining)
        self.assertIn("[CACHED]", rows["q01"][-1]["feedback"])
        self.assertEqual(rows["q01"][-1]["llm_calls"], 2)

    async def test_joint_filter_and_real_index(self):
        proposal = {"indexes": [{"table": "t", "columns": ["a"]}], "hints": "IndexScan(t)"}
        for names in ([], ["<123>btree_t_a"]):
            dry = {"plan_text": "Index Scan using pk", "total_cost": 100, "used_hypothetical_indexes": names}
            db = AsyncMock(side_effect=[json.dumps(dry), json.dumps({"median_execution_ms": 50})])
            with patch.object(runner, "call_mcp", db):
                result = await runner.evaluate_proposal(None, asyncio.Lock(), "C", "SELECT 1", 150,
                                                        100, "base", proposal, 30, {}, {})
            self.assertEqual(db.await_count, 2 if names else 1)
            self.assertEqual(result["execution_latency_ms"], 50 if names else None)

    async def test_parameterized_analyze(self):
        tool = ExplainPlanTool(None)
        with patch("postgres_mcp.explain.explain_plan.check_postgres_version_requirement",
                   new=AsyncMock(return_value=(True, ""))):
            self.assertEqual(await tool.replace_query_parameters_if_needed("SELECT 1 LIMIT $1"), ("SELECT 1 LIMIT $1", True))
            with patch.object(tool, "_run_explain_query", new=AsyncMock()) as run:
                await tool.explain_analyze("SELECT 1 LIMIT $1")
                self.assertNotIn("$1", run.await_args.args[0])
                self.assertFalse(run.await_args.kwargs["generic_plan"])

    def test_timeout_and_llmsteer_replay(self):
        self.assertTrue(runner.baseline_timeout("Error: canceling statement due to statement timeout"))
        with self.assertRaises(RuntimeError):
            runner.baseline_timeout("Error: connection dropped")
        path = self.root / "queries.jsonl"
        path.write_text(json.dumps(dict(query_id="q01", benchmark="job", method_id="llmsteer_baseline", round_index=0,
                                        pg_default_latency_ms=10, execution_latency_ms=20, proposed_action="no_hashjoin")))
        _, kind, _, summary = verify_noise._load_best_actions(path)
        _, settings, _ = verify_noise._prepare_opt_execution(kind, "SELECT 1", summary["q01"]["best_action"])
        self.assertEqual(settings, ["SET LOCAL enable_hashjoin = off"])


if __name__ == "__main__":
    unittest.main()
