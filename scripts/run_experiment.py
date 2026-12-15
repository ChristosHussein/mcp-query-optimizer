"""Unified, round-level resumable MCP Query Optimization Runner (Phases A/B/C/D).

Phases:
  A (hints)         : pg_hint_plan join order / method / scan steering
  B (indexes)       : 2-phase HypoPG (>=5% cost drop) -> real B-tree/expression/partial indexes on *_eval
  C (hints_indexes) : Joint HypoPG+hints exploration -> real indexes + pg_hint_plan on *_eval
  D (rewrites)      : Equivalence-verified read-only SQL rewrites (pglast AST + exact multiset result check)

Designed for local GPU inference (Ollama / llama.cpp OpenAI-compatible API) or any OpenAI-compatible endpoint,
with crash-safe round-level --resume, automatic orphan temp-index cleanup, compact cached pg_stats, and 0% regressions.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import defaultdict
from datetime import datetime
from datetime import timezone
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import quote

from dotenv import load_dotenv
from mcp import ClientSession
from mcp import StdioServerParameters
from mcp.client.stdio import stdio_client
from openai import AsyncOpenAI

from postgres_mcp.advisory.ground_truth import valid_ground_truth

ROOT = Path(__file__).resolve().parents[1]
BENCHMARKS = ROOT / "benchmarks"
GT_DIR = ROOT / "results" / "cache" / "ground_truth"
OUT_ROOT = ROOT / "results" / "experiments"

PHASE_PROMPTS: dict[str, str] = {
    "A": """You are an expert PostgreSQL 16 query optimization advisor using pg_hint_plan.
Goal: reduce query execution latency by fixing bad join orders, join algorithms (e.g., NestedLoop on underestimated intermediates), or scan types.

Rules:
1. Inspect EXPLAIN ANALYZE carefully — focus on [EST_ERR: ... UNDER/OVER] markers and high-loop Nested Loops.
2. ALWAYS use table ALIASES (shown as 'on table AS alias'), NEVER base table names when an alias exists.
3. Valid directives: SeqScan(a), IndexScan(a), IndexOnlyScan(a), BitmapScan(a), NoSeqScan(a), NoIndexScan(a), HashJoin(a b ...), MergeJoin(a b ...), NestLoop(a b ...), NoNestLoop(a b ...), Leading(a b c) or strictly binary nested Leading(((a b) c)).
4. In Round 1, call get_table_stats first to inspect table sizes, existing indexes, n_distinct, and correlation; you may also call explain_with_hints(analyze=False) (at most 2 tool calls per round). Never use analyze=True.
5. NEVER repeat a hint set already tried in Previous Rounds History.
6. End your turn with ONLY a valid JSON object inside ```json ... ```:
   {"action_type": "hints", "hints": "/*+ ... */", "rationale": "1-2 sentence diagnosis"}""",

    "B": """You are an expert PostgreSQL 16 index advisor using HypoPG.
Goal: propose high-impact B-tree (single, composite, immutable expression, or partial WHERE) indexes to speed up analytical queries.

Rules:
1. Inspect EXPLAIN ANALYZE for expensive Seq Scans, large Hash/Merge Joins, or Sorts on unindexed filter/join columns.
2. In Round 1, call get_table_stats first to inspect existing indexes and column stats; test candidate indexes with explain_query(analyze=False, hypothetical_indexes=[...]) (at most 2 tool calls per round) to verify PostgreSQL uses them and lowers Total Cost.
3. Prefer plain columns first; immutable expressions (e.g. substring(c_phone FROM 1 FOR 2)) and optional "where" predicates are AST-supported when needed. Propose at most 3 indexes per round.
4. NEVER repeat an index set already tried in Previous Rounds History.
5. End your turn with ONLY a valid JSON object inside ```json ... ```:
   {"action_type": "indexes", "indexes": [{"table": "lineitem", "columns": ["l_partkey", "l_quantity"], "using": "btree"}], "rationale": "1-2 sentence diagnosis"}""",

    "C": """You are an expert PostgreSQL 16 query optimization advisor combining BOTH indexes (HypoPG) AND pg_hint_plan hints.
Goal: discover physical indexes AND/OR plan hints that together achieve lower latency than either lever alone (e.g., creating a selective composite/partial index AND forcing IndexScan/HashJoin/Leading so PostgreSQL actually exploits it with the right join order).

Rules:
1. Inspect EXPLAIN ANALYZE for both missing-index Seq Scans AND bad join orders / underestimated Nested Loops.
2. In Round 1, call get_table_stats first; test joint proposals with explain_with_hints(analyze=False, hints="/*+ ... */", hypothetical_indexes=[...]) (at most 2 tool calls per round). Never use analyze=True.
3. Always use table ALIASES in hints. Propose at most 3 indexes per round; hints may be empty string "" if only indexes are needed, or indexes may be [] if only hints are needed.
4. NEVER repeat an exact (indexes, hints) combination already tried in Previous Rounds History.
5. End your turn with ONLY a valid JSON object inside ```json ... ```:
   {"action_type": "hints_indexes", "indexes": [{"table": "lineitem", "columns": ["l_partkey"], "using": "btree"}], "hints": "/*+ HashJoin(l p) */", "rationale": "1-2 sentence diagnosis"}""",

    "D": """You are an expert PostgreSQL 16 SQL query rewriter.
Goal: rewrite the SQL query into a 100% semantically equivalent, faster PostgreSQL 16 SELECT/WITH query.
High-impact algebraic rewrites include:
- Pushing down selective filters or pre-aggregating COUNT(*)/SUM/MIN/MAX in CTEs before many-to-many joins (e.g. multiplying per-key counts on pure COUNT(*) multi-table star/chain joins!).
- Decorrelating correlated subqueries (IN / EXISTS / scalar aggregates) into JOINs or lateral/GROUP BY CTEs.
- Splitting OR predicates into UNION ALL (when disjoint) or materializing selective sub-expressions (WITH cte AS MATERIALIZED (...)) to force better join cardinality estimation.

Rules:
1. The rewritten SQL MUST return the EXACT same result set (same rows, columns, NULLs, and values). Any mismatch is automatically rejected and reported back to you.
2. Pure read-only SELECT or WITH ... SELECT only. No DDL/DML/temp tables.
3. In Round 1, call get_table_stats first; test candidate rewrites with explain_query(sql=<your_rewrite>, analyze=False) (at most 2 tool calls per round) to verify syntax and lower estimated cost. Never use analyze=True.
4. NEVER repeat a rewritten SQL query already tried in Previous Rounds History.
5. End your turn with ONLY a valid JSON object inside ```json ... ``` (keep the SQL on a single line or escape newlines as \\n inside the JSON string):
   {"action_type": "rewrite", "sql": "WITH ... SELECT ...", "rationale": "1-2 sentence explanation of equivalence and speedup"}""",
}

PHASE_NAMES = {"A": "hints", "B": "indexes", "C": "hints_indexes", "D": "rewrites"}
PHASE_JSON_SCHEMAS: dict[str, str] = {
    "A": '{"action_type": "hints", "hints": "/*+ ... */", "rationale": "1-2 sentence diagnosis"}',
    "B": '{"action_type": "indexes", "indexes": [{"table": "tbl", "columns": ["col1"], "using": "btree"}], "rationale": "1-2 sentence diagnosis"}',
    "C": '{"action_type": "hints_indexes", "indexes": [{"table": "tbl", "columns": ["col1"], "using": "btree"}], "hints": "/*+ ... */", "rationale": "1-2 sentence diagnosis"}',
    "D": '{"action_type": "rewrite", "sql": "WITH ... SELECT ...", "rationale": "1-2 sentence explanation"}',
}
PHASE_TOOLS = {
    "A": {"get_table_stats", "explain_with_hints"},
    "B": {"get_table_stats", "explain_query"},
    "C": {"get_table_stats", "explain_with_hints", "explain_query"},
    "D": {"get_table_stats", "explain_query"},
}


@cache
def code_sha256() -> str:
    """Capture the runner and MCP sources even when HEAD has uncommitted changes."""
    digest = hashlib.sha256()
    files = [Path(__file__).resolve(), *(ROOT / "src/postgres_mcp").rglob("*.py")]
    for path in sorted(files, key=lambda p: p.relative_to(ROOT).as_posix()):
        digest.update(path.relative_to(ROOT).as_posix().encode() + b"\0")
        digest.update(path.read_bytes().replace(b"\r\n", b"\n") + b"\0")
    return digest.hexdigest()


def git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    except Exception:
        return "unknown"


def parse_execution_time_ms(text: str) -> float | None:
    m = re.search(r"Execution Time:\s*([0-9.]+)\s*ms", text)
    return float(m.group(1)) if m else None


def parse_root_cost(text: str) -> float | None:
    m = re.search(r"\(Cost:\s*[0-9.]+\.\.([0-9.]+)\)", text)
    return float(m.group(1)) if m else None


def structural_plan_hash(plan_text: str | None) -> str | None:
    """12-char MD5 of physical plan structure (operators, relations, aliases, indexes, filters), stripping costs/timings."""
    if not plan_text:
        return None
    lines: list[str] = []
    for line in plan_text.splitlines():
        s = line.strip()
        if not s or s.startswith(("Planning Time:", "Execution Time:", "Buffers - ")):
            continue
        cleaned = re.sub(r"\s*\(Cost:[^)]*\)", "", line)
        cleaned = re.sub(r"\s*\[(?:EstRows|Actual|EST_ERR):[^\]]*\]", "", cleaned)
        lines.append(cleaned.rstrip())
    return hashlib.md5("\n".join(lines).encode("utf-8")).hexdigest()[:12] if lines else None


def _coerce_hints(val: Any) -> str | None:
    if isinstance(val, str):
        return val.strip()
    if isinstance(val, list):
        parts = [str(x).strip() for x in val if isinstance(x, str) and str(x).strip()]
        if not parts:
            return ""
        joined = " ".join(parts)
        return joined if joined.startswith("/*+") else f"/*+ {joined} */"
    return None


def _coerce_indexes(parsed: dict[str, Any]) -> list[dict[str, Any]] | None:
    idxs = parsed.get("indexes")
    if isinstance(idxs, dict):
        idxs = [idxs]
    elif idxs is None and isinstance(parsed.get("index"), dict):
        idxs = [parsed["index"]]
    elif idxs is None and isinstance(parsed.get("table"), str) and parsed.get("columns"):
        idxs = [{k: v for k, v in parsed.items() if k in ("table", "columns", "using", "where")}]
    if isinstance(idxs, list):
        return [x for x in idxs if isinstance(x, dict) and x.get("table") and x.get("columns")]
    return None


def _normalize_proposal(parsed: Any, phase: str) -> dict[str, Any] | None:
    if not isinstance(parsed, dict):
        return None
    if phase == "A":
        h = _coerce_hints(parsed.get("hints"))
        if not h:
            h = _coerce_hints(parsed.get("hint"))
        if h:
            parsed["hints"] = h
            parsed.setdefault("action_type", "hints")
            return parsed
        return None
    if phase == "B":
        idxs = _coerce_indexes(parsed)
        if idxs:
            parsed["indexes"] = idxs
            parsed.setdefault("action_type", "indexes")
            return parsed
        return None
    if phase == "C":
        idxs = _coerce_indexes(parsed) or []
        h = _coerce_hints(parsed.get("hints"))
        if h is None:
            h = _coerce_hints(parsed.get("hint")) or ""
        if idxs or h:
            parsed["indexes"] = idxs
            parsed["hints"] = h
            parsed.setdefault("action_type", "hints_indexes")
            return parsed
        return None
    if phase == "D":
        sql_val = parsed.get("sql") or parsed.get("rewritten_sql") or parsed.get("query") or parsed.get("rewrite")
        if isinstance(sql_val, str) and sql_val.strip():
            parsed["sql"] = sql_val
            parsed.setdefault("action_type", "rewrite")
            return parsed
    return None


def extract_json_proposal(text: str | None, phase: str) -> dict[str, Any] | None:
    if not text:
        return None
    # Decode whole containers, including arrays, so an index inside one cannot
    # be mistaken for a standalone proposal. Prefer an explicit JSON fence.
    fenced = re.findall(r"```(?:json)?\s*(\{.*?)(?:```|\Z)", text, flags=re.DOTALL | re.IGNORECASE)
    source = fenced[-1] if fenced else text
    if phase == "D" and not fenced and not text.lstrip().startswith("{"):
        # A quoted query can contain braces. Only fall back to SQL if there
        # is no JSON proposal outside the code blocks, even a truncated one.
        parts = re.split(r"```sql\s*(.*?)\s*```", text, flags=re.DOTALL | re.IGNORECASE)
        source = "\n".join(parts[::2])
        if "{" not in source:
            for sql in reversed(parts[1::2]):
                if re.match(r"^(?:WITH|SELECT)\b", sql, flags=re.IGNORECASE):
                    return {"action_type": "rewrite", "sql": sql, "rationale": "(extracted from sql fence)"}
    dec = json.JSONDecoder(strict=False)
    proposal = None
    end = 0
    for match in re.finditer(r"\{|\[(?=\s*[\[{])", source):
        if match.start() < end:
            continue
        try:
            parsed, end = dec.raw_decode(source, match.start())
        except json.JSONDecodeError:
            # Retrying from the next brace can silently salvage a child of a
            # truncated response. Ask run_query for a fresh JSON reply instead.
            return None
        norm = _normalize_proposal(parsed, phase)
        if norm is not None:
            proposal = norm
    return proposal


def canonical_action_key(phase: str, proposal: dict[str, Any]) -> str | None:
    if phase == "A":
        h = str(proposal.get("hints", "")).strip()
        return h or None
    if phase == "B":
        idxs = proposal.get("indexes") or []
        if not idxs:
            return None
        return json.dumps(idxs, sort_keys=True)
    if phase == "C":
        idxs = proposal.get("indexes") or []
        h = str(proposal.get("hints") or "").strip()
        if not idxs and not h:
            return None
        return json.dumps({"indexes": idxs, "hints": h}, sort_keys=True)
    if phase == "D":
        s = str(proposal.get("sql", "")).strip().rstrip(";")
        return s or None
    return None


def _compact_table_stats(raw_json: str, sql_idents: set[str]) -> str:
    try:
        data = json.loads(raw_json)
        if not isinstance(data, dict) or not isinstance(data.get("tables"), dict):
            return raw_json[:5000]
        for tinfo in data["tables"].values():
            cols = tinfo.get("columns")
            if isinstance(cols, list) and sql_idents:
                kept = [c for c in cols if str(c.get("column", "")).lower() in sql_idents]
                tinfo["columns"] = kept if kept else cols[:8]
        return json.dumps(data, ensure_ascii=False)
    except Exception:
        return raw_json[:5000]


def mcp_tools_to_openai(mcp_tools: list[Any], allowed: set[str]) -> list[dict[str, Any]]:
    out = []
    for t in mcp_tools:
        if t.name in allowed:
            out.append({
                "type": "function",
                "function": {
                    "name": t.name,
                    "description": t.description or "",
                    "parameters": t.inputSchema or {"type": "object", "properties": {}},
                },
            })
    return out


async def call_mcp(session: ClientSession, db_lock: asyncio.Lock, name: str, arguments: dict[str, Any], serialize: bool) -> str:
    if serialize:
        async with db_lock:
            res = await session.call_tool(name, arguments=arguments)
    else:
        res = await session.call_tool(name, arguments=arguments)
    parts = [getattr(c, "text", str(c)) for c in res.content]
    text = "\n".join(parts)
    if getattr(res, "isError", False) or text.startswith("Error:"):
        # Invalid SQL is useful proposal feedback. Service outages invalidate the round.
        if any(reason in text.lower() for reason in (
            "connection attempt failed", "connection refused", "connection is closed",
            "server closed the connection", "pool timeout", "couldn't get a connection",
            "eval_database_uri", "unknown tool", "permission denied for database",
        )):
            raise ConnectionError(f"MCP {name} unavailable: {text[:250]}")
    return text


async def call_llm_with_retry(client: AsyncOpenAI, req: dict[str, Any], max_retries: int = 5) -> Any:
    delay = 2.0
    for attempt in range(max_retries + 1):
        try:
            return await client.chat.completions.create(**req)
        except Exception as exc:
            status = getattr(exc, "status_code", None)
            if status in (400, 401, 403, 404, 422) or attempt >= max_retries:
                raise
            await asyncio.sleep(min(delay, 30.0))
            delay *= 2.0
    raise RuntimeError("Unreachable")


async def evaluate_proposal(
    session: ClientSession,
    db_lock: asyncio.Lock,
    phase: str,
    sql: str,
    base_ms: float,
    base_cost: float | None,
    base_plan_hash: str | None,
    proposal: dict[str, Any] | None,
    eval_timeout_s: int,
    action_cache: dict[str, dict[str, Any]],
    plan_hash_cache: dict[str, float],
    gt_entry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if not proposal:
        return {"proposed_action": None, "action_valid": False, "estimated_cost": None, "execution_latency_ms": None, "timed_out": False, "plan_hash": None, "feedback": "Failed to parse JSON proposal."}

    key = canonical_action_key(phase, proposal)
    if not key:
        return {"proposed_action": None, "action_valid": False, "estimated_cost": None, "execution_latency_ms": None, "timed_out": False, "plan_hash": None, "feedback": "Empty proposal."}

    if key in action_cache:
        cached = dict(action_cache[key])
        cached["feedback"] = f"[CACHED] {cached.get('feedback', '')}".strip()
        return cached

    # -------- PHASE A: Hints --------
    if phase == "A":
        hints = str(proposal["hints"]).strip()
        # Fast ~1ms dry-run EXPLAIN to deduplicate identical physical plans (eliminates no-op jitter wins)
        raw_dry = await call_mcp(session, db_lock, "explain_with_hints", {"sql": sql, "hints": hints, "analyze": False, "timeout_seconds": eval_timeout_s}, serialize=False)
        try:
            dry = json.loads(raw_dry)
        except Exception:
            res = {"proposed_action": hints, "action_valid": False, "estimated_cost": None, "execution_latency_ms": None, "timed_out": False, "plan_hash": None, "feedback": raw_dry[:300]}
            action_cache[key] = res
            return res
        dry_hr = dry.get("hint_report", {})
        dry_ph = structural_plan_hash(dry.get("plan_text"))
        if dry_ph and dry_ph in plan_hash_cache:
            cached_lat = plan_hash_cache[dry_ph]
            tag = "[IDENTICAL_PLAN_TO_BASELINE]" if dry_ph == base_plan_hash else f"[PLAN_HASH_CACHED:{dry_ph}]"
            res = {
                "proposed_action": dry.get("hints", hints),
                "action_valid": bool(dry_hr.get("used")) and not dry_hr.get("errors"),
                "estimated_cost": dry.get("total_cost"),
                "execution_latency_ms": cached_lat,
                "timed_out": False,
                "plan_hash": dry_ph,
                "feedback": f"{tag} Same physical plan (reused {cached_lat:.1f}ms); propose a structurally different join order/method. used={dry_hr.get('used')} not_used={dry_hr.get('not_used')}",
                "plan_text": dry.get("plan_text"),
            }
            action_cache[key] = res
            return res

        # 1 warm-up + 1 timed EXPLAIN ANALYZE
        raw_w = await call_mcp(session, db_lock, "explain_with_hints", {"sql": sql, "hints": hints, "analyze": True, "timeout_seconds": eval_timeout_s}, serialize=True)
        if "statement timeout" in raw_w.lower():
            res = {"proposed_action": hints, "action_valid": False, "estimated_cost": dry.get("total_cost"), "execution_latency_ms": float(eval_timeout_s * 1000), "timed_out": True, "plan_hash": dry_ph, "feedback": f"Hint plan timed out ({eval_timeout_s}s cap)."}
            action_cache[key] = res
            return res
        raw = await call_mcp(session, db_lock, "explain_with_hints", {"sql": sql, "hints": hints, "analyze": True, "timeout_seconds": eval_timeout_s}, serialize=True)
        if "statement timeout" in raw.lower():
            res = {"proposed_action": hints, "action_valid": False, "estimated_cost": dry.get("total_cost"), "execution_latency_ms": float(eval_timeout_s * 1000), "timed_out": True, "plan_hash": dry_ph, "feedback": f"Hint plan timed out ({eval_timeout_s}s cap)."}
            action_cache[key] = res
            return res
        try:
            data = json.loads(raw)
        except Exception:
            res = {"proposed_action": hints, "action_valid": False, "estimated_cost": None, "execution_latency_ms": None, "timed_out": False, "plan_hash": dry_ph, "feedback": raw[:300]}
            action_cache[key] = res
            return res
        hr = data.get("hint_report", {})
        valid = bool(hr.get("used")) and not hr.get("errors")
        ph = structural_plan_hash(data.get("plan_text")) or dry_ph
        exec_lat = data.get("execution_time_ms")
        if ph and exec_lat is not None:
            plan_hash_cache.setdefault(ph, float(exec_lat))
        res = {
            "proposed_action": data.get("hints", hints),
            "action_valid": valid,
            "estimated_cost": data.get("total_cost"),
            "execution_latency_ms": exec_lat,
            "timed_out": False,
            "plan_hash": ph,
            "feedback": f"used={hr.get('used')} not_used={hr.get('not_used')} warnings={hr.get('warnings')}",
            "plan_text": data.get("plan_text"),
        }
        action_cache[key] = res
        return res

    # -------- PHASE B: Indexes --------
    if phase == "B":
        indexes = proposal.get("indexes", [])[:3]
        raw_p1 = await call_mcp(session, db_lock, "explain_query", {"sql": sql, "analyze": False, "hypothetical_indexes": indexes}, serialize=False)
        p1_cost = parse_root_cost(raw_p1)
        if p1_cost is None:
            res = {"proposed_action": indexes, "action_valid": False, "estimated_cost": None, "execution_latency_ms": None, "timed_out": False, "feedback": f"HypoPG error: {raw_p1[:250]}"}
            action_cache[key] = res
            return res
        cost_drop = ((base_cost - p1_cost) / base_cost) if (base_cost and base_cost > 0) else 1.0
        if cost_drop < 0.05:
            res = {"proposed_action": indexes, "action_valid": True, "estimated_cost": p1_cost, "execution_latency_ms": None, "timed_out": False, "feedback": f"Filtered in Phase 1 (HypoPG cost drop {cost_drop*100:.1f}% < 5%)."}
            action_cache[key] = res
            return res
        raw_p2 = await call_mcp(session, db_lock, "evaluate_real_indexes", {"sql": sql, "indexes": indexes, "warmup_runs": 1, "timed_runs": 1, "timeout_seconds": eval_timeout_s}, serialize=True)
        if "statement timeout" in raw_p2.lower():
            res = {"proposed_action": indexes, "action_valid": False, "estimated_cost": p1_cost, "execution_latency_ms": float(eval_timeout_s * 1000), "timed_out": True, "feedback": f"Phase 2 timed out ({eval_timeout_s}s)."}
            action_cache[key] = res
            return res
        try:
            data = json.loads(raw_p2)
            ph = structural_plan_hash(data.get("plan_text"))
            exec_lat = data.get("median_execution_ms")
            fb = f"Phase 2 real index verified (build_ms={data.get('index_build_times_ms')}, HypoPG drop={cost_drop*100:.1f}%)."
            if ph and ph == base_plan_hash:
                exec_lat = base_ms
                fb = f"[IDENTICAL_PLAN_TO_BASELINE] Index unused in real plan; reused baseline {base_ms:.1f}ms. " + fb
            res = {
                "proposed_action": indexes,
                "action_valid": True,
                "estimated_cost": data.get("total_cost", p1_cost),
                "execution_latency_ms": exec_lat,
                "timed_out": False,
                "plan_hash": ph,
                "feedback": fb,
                "plan_text": data.get("plan_text"),
            }
        except Exception:
            res = {"proposed_action": indexes, "action_valid": False, "estimated_cost": p1_cost, "execution_latency_ms": None, "timed_out": False, "plan_hash": None, "feedback": f"Phase 2 error: {raw_p2[:250]}"}
        action_cache[key] = res
        return res

    # -------- PHASE C: Joint Hints + Indexes --------
    if phase == "C":
        indexes = (proposal.get("indexes") or [])[:3]
        hints = str(proposal.get("hints") or "").strip()
        action_obj = {"indexes": indexes, "hints": hints}
        if not indexes:
            # Hints-only round inside Phase C -> evaluate directly via Phase A path
            sub = await evaluate_proposal(session, db_lock, "A", sql, base_ms, base_cost, base_plan_hash, {"hints": hints}, eval_timeout_s, {}, plan_hash_cache)
            sub["proposed_action"] = action_obj
            action_cache[key] = sub
            return sub
        if not hints:
            # Indexes-only round inside Phase C -> evaluate directly via Phase B path
            sub = await evaluate_proposal(session, db_lock, "B", sql, base_ms, base_cost, base_plan_hash, {"indexes": indexes}, eval_timeout_s, {}, plan_hash_cache)
            sub["proposed_action"] = action_obj
            action_cache[key] = sub
            return sub
        # Both indexes AND hints! Phase-1 HypoPG + hints cost check -> Phase-2 real index + hints on *_eval
        raw_p1 = await call_mcp(session, db_lock, "explain_with_hints", {"sql": sql, "hints": hints, "analyze": False, "hypothetical_indexes": indexes, "timeout_seconds": eval_timeout_s}, serialize=False)
        try:
            d1 = json.loads(raw_p1)
            p1_cost = d1.get("total_cost")
        except Exception:
            res = {"proposed_action": action_obj, "action_valid": False, "estimated_cost": None, "execution_latency_ms": None, "timed_out": False, "feedback": f"Phase-1 HypoPG+hints error: {raw_p1[:250]}"}
            action_cache[key] = res
            return res
        # Only a scan of a proposed HypoPG index can bypass the joint cost filter.
        uses_hypo = bool(d1.get("used_hypothetical_indexes"))
        cost_drop = ((base_cost - p1_cost) / base_cost) if (base_cost and p1_cost and base_cost > 0) else 0.0
        if cost_drop < 0.05 and not uses_hypo:
            res = {"proposed_action": action_obj, "action_valid": True, "estimated_cost": p1_cost, "execution_latency_ms": None, "timed_out": False, "feedback": f"Filtered in Phase 1 (index unused and cost drop {cost_drop*100:.1f}% < 5%)."}
            action_cache[key] = res
            return res
        raw_p2 = await call_mcp(session, db_lock, "evaluate_real_indexes", {"sql": sql, "indexes": indexes, "hints": hints, "warmup_runs": 1, "timed_runs": 1, "timeout_seconds": eval_timeout_s}, serialize=True)
        if "statement timeout" in raw_p2.lower():
            res = {"proposed_action": action_obj, "action_valid": False, "estimated_cost": p1_cost, "execution_latency_ms": float(eval_timeout_s * 1000), "timed_out": True, "feedback": f"Phase-2 Hints+Indexes timed out ({eval_timeout_s}s)."}
            action_cache[key] = res
            return res
        try:
            data = json.loads(raw_p2)
            hr = data.get("hint_report", {})
            valid = not hr.get("errors")
            ph = structural_plan_hash(data.get("plan_text"))
            exec_lat = data.get("median_execution_ms")
            fb = f"Phase-2 Hints+Indexes verified (build_ms={data.get('index_build_times_ms')}, hints_used={hr.get('used')}, warnings={hr.get('warnings')})."
            if ph and ph == base_plan_hash:
                exec_lat = base_ms
                fb = f"[IDENTICAL_PLAN_TO_BASELINE] Same physical plan as baseline; reused {base_ms:.1f}ms. " + fb
            res = {
                "proposed_action": action_obj,
                "action_valid": valid,
                "estimated_cost": data.get("total_cost", p1_cost),
                "execution_latency_ms": exec_lat,
                "timed_out": False,
                "plan_hash": ph,
                "feedback": fb,
                "plan_text": data.get("plan_text"),
            }
        except Exception:
            res = {"proposed_action": action_obj, "action_valid": False, "estimated_cost": p1_cost, "execution_latency_ms": None, "timed_out": False, "plan_hash": None, "feedback": f"Phase-2 error: {raw_p2[:250]}"}
        action_cache[key] = res
        return res

    # -------- PHASE D: Equivalence-Verified SQL Rewrites --------
    rewritten_sql = str(proposal["sql"]).strip()
    if gt_entry is None or gt_entry.get("rows") is None:
        return {"proposed_action": rewritten_sql, "action_valid": False, "estimated_cost": None, "execution_latency_ms": None, "timed_out": False, "plan_hash": None, "feedback": "No ground-truth result set cached for this query; cannot verify equivalence."}

    args_mcp = {
        "rewritten_sql": rewritten_sql,
        "expected_rows_json": json.dumps(gt_entry["rows"]),
        "check_order": bool(gt_entry.get("check_order", False)),
        "warmup_runs": 1,
        "timed_runs": 1,
        "timeout_seconds": eval_timeout_s,
    }
    raw = await call_mcp(session, db_lock, "evaluate_sql_rewrite", args_mcp, serialize=True)
    if "statement timeout" in raw.lower():
        res = {"proposed_action": rewritten_sql, "action_valid": False, "estimated_cost": None, "execution_latency_ms": float(eval_timeout_s * 1000), "timed_out": True, "plan_hash": None, "feedback": f"Rewritten query timed out ({eval_timeout_s}s cap)."}
        action_cache[key] = res
        return res
    try:
        data = json.loads(raw)
    except Exception:
        res = {"proposed_action": rewritten_sql, "action_valid": False, "estimated_cost": None, "execution_latency_ms": None, "timed_out": False, "plan_hash": None, "feedback": f"Rewrite error: {raw[:300]}"}
        action_cache[key] = res
        return res
    eq_ok = bool(data.get("equivalent"))
    ph = structural_plan_hash(data.get("plan_text")) if eq_ok else None
    exec_lat = data.get("median_execution_ms") if eq_ok else None
    fb = f"equiv={eq_ok}: {data.get('equivalence_detail')}"
    if eq_ok and ph and ph in plan_hash_cache:
        exec_lat = plan_hash_cache[ph]
        tag = "[IDENTICAL_PLAN_TO_BASELINE]" if ph == base_plan_hash else f"[PLAN_HASH_CACHED:{ph}]"
        fb = f"{tag} {fb} (reused {exec_lat:.1f}ms; propose a rewrite that changes the physical plan)"
    elif eq_ok and ph and exec_lat is not None:
        plan_hash_cache[ph] = float(exec_lat)
    res = {
        "proposed_action": rewritten_sql,
        "action_valid": eq_ok,
        "estimated_cost": data.get("total_cost"),
        "execution_latency_ms": exec_lat,
        "timed_out": False,
        "plan_hash": ph,
        "feedback": fb,
        "plan_text": data.get("plan_text"),
    }
    action_cache[key] = res
    return res


def history_line(row: dict[str, Any]) -> str:
    return (
        f"- Round {row['round_index']}: action={json.dumps(row['proposed_action'])[:300]} | valid={row['action_valid']} | "
        f"latency_ms={row['execution_latency_ms']} | feedback={row['feedback'][:200]}"
    )


def append_record(out_fh: Any, row: dict[str, Any]) -> None:
    out_fh.write(json.dumps(row, ensure_ascii=False, allow_nan=False) + "\n")
    out_fh.flush()
    os.fsync(out_fh.fileno())


def baseline_timeout(response: str) -> bool:
    if parse_execution_time_ms(response) is not None:
        return False
    if "statement timeout" in response.lower():
        return True
    raise RuntimeError(f"Unusable baseline EXPLAIN ANALYZE response: {response[:250]}")


async def run_query(
    qid: str,
    sql: str,
    existing_rows: list[dict[str, Any]],
    args: argparse.Namespace,
    client: AsyncOpenAI,
    session: ClientSession,
    openai_tools: list[dict[str, Any]],
    db_lock: asyncio.Lock,
    file_lock: asyncio.Lock,
    out_fh: Any,
    run_id: str,
    commit: str,
    gt_entry: dict[str, Any] | None,
    config_hash: str,
) -> None:
    phase = args.phase
    system_prompt = PHASE_PROMPTS[phase]
    existing_rows = sorted(existing_rows, key=lambda x: x["round_index"])
    done_rounds = {r["round_index"] for r in existing_rows}

    # Check if already finished or skipped
    if existing_rows:
        r0 = existing_rows[0]
        if r0["round_index"] == 0 and args.skip_fast_ms > 0 and not r0.get("timed_out") and r0.get("execution_latency_ms") is not None and float(r0["execution_latency_ms"]) <= args.skip_fast_ms:
            return
        if args.fixed_rounds in done_rounds:
            return

    # Round 0 baseline (either resume from logged R0 or measure fresh)
    if 0 in done_rounds:
        r0 = existing_rows[0]
        base_ms = float(r0["execution_latency_ms"])
        base_cost = r0.get("estimated_cost")
        base_timed_out = bool(r0.get("timed_out"))
        base_plan = r0["plan_text"]
        base_plan_hash = r0["plan_hash"]
    else:
        raw = await call_mcp(session, db_lock, "explain_query", {"sql": sql, "analyze": True}, serialize=True)
        if not baseline_timeout(raw):
            raw = await call_mcp(session, db_lock, "explain_query", {"sql": sql, "analyze": True}, serialize=True)
        base_timed_out = baseline_timeout(raw)
        if base_timed_out:
            base_plan = await call_mcp(session, db_lock, "explain_query", {"sql": sql, "analyze": False}, serialize=False)
            base_ms = float(args.timeout_s * 1000)
        else:
            base_plan = raw
            base_ms = parse_execution_time_ms(raw)
        base_cost = parse_root_cost(base_plan)
        if base_cost is None or base_ms is None:
            raise RuntimeError(f"Missing baseline plan or time for {qid}: {base_plan[:250]}")
        base_plan_hash = structural_plan_hash(base_plan)
        r0 = {
            "run_id": run_id,
            "git_commit": commit,
            "code_sha256": code_sha256(),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "benchmark": args.benchmark,
            "phase": phase,
            "phase_name": PHASE_NAMES[phase],
            "query_id": qid,
            "model": args.model,
            "seed": args.seed,
            "round_index": 0,
            "config_hash": config_hash,
            "settings": {k: getattr(args, k) for k in ("fixed_rounds", "temperature", "max_tokens", "timeout_s", "skip_fast_ms", "concurrency")},
            "plan_text": base_plan,
            "proposed_action": None,
            "action_valid": True,
            "estimated_cost": base_cost,
            "execution_latency_ms": base_ms,
            "timed_out": base_timed_out,
            "plan_hash": base_plan_hash,
            "feedback": "baseline",
            "rationale": None,
            "tools_called": [],
            "llm_calls": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "thought_tokens": 0,
            "llm_wall_time_ms": 0.0,
        }
        async with file_lock:
            append_record(out_fh, r0)

        if args.skip_fast_ms > 0 and not base_timed_out and base_ms <= args.skip_fast_ms:
            print(f"  [SKIP<={args.skip_fast_ms:.0f}ms] {qid:6s} | base={base_ms:8.1f} ms")
            return

    # Reconstruct state from any already-completed rounds (round-level resume!)
    best_ms = base_ms
    best_action: Any = None
    history: list[str] = []
    action_cache: dict[str, dict[str, Any]] = {}
    plan_hash_cache: dict[str, float] = {base_plan_hash: base_ms} if base_plan_hash else {}
    stats_cache: dict[str, str] = {}
    sql_idents = {m.lower() for m in re.findall(r"[a-zA-Z_][a-zA-Z0-9_]*", sql)}
    cum_calls = cum_in = cum_out = cum_th = 0
    cum_wall = 0.0
    last_plan: str | None = None

    for prev in existing_rows:
        ri = prev["round_index"]
        if ri == 0:
            continue
        p_lat = prev.get("execution_latency_ms")
        p_ph = prev.get("plan_hash")
        if p_ph and p_lat is not None and not prev.get("timed_out"):
            plan_hash_cache.setdefault(str(p_ph), float(p_lat))
        if prev.get("action_valid") and not prev.get("timed_out") and p_lat is not None and float(p_lat) < best_ms * 0.98:
            best_ms = float(p_lat)
            best_action = prev.get("proposed_action")
        history.append(history_line(prev))
        if prev.get("plan_text"):
            last_plan = prev["plan_text"]
        if prev.get("action_key"):
            action_cache.setdefault(prev["action_key"], prev)
        stats_cache.update(prev.get("new_stats", {}))
        cum_calls = int(prev.get("llm_calls") or cum_calls)
        cum_in = int(prev.get("prompt_tokens") or cum_in)
        cum_out = int(prev.get("completion_tokens") or cum_out)
        cum_th = int(prev.get("thought_tokens") or cum_th)
        cum_wall = float(prev.get("llm_wall_time_ms") or cum_wall)

    start_round = max(done_rounds) + 1 if done_rounds else 1
    if start_round > 1:
        print(f"  [RESUME] {qid:6s} from Round {start_round}/{args.fixed_rounds} (best={best_ms:.1f} ms)")

    for r in range(start_round, args.fixed_rounds + 1):
        hist_block = "\n".join(history[-12:]) if history else "(none yet — Round 1)"
        last_block = f"\n### Last Evaluated Plan\n```\n{last_plan[:3500]}\n```\n" if last_plan else ""
        prompt = (
            f"### Round {r}/{args.fixed_rounds} (Phase {phase}: {PHASE_NAMES[phase]})\n"
            f"Baseline latency: {base_ms:.2f} ms | Best latency so far: {best_ms:.2f} ms | Best action: {best_action}\n\n"
            f"### Original SQL Query\n```sql\n{sql.strip()}\n```\n\n"
            f"### Baseline EXPLAIN\n```\n{base_plan[:4500]}\n```\n"
            f"{last_block}\n"
            f"### Previous Rounds History\n{hist_block}\n\n"
            "Propose a NEW optimization (not yet tried above) as a ```json ... ``` block."
        )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": prompt},
        ]
        tool_calls_used = 0
        tools_called: list[str] = []
        final_text: str | None = None
        new_stats: dict[str, str] = {}

        try:
            while True:
                tools_allowed = tool_calls_used < 2
                req: dict[str, Any] = {
                    "model": args.model,
                    "messages": messages,
                    "temperature": args.temperature,
                    "max_tokens": args.max_tokens,
                    "presence_penalty": 0.3,
                    "seed": args.seed,
                }
                if tools_allowed and openai_tools:
                    req["tools"] = openai_tools
                    req["tool_choice"] = "auto"

                t0 = time.perf_counter()
                resp = await call_llm_with_retry(client, req)
                cum_wall += (time.perf_counter() - t0) * 1000.0
                cum_calls += 1
                if resp.usage:
                    cum_in += int(resp.usage.prompt_tokens or 0)
                    cum_out += int(resp.usage.completion_tokens or 0)
                    det = getattr(resp.usage, "completion_tokens_details", None)
                    if det and getattr(det, "reasoning_tokens", None):
                        cum_th += int(det.reasoning_tokens)

                msg = resp.choices[0].message
                if not msg.tool_calls or not tools_allowed:
                    reasoning_txt = getattr(msg, "reasoning", None) or getattr(msg, "reasoning_content", None) or ""
                    final_text = msg.content or ""
                    # 1-shot grammar-constrained JSON serialization nudge whenever msg.content lacks a valid proposal
                    # (reasoning_effort="none" prevents a 2nd thinking-token cutoff and runs in ~0.5-1.5s)
                    if extract_json_proposal(final_text, phase) is None:
                        snippet = (msg.content or reasoning_txt[-4500:])[:4500]
                        if snippet:
                            messages.append({"role": "assistant", "content": snippet})
                        messages.append({
                            "role": "user",
                            "content": (
                                "Output ONLY a single valid raw JSON object matching this exact schema "
                                f"(no markdown fences, no commentary): {PHASE_JSON_SCHEMAS[phase]}"
                            ),
                        })
                        req2: dict[str, Any] = {
                            "model": args.model,
                            "messages": messages,
                            "temperature": 0.0,
                            "max_tokens": 2048,
                            "presence_penalty": 0.0,
                            "seed": args.seed,
                            "reasoning_effort": "none",
                            "response_format": {"type": "json_object"},
                        }
                        t1 = time.perf_counter()
                        resp2 = await call_llm_with_retry(client, req2)
                        cum_wall += (time.perf_counter() - t1) * 1000.0
                        cum_calls += 1
                        if resp2.usage:
                            cum_in += int(resp2.usage.prompt_tokens or 0)
                            cum_out += int(resp2.usage.completion_tokens or 0)
                        final_text = resp2.choices[0].message.content or ""
                    break

                messages.append({
                    "role": "assistant",
                    "content": msg.content or "",
                    "tool_calls": [tc.model_dump(exclude_none=True) for tc in msg.tool_calls],
                })
                for tc in msg.tool_calls:
                    tool_calls_used += 1
                    if tool_calls_used > 2:
                        tool_out = "Tool budget reached. Output your final ```json ... ``` proposal now."
                    else:
                        tname = tc.function.name
                        tools_called.append(tname)
                        try:
                            t_args = json.loads(tc.function.arguments or "{}")
                            if tname == "get_table_stats":
                                tbls = sorted(str(t).strip().lower() for t in (t_args.get("tables") or []) if str(t).strip())
                                ckey = ",".join(tbls)
                                if ckey in stats_cache:
                                    tool_out = stats_cache[ckey]
                                else:
                                    raw_st = await call_mcp(session, db_lock, tname, {"tables": tbls}, serialize=False)
                                    tool_out = _compact_table_stats(raw_st, sql_idents)
                                    if not tool_out.startswith("Error:"):
                                        stats_cache[ckey] = new_stats[ckey] = tool_out
                            elif tname in ("explain_query", "explain_with_hints"):
                                t_args["analyze"] = False
                                if phase != "D":
                                    t_args["sql"] = sql  # Enforce canonical query SQL for non-rewrite phases
                                tool_out = await call_mcp(session, db_lock, tname, t_args, serialize=False)
                            else:
                                tool_out = f"Tool '{tname}' is not enabled in Phase {phase}."
                        except ConnectionError:
                            raise
                        except Exception as exc:
                            tool_out = f"Tool error: {exc}"
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": tool_out[:5500]})
                if tool_calls_used >= 2:
                    messages.append({"role": "user", "content": "Tool budget exhausted. Output ONLY your final ```json ... ``` proposal now."})
        except Exception as exc:
            raise RuntimeError(f"{qid} round {r} failed. Resume to retry this round.") from exc

        # Dynamic timeout cap for fast abort of bad plans/rewrites
        eval_to = args.timeout_s
        if phase in ("A", "C", "D") and not base_timed_out:
            eval_to = min(args.timeout_s, max(15, math.ceil(2.5 * best_ms / 1000.0)))

        proposal = extract_json_proposal(final_text, phase)
        eval_out = await evaluate_proposal(
            session, db_lock, phase, sql, base_ms, base_cost, base_plan_hash,
            proposal, eval_to, action_cache, plan_hash_cache, gt_entry,
        )

        if eval_out.get("plan_text"):
            last_plan = eval_out["plan_text"]

        exec_ms = eval_out["execution_latency_ms"]
        if eval_out.get("plan_hash") and exec_ms is not None and not eval_out["timed_out"]:
            plan_hash_cache.setdefault(eval_out["plan_hash"], float(exec_ms))
        if eval_out["action_valid"] and not eval_out["timed_out"] and exec_ms is not None and exec_ms < best_ms * 0.98:
            best_ms = exec_ms
            best_action = eval_out["proposed_action"]

        rec = {
            "run_id": run_id,
            "git_commit": commit,
            "code_sha256": code_sha256(),
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "benchmark": args.benchmark,
            "phase": phase,
            "phase_name": PHASE_NAMES[phase],
            "query_id": qid,
            "model": args.model,
            "seed": args.seed,
            "round_index": r,
            "action_key": canonical_action_key(phase, proposal) if proposal else None,
            "plan_text": eval_out.get("plan_text"),
            "new_stats": new_stats,
            "proposed_action": eval_out["proposed_action"],
            "action_valid": eval_out["action_valid"],
            "estimated_cost": eval_out["estimated_cost"],
            "execution_latency_ms": exec_ms,
            "timed_out": eval_out["timed_out"],
            "plan_hash": eval_out.get("plan_hash"),
            "feedback": eval_out["feedback"],
            "rationale": (proposal or {}).get("rationale"),
            "tools_called": tools_called,
            "llm_calls": cum_calls,
            "prompt_tokens": cum_in,
            "completion_tokens": cum_out,
            "thought_tokens": cum_th,
            "llm_wall_time_ms": round(cum_wall, 2),
        }
        async with file_lock:
            append_record(out_fh, rec)
        history.append(history_line(rec))

    speedup = base_ms / best_ms if best_ms > 0 else 1.0
    print(f"  [DONE] {qid:6s} | base={base_ms:8.1f} ms -> best={best_ms:8.1f} ms ({speedup:5.2f}x) | calls={cum_calls} tok={cum_in+cum_out:,}")


def read_checkpoint(path: Path, run_id: str, config_hash: str, queries: set[str], args: argparse.Namespace,
                    *, repair_tail: bool = False) -> dict[str, list[dict[str, Any]]]:
    """Validate before appending. Only an unterminated last record is recoverable."""
    by_query: dict[str, list[dict[str, Any]]] = defaultdict(list)
    if not path.exists():
        return by_query
    raw = path.read_bytes()
    valid_bytes = len(raw)
    for line_no, line in enumerate(raw.split(b"\n"), start=1):
        if not line.strip():
            continue
        try:
            row = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            if raw.endswith(b"\n") or line_no != raw.count(b"\n") + 1:
                raise ValueError(f"{path}:{line_no}: corrupt record before end of file") from exc
            valid_bytes -= len(line)
            break
        qid = row.get("query_id")
        if qid not in queries or row.get("round_index") != len(by_query[qid]) or row["round_index"] > args.fixed_rounds:
            raise ValueError(f"{path}:{line_no}: unexpected query, duplicate or missing round for {qid}")
        if (row.get("run_id"), row.get("benchmark"), row.get("phase"), row.get("model"), row.get("seed")) != (
            run_id, args.benchmark, args.phase, args.model, args.seed
        ):
            raise ValueError(f"{path}:{line_no}: run identity mismatch. Use a separate --run-id.")
        if not by_query[qid] and (row.get("config_hash") != config_hash or not row.get("plan_text")):
            raise ValueError(f"{path}:{line_no}: settings, SQL, cache or checkpoint format changed. Use a separate --run-id.")
        by_query[qid].append(row)

    if raw and not raw.endswith(b"\n"):
        if not repair_tail:
            print(f"[CHECK] {path}: interrupted final line, recoverable on resume")
        elif valid_bytes == len(raw):
            with path.open("ab") as fh:
                fh.write(b"\n")
        else:
            backup = path.with_suffix(f".{time.time_ns()}.partial")
            backup.write_bytes(raw[valid_bytes:])
            with path.open("r+b") as fh:
                fh.truncate(valid_bytes)
            print(f"[RESUME] Saved incomplete last record to {backup}")
    return by_query


def prepare_run(args: argparse.Namespace, *, repair_tail: bool = False):
    if min(args.fixed_rounds, args.concurrency, args.timeout_s, args.max_tokens) < 1:
        raise ValueError("Rounds, concurrency, timeout and token budget must be positive.")
    if args.phase in ("B", "C") and args.benchmark == "job":
        raise ValueError("JOB has no evaluation clone for indexes.")
    qdir = BENCHMARKS / args.benchmark / "queries"
    queries = {p.stem: p.read_text(encoding="utf-8") for p in sorted(qdir.glob("*.sql"))}
    want = set(args.queries) if args.queries is not None else set(queries)
    if not want or not want <= queries.keys():
        raise ValueError(f"Empty workload or unknown queries: {sorted(want - queries.keys())}")
    gt_data: dict[str, Any] = {}
    if args.phase == "D":
        gt_path = GT_DIR / f"{args.benchmark}.json"
        if not gt_path.exists():
            raise FileNotFoundError(f"Missing {gt_path}. Run scripts/setup/setup_eval_and_ground_truth.py first.")
        gt_data = json.loads(gt_path.read_text(encoding="utf-8"))
        for qid in want:
            if not valid_ground_truth(gt_data.get(qid), queries[qid]):
                raise ValueError(f"Missing or invalid ground truth for {qid} in {gt_path}")

    model_slug = re.sub(r"[^a-zA-Z0-9]+", "_", args.model).strip("_").lower()
    seed_suffix = "" if args.seed == 42 else f"_seed{args.seed}"
    run_id = args.run_id or f"{model_slug}_{args.benchmark}_phase{args.phase}_{PHASE_NAMES[args.phase]}_k{args.fixed_rounds}{seed_suffix}"
    if not re.fullmatch(r"[a-zA-Z0-9_-][a-zA-Z0-9_.-]*", run_id):
        raise ValueError("Use a single directory name for --run-id.")
    out_path = OUT_ROOT / run_id / "queries.jsonl"
    settings = {k: getattr(args, k) for k in (
        "benchmark", "phase", "model", "seed", "fixed_rounds", "temperature",
        "max_tokens", "timeout_s", "skip_fast_ms", "concurrency",
    )}
    config = dict(settings, format_version=1, prompt=PHASE_PROMPTS[args.phase], schema=PHASE_JSON_SCHEMAS[args.phase],
                  sql=queries, ground_truth=gt_data, endpoint=args.base_url)
    config_hash = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()
    if out_path.exists() and not (args.overwrite or args.resume):
        raise FileExistsError(f"{out_path} exists. Pass --resume to continue or --overwrite to restart.")
    existing = read_checkpoint(out_path, run_id, config_hash, set(queries), args, repair_tail=repair_tail) if args.resume else {}
    pending = []
    for qid, sql in queries.items():
        if qid not in want:
            continue
        prior = existing.get(qid, [])
        if prior and (prior[-1]["round_index"] == args.fixed_rounds or (
            args.skip_fast_ms > 0 and not prior[0]["timed_out"] and prior[0]["execution_latency_ms"] <= args.skip_fast_ms
        )):
            continue
        pending.append((qid, sql))
    print(f"[PLAN] {run_id}: {len(pending)}/{len(want)} queries pending")
    return run_id, out_path, pending, existing, gt_data, config_hash


async def async_main(args: argparse.Namespace) -> None:
    load_dotenv(ROOT / ".env")
    password = os.environ.get("POSTGRES_PASSWORD", "postgres")
    host = os.environ.get("PGHOST", "localhost")
    port = os.environ.get("PGPORT", "5432")
    user = os.environ.get("PGUSER", "postgres")

    db_map = {"job": "imdb", "tpch": "tpch", "stats_ceb": "stats_ceb"}
    eval_map = {"tpch": "tpch_eval", "stats_ceb": "stats_ceb_eval"}
    db_name = db_map[args.benchmark]
    eval_db = eval_map.get(args.benchmark)

    if args.phase in ("B", "C") and not eval_db:
        raise ValueError(f"Phase {args.phase} ({PHASE_NAMES[args.phase]}) requires an *_eval clone database; none configured for '{args.benchmark}'.")

    run_id, out_path, all_queries, existing_by_q, gt_data, config_hash = prepare_run(args, repair_tail=True)
    if not all_queries:
        return
    out_path.parent.mkdir(parents=True, exist_ok=True)
    env = dict(os.environ)
    env["PG_MCP_TIMEOUT_SECONDS"] = str(args.timeout_s)
    uri = f"postgresql://{quote(user, safe='')}:{quote(password, safe='')}@{host}:{port}"
    env["DATABASE_URI"] = f"{uri}/{db_name}"
    if eval_db:
        env["EVAL_DATABASE_URI"] = f"{uri}/{eval_db}"
    else:
        env.pop("EVAL_DATABASE_URI", None)

    server_params = StdioServerParameters(command=sys.executable, args=["-m", "postgres_mcp"], env=env)
    api_key = os.environ.get(args.api_key_env, "ollama")
    client = AsyncOpenAI(base_url=args.base_url, api_key=api_key, timeout=300.0, max_retries=0)
    commit = git_commit()

    print(f"=== Run {run_id} | benchmark={args.benchmark} ({len(all_queries)}q) | phase={args.phase} ({PHASE_NAMES[args.phase]}) | K={args.fixed_rounds} | model={args.model} ===")

    db_lock = asyncio.Lock()
    file_lock = asyncio.Lock()
    sem = asyncio.Semaphore(args.concurrency)
    mode = "a" if (args.resume and out_path.exists()) else "w"

    async with client, stdio_client(server_params) as (read_stream, write_stream):
        async with ClientSession(read_stream, write_stream) as session:
            await session.initialize()
            if args.phase in ("B", "C"):
                cln = await call_mcp(session, db_lock, "cleanup_orphan_eval_indexes", {}, serialize=True)
                if cln.startswith("Error:"):
                    raise RuntimeError(f"Eval clone cleanup failed: {cln[:250]}")
                print(f"[STARTUP] Eval clone cleanup: {cln.strip()}")
            mcp_tools = (await session.list_tools()).tools
            required = PHASE_TOOLS[args.phase] | {"explain_query"}
            if args.phase in ("B", "C"):
                required |= {"evaluate_real_indexes"}
            if args.phase == "D":
                required |= {"evaluate_sql_rewrite"}
            missing = required - {t.name for t in mcp_tools}
            if missing:
                raise RuntimeError(f"Missing MCP tools: {sorted(missing)}")
            openai_tools = mcp_tools_to_openai(mcp_tools, PHASE_TOOLS[args.phase])

            with out_path.open(mode, encoding="utf-8") as out_fh:
                async def _worker(qid: str, sql: str) -> None:
                    async with sem:
                        await run_query(
                            qid, sql, existing_by_q.get(qid, []), args, client, session,
                            openai_tools, db_lock, file_lock, out_fh, run_id, commit, gt_data.get(qid), config_hash,
                        )

                await asyncio.gather(*(_worker(q, s) for q, s in all_queries))

    print(f"=== Finished {run_id} -> {out_path} ===")


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Unified Phase A/B/C/D Resumable MCP Experiment Runner")
    ap.add_argument("--benchmark", required=True, choices=["job", "tpch", "stats_ceb"])
    ap.add_argument("--phase", required=True, choices=["A", "B", "C", "D"])
    ap.add_argument("--model", required=True, help="Model ID (e.g. gemma4:12b, gemma4:26b)")
    ap.add_argument("--fixed-rounds", type=int, default=20)
    ap.add_argument("--skip-fast-ms", type=float, default=50.0)
    ap.add_argument("--timeout-s", type=int)
    ap.add_argument("--concurrency", type=int, default=1)
    ap.add_argument("--temperature", type=float, default=0.2)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--max-tokens", type=int, default=4096)
    ap.add_argument("--base-url", default="http://127.0.0.1:11434/v1")
    ap.add_argument("--api-key-env", default="OLLAMA_API_KEY")
    ap.add_argument("--queries", nargs="*", default=None, help="Optional subset of query IDs")
    ap.add_argument("--run-id", default=None)
    mode = ap.add_mutually_exclusive_group()
    mode.add_argument("--resume", action="store_true")
    mode.add_argument("--overwrite", action="store_true")
    ap.add_argument("--check-only", action="store_true", help="Validate inputs and resume state offline.")
    args = ap.parse_args(argv)
    if args.timeout_s is None:
        args.timeout_s = 60 if args.benchmark == "stats_ceb" else 180
    return args


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(line_buffering=True)
    args = parse_args()
    if args.check_only:
        prepare_run(args)
    else:
        asyncio.run(async_main(args))


if __name__ == "__main__":
    main()
