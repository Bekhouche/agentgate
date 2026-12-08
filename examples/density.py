"""Density test: how many agents can share one local LLM server?

N simulated agents run at once. Each step is one LLM call followed by a tool wait
(agents spend most of their time waiting on tools). A quarter of the agents are
"interactive" (priority 0), the rest "batch" (priority 1). Requests go through a
PriorityGate with a few server slots; the same load is also run with every agent at
the same priority (FIFO) to show what priority buys.

Run (Lemonade on this machine):
    python examples/density.py --base-url http://127.0.0.1:8050/api/v1 --model Qwen3-1.7B-GGUF
"""
import argparse
import asyncio
import json
import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentgate.router import post_json  # noqa: E402
from agentgate.scheduler import PriorityGate  # noqa: E402


def pct(xs, q):
    xs = sorted(xs)
    return xs[min(len(xs) - 1, int(q * len(xs)))] if xs else float("nan")


async def agent(i, prio, cls, a, gate, rows):
    for step in range(a.steps):
        async with gate.slot(prio) as waited:
            t0 = time.perf_counter()
            resp = await asyncio.to_thread(
                post_json, f"{a.base_url}/chat/completions",
                {"model": a.model, "max_tokens": a.max_tokens, "temperature": 0,
                 "messages": [{"role": "user", "content": f"/no_think Agent {i}, step {step}: "
                               "name one next action for a failing CI job, in one short sentence."}]}, {})
            llm = time.perf_counter() - t0
        rows.append({"cls": cls, "wait": waited, "llm": llm,
                     "tokens": (resp.get("usage") or {}).get("completion_tokens", 0)})
        await asyncio.sleep(a.tool_wait)


async def run(n, a, priority):
    gate, rows = PriorityGate(a.slots), []
    n_inter = max(1, n // 4)
    t0 = time.perf_counter()
    # same agents in both modes; in FIFO mode the interactive ones simply get no priority
    await asyncio.gather(*(agent(i, 0 if (priority and i < n_inter) else 1,
                                 "interactive" if i < n_inter else "batch", a, gate, rows)
                           for i in range(n)))
    return rows, time.perf_counter() - t0


def summary(n, mode, rows, wall):
    out = {"agents": n, "mode": mode, "wall_s": round(wall, 1),
           "llm_calls_per_s": round(len(rows) / wall, 2),
           "tokens_per_s": round(sum(r["tokens"] for r in rows) / wall, 1)}
    for cls in ("interactive", "batch"):
        step = [r["wait"] + r["llm"] for r in rows if r["cls"] == cls]
        if step:
            out[f"{cls}_p50_s"] = round(statistics.median(step), 2)
            out[f"{cls}_p95_s"] = round(pct(step, 0.95), 2)
    out["llm_only_p50_s"] = round(statistics.median(r["llm"] for r in rows), 2)
    return out


def main():
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--base-url", default="http://127.0.0.1:8050/api/v1")
    p.add_argument("--model", default="Qwen3-1.7B-GGUF")
    p.add_argument("--agents", default="1,4,8,16")
    p.add_argument("--steps", type=int, default=3)
    p.add_argument("--tool-wait", type=float, default=1.0, help="seconds an agent waits on a tool per step")
    p.add_argument("--slots", type=int, default=2, help="requests allowed at the server at once")
    p.add_argument("--max-tokens", type=int, default=32)
    p.add_argument("--out", default="density_results.json")
    a = p.parse_args()

    print("warm-up (loads the model)...", flush=True)
    post_json(f"{a.base_url}/chat/completions", {"model": a.model, "max_tokens": 4,
              "messages": [{"role": "user", "content": "/no_think hi"}]}, {})
    results = []
    for n in map(int, a.agents.split(",")):
        for mode, prio in (("priority", True), ("fifo", False)):
            rows, wall = asyncio.run(run(n, a, prio))
            s = summary(n, mode, rows, wall)
            results.append(s)
            print(json.dumps(s), flush=True)
    Path(a.out).write_text(json.dumps({"config": vars(a), "results": results}, indent=2))
    print(f"saved {a.out}")


if __name__ == "__main__":
    main()
