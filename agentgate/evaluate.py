"""Score agent runs on a gold set: did the task succeed, and how efficient was the path?

The path comes from the gateway's audit log, so evaluation needs no extra
instrumentation in the agent. A run that reaches the goal with 7 tool calls
where 3 were expected succeeds, but wastes steps, tokens and money; the
efficiency score shows that. Agents are not deterministic, so each case runs
several times and the success rate comes with a 95% Wilson interval.
"""
import json
import math
from pathlib import Path

CALL_EVENTS = ("ok", "denied", "error")


def tool_path(audit_path, tenant, session):
    """Tool calls of one session, in order, and its cost in EUR (tools + model tokens)."""
    calls, eur = [], 0.0
    path = Path(audit_path)
    if not path.exists():  # nothing audited yet: the agent made no call
        return calls, eur
    for line in path.read_text(encoding="utf-8").splitlines():
        r = json.loads(line)
        if r.get("tenant") != tenant or r.get("session") != session:
            continue
        if r["event"] in CALL_EVENTS:
            calls.append({"tool": r["tool"], "event": r["event"]})
        if r["event"] in ("ok", "charge"):
            eur += r.get("eur", 0.0)
    return calls, eur


def _in_order(expected, done):
    it = iter(done)
    return all(any(t == e for t in it) for e in expected)


def score_run(expected, calls, success):
    """expected: tool names in the intended order; calls: from tool_path."""
    done = [c["tool"] for c in calls if c["event"] == "ok"]
    return {
        "success": bool(success),
        "calls": len(calls),
        "extra_calls": max(len(calls) - len(expected), 0),
        "denied": sum(c["event"] == "denied" for c in calls),
        "path_ok": _in_order(expected, done),
        # 1.0 = succeeded with exactly the expected number of calls; failed runs score 0
        "efficiency": (len(expected) / max(len(calls), len(expected), 1)) if success else 0.0,
    }


def wilson(k, n, z=1.96):
    """95% interval for a success rate of k out of n."""
    if n == 0:
        return 0.0, 1.0
    p = k / n
    d = 1 + z * z / n
    c = (p + z * z / (2 * n)) / d
    h = z * math.sqrt(p * (1 - p) / n + z * z / (4 * n * n)) / d
    return max(0.0, c - h), min(1.0, c + h)


def summarize(runs):
    """runs: dicts from score_run, each with 'eur' and 'seconds' added."""
    n = len(runs)
    k = sum(r["success"] for r in runs)
    lo, hi = wilson(k, n)
    mean = lambda key: sum(r[key] for r in runs) / n if n else 0.0  # noqa: E731
    return {"runs": n, "success_rate": k / n if n else 0.0, "ci95": (lo, hi),
            "path_ok_rate": mean("path_ok"), "efficiency": mean("efficiency"),
            "extra_calls": mean("extra_calls"), "eur": mean("eur"), "seconds": mean("seconds")}
