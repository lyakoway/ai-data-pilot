"""ReAct-loop evaluation: completion, budget exhaustion, grounding (B5).

The golden questions route into the agent's ReAct loop via
_is_complex_question; the SQL harness (eval_sql_full) covers the linear
planner path — this one measures the LOOP, which had no numbers at all.

Usage (from backend/):
    python scripts/eval_loop.py --model zai:glm-4.5-flash [--runs 2] [--limit N]
Mock provider refuses: demo answers would measure nothing.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import e2e_bench  # noqa: E402
import eval_sql_full as esf  # noqa: E402  — git_rev/sha256/wilson_ci/probe_model_version

from app.agents.atlas import _is_complex_question, run_atlas  # noqa: E402
from app.llm.registry import get_provider  # noqa: E402
from app.tenancy import DEFAULT_WORKSPACE_ID  # noqa: E402

GOLDEN = Path(__file__).resolve().parent.parent / "tests" / "golden" / "loop_golden_v1.jsonl"
OUT_DIR = esf.OUT_DIR
MAX_LOOP_STEPS = 6  # mirrors app/agents/tools.py — for the summary only


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


async def one_run(model_id: str, case: dict[str, Any], run_i: int) -> dict[str, Any]:
    """One agent run over one golden question -> the harness row (B5 fields)."""
    from app.llm.usage import collect_usage

    t0 = time.perf_counter()
    with collect_usage() as usage:
        data = await run_atlas(case["question"], model_id=model_id,
                               workspace_id=DEFAULT_WORKSPACE_ID)
    steps = data.get("steps") or []
    tools = [s.get("tool") for s in steps]
    path = "loop" if "agent" in tools else "linear"
    status = data.get("status")
    answer = data.get("answer") or ""
    tokens = usage.as_dict() or {}
    return {
        "id": case["id"],
        "run": run_i,
        "router_hit": _is_complex_question(case["question"]),
        "path": path,
        "status": status,
        "finished": path == "loop" and status == "ok",
        "finish_called": "finish" in tools,
        "budget_exhausted": status == "error" and "не завершил анализ" in answer,
        "n_steps": len(steps),
        "tools": tools,
        "llm_calls": sum(1 for t in tools if t == "agent"),
        "row_count": data.get("row_count") or 0,
        "numeric_grounding": e2e_bench.numeric_grounding(
            answer, data.get("rows") or [], (data.get("insights") or {}).get("highlights") or []),
        "latency_ms": int((time.perf_counter() - t0) * 1000),
        "prompt_tokens": tokens.get("prompt_tokens"),
        "completion_tokens": tokens.get("completion_tokens"),
        "cached_prompt_tokens": tokens.get("cached_prompt_tokens"),
        "sql": (data.get("sql") or "")[:300] or None,
        "answer": answer[:300],
    }


def pct(n: int, d: int) -> float:
    return round(n / d * 100, 1) if d else 0.0


async def main_async(args: argparse.Namespace) -> dict[str, Any]:
    provider = get_provider(args.model)
    if provider.provider == "mock":
        raise SystemExit(
            f"Provider for {args.model!r} resolved to mock — demo answers would "
            "measure nothing. Aborting."
        )

    cases = load_jsonl(GOLDEN)
    if args.limit:
        cases = cases[: args.limit]

    rows: list[dict[str, Any]] = []
    t_suite = time.perf_counter()
    for case in cases:
        for run_i in range(1, args.runs + 1):
            print(f"  [{case['id']} run{run_i}] …", flush=True)
            try:
                row = await one_run(args.model, case, run_i)
            except Exception as e:  # noqa: BLE001 — infra failures (SDK timeout, 429, network)
                row = {"id": case["id"], "run": run_i, "router_hit": _is_complex_question(case["question"]),
                       "path": "infra", "status": "infra_error", "finished": False,
                       "finish_called": False, "budget_exhausted": False, "n_steps": 0, "tools": [],
                       "llm_calls": 0, "row_count": 0, "numeric_grounding": None,
                       "latency_ms": 0, "prompt_tokens": None, "completion_tokens": None,
                       "cached_prompt_tokens": None, "sql": None,
                       "answer": f"harness: {type(e).__name__}: {str(e)[:150]}"}
            rows.append(row)
            print(f"    {row['path']:<6} status={row['status']} finished={row['finished']} "
                  f"steps={row['n_steps']} calls={row['llm_calls']} "
                  f"{row['latency_ms']}ms", flush=True)
    suite_wall_s = round(time.perf_counter() - t_suite, 1)

    loop_rows = [r for r in rows if r["path"] == "loop"]
    finished = [r for r in loop_rows if r["finished"]]
    exhausted = [r for r in loop_rows if r["budget_exhausted"]]
    grounded = [r for r in rows if r["numeric_grounding"] is not None]
    lo, hi = esf.wilson_ci(len(finished), len(loop_rows))
    with_tokens = [r for r in rows if r.get("prompt_tokens") is not None]
    by_question: dict[str, dict[str, Any]] = {}
    for r in rows:
        q = by_question.setdefault(r["id"], {"n": 0, "finished": 0, "budget_exhausted": 0,
                                             "linear_routed": 0, "mean_steps": [],
                                             "grounding_ok": None})
        q["n"] += 1
        q["finished"] += r["finished"]
        q["budget_exhausted"] += r["budget_exhausted"]
        q["linear_routed"] += r["path"] == "linear"
        q["mean_steps"].append(r["n_steps"])
        if r["numeric_grounding"] is not None:
            q["grounding_ok"] = (q["grounding_ok"] or 0) + r["numeric_grounding"]
    for q in by_question.values():
        q["mean_steps"] = round(statistics.mean(q["mean_steps"]), 1) if q["mean_steps"] else 0

    summary = {
        "model": args.model,
        "n": len(rows),
        "n_loop": len(loop_rows),
        "loop_completion_rate": pct(len(finished), len(loop_rows)),
        "loop_completion_wilson95": [lo, hi],
        "finish_called_share": pct(sum(1 for r in loop_rows if r["finish_called"]), len(loop_rows)),
        "mean_steps": round(statistics.mean([r["n_steps"] for r in loop_rows]), 1) if loop_rows else 0,
        "max_steps_available": MAX_LOOP_STEPS,
        "budget_exhausted_pct": pct(len(exhausted), len(loop_rows)),
        "linear_routed_pct": pct(sum(1 for r in rows if r["path"] == "linear"), len(rows)),
        "numeric_grounding_rate": pct(sum(1 for g in grounded if g), len(grounded)) if grounded else None,
        "tokens": {
            "prompt": sum(r["prompt_tokens"] or 0 for r in with_tokens),
            "completion": sum(r["completion_tokens"] or 0 for r in with_tokens),
            "cached_prompt": sum(r["cached_prompt_tokens"] or 0 for r in with_tokens),
            "runs_with_usage": len(with_tokens),
        },
        "by_question": by_question,
        "suite_wall_s": suite_wall_s,
    }

    version = await esf.probe_model_version(args.model)
    manifest = {
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "git_rev": esf.git_rev(),
        "model": version,
        "golden_set": {
            "path": str(GOLDEN.relative_to(esf.BACKEND_DIR)),
            "n_cases": len(cases),
            "sha256": esf.sha256(GOLDEN.read_text()),
        },
        "router": "questions enter the ReAct loop via _is_complex_question; "
                  "linear_routed_pct shows the share the router sent to the plain planner",
        "limit": args.limit,
        "runs_per_question": args.runs,
    }
    return {"summary": summary, "manifest": manifest, "details": rows}


def main() -> None:
    parser = argparse.ArgumentParser(description="ReAct loop evaluation (completion rate)")
    parser.add_argument("--model", default="zai:glm-4.5-flash")
    parser.add_argument("--limit", type=int, default=None)
    parser.add_argument("--runs", type=int, default=2)
    args = parser.parse_args()

    result = asyncio.run(main_async(args))
    s = result["summary"]
    print("\n" + "=" * 64)
    print(f"LOOP EVAL — {s['model']} (n={s['n']}, loop n={s['n_loop']})")
    print("=" * 64)
    print(f"  Loop Completion Rate   : {s['loop_completion_rate']}%  "
          f"(Wilson95 {s['loop_completion_wilson95'][0]}–{s['loop_completion_wilson95'][1]}%)")
    print(f"  finish called          : {s['finish_called_share']}%  "
          f"mean steps {s['mean_steps']} / {s['max_steps_available']}")
    print(f"  Budget exhausted       : {s['budget_exhausted_pct']}%")
    print(f"  Routed linear          : {s['linear_routed_pct']}%")
    print(f"  Numeric grounding      : {s['numeric_grounding_rate']}%")
    print(f"  Tokens                 : {s['tokens']}")
    print("  by question:")
    for qid, m in s["by_question"].items():
        print(f"    {qid:<8} n={m['n']} finished={m['finished']}/{m['n']} "
              f"exhausted={m['budget_exhausted']} linear={m['linear_routed']} "
              f"steps={m['mean_steps']} grounding_ok={m['grounding_ok']}")

    OUT_DIR.mkdir(exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S")
    path = OUT_DIR / f"eval_loop_{args.model.replace(':', '_')}_{stamp}.json"
    path.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\nSaved → {path}")


if __name__ == "__main__":
    main()
