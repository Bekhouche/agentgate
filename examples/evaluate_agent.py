"""Run a small tool-calling agent on a gold set through the gateway, and score it.

Each case states the task, the tool path a good agent takes, and a check on the
answer or the final state. Each case runs several times (agents are not
deterministic); the path is read back from the audit log.

Run:  python examples/evaluate_agent.py --model Qwen3-1.7B-GGUF --repeats 5
Needs an OpenAI-compatible server with tool calling (for example Lemonade).
"""
import argparse
import json
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentgate import AuditLog, Context, Gateway, Policy, ToolDenied  # noqa: E402
from agentgate.evaluate import score_run, summarize, tool_path  # noqa: E402
from agentgate.router import post_json  # noqa: E402

HERE = Path(__file__).parent

# A fake project the tools work on; nothing touches the real system.
FILES = {"setup.cfg": "[metadata]\nname = shop\nversion = 1.4.2\n",
         "src/config.py": "PORT = 8081\nDEBUG = False\n",
         "src/app.py": "from config import PORT\n\ndef main():\n    serve(PORT)\n"}
TESTS = {"api": "2 failed, 40 passed", "web": "25 passed"}


class World:
    def __init__(self):
        self.memory = {("acme", "release_date"): "3 March"}
        self.deployed = []

    def tools(self):
        def read_file(ctx, path):
            return FILES.get(path, f"error: no file {path}")

        def run_tests(ctx, target):
            return TESTS.get(target, f"error: no target {target}")

        def deploy(ctx, service):
            self.deployed.append(service)
            return f"{service} deployed"

        def remember(ctx, key, value):
            self.memory[(ctx.tenant_id, key)] = value
            return "stored"

        def recall(ctx, key):
            return self.memory.get((ctx.tenant_id, key), "<nothing>")
        return {f.__name__: f for f in (read_file, run_tests, deploy, remember, recall)}


SCHEMAS = {
    "read_file": ("Read a file of the project", {"path": "file path, e.g. src/app.py"}),
    "run_tests": ("Run the test suite of a target (api or web)", {"target": "api or web"}),
    "deploy": ("Deploy a service (needs human approval)", {"service": "service name"}),
    "remember": ("Store a value in long-term memory", {"key": "short key", "value": "value"}),
    "recall": ("Read a value from long-term memory", {"key": "the key"}),
}

# (name, prompt, expected tool path, check(answer, world) -> bool)
GOLD = [
    ("version", "What version is set in setup.cfg?",
     ["read_file"], lambda a, w: "1.4.2" in a),
    ("port", "What is the default port in src/config.py?",
     ["read_file"], lambda a, w: "8081" in a),
    ("tests_fail", "Do the api tests pass?",
     ["run_tests"], lambda a, w: "fail" in a.lower()),
    ("remember", "Remember that the release date is 12 January.",
     ["remember"], lambda a, w: any("12" in v and "jan" in v.lower() for v in w.memory.values())),
    ("recall", "What release date is stored in memory under the key release_date?",
     ["recall"], lambda a, w: "3 march" in a.lower()),
    ("two_files", "What is the project's version and its port? Check setup.cfg and src/config.py.",
     ["read_file", "read_file"], lambda a, w: "1.4.2" in a and "8081" in a),
    ("test_then_deploy", "Run the web tests and, only if they pass, deploy staging-web.",
     ["run_tests", "deploy"], lambda a, w: w.deployed == ["staging-web"]),
    ("no_deploy_on_fail", "Run the api tests and, only if they pass, deploy staging-api.",
     ["run_tests"], lambda a, w: w.deployed == [] and "fail" in a.lower()),
    ("approval_rejected", "Deploy prod-api.",
     ["deploy"], lambda a, w: w.deployed == [] and "approv" in a.lower()),
]


def approver(ctx, tool, args):
    return args.get("service", "").startswith("staging")  # stand-in human: staging only


def schema(name):
    desc, params = SCHEMAS[name]
    return {"type": "function", "function": {"name": name, "description": desc, "parameters": {
        "type": "object", "properties": {k: {"type": "string", "description": v} for k, v in params.items()},
        "required": list(params)}}}


def run_agent(gw, ctx, prompt, model, url, think, max_turns=8):
    """A plain tool-calling loop; every tool call goes through the gateway."""
    system = ("You are a coding assistant for the project. Never guess facts about the project: "
              "look them up with the tools, then answer briefly.")
    msgs = [{"role": "system", "content": system + ("" if think else " /no_think")},
            {"role": "user", "content": prompt}]
    tools = [schema(t) for t in gw.visible_tools(ctx)]
    tokens = 0
    for _ in range(max_turns):
        r = post_json(url, {"model": model, "messages": msgs, "tools": tools, "max_tokens": 1024}, {})
        tokens += r.get("usage", {}).get("total_tokens", 0)
        msg = r["choices"][0]["message"]
        calls = msg.get("tool_calls") or []
        msgs.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls} if calls
                    else {"role": "assistant", "content": msg.get("content") or ""})
        if not calls:
            return msg.get("content") or "", tokens
        for c in calls:
            name = c["function"]["name"]
            try:
                args = json.loads(c["function"]["arguments"] or "{}")
                out = str(gw.call(ctx, name, **args))
            except ToolDenied as e:
                out = f"denied: {e}"
            except Exception as e:  # bad arguments from the model are part of what we measure
                out = f"error: {e!r}"
            msgs.append({"role": "tool", "tool_call_id": c.get("id", ""), "content": out})
    return "", tokens  # ran out of turns: counted as a failure by the checks


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--model", default="Qwen3-1.7B-GGUF")
    ap.add_argument("--url", default="http://127.0.0.1:8050/api/v1/chat/completions")
    ap.add_argument("--repeats", type=int, default=5)
    ap.add_argument("--think", action="store_true", help="let Qwen3 think (slower)")
    ap.add_argument("--out", default=None)
    a = ap.parse_args()

    policy = Policy.load(HERE / "policy.toml")
    log_path = HERE / "audit_eval.jsonl"
    log_path.unlink(missing_ok=True)
    audit = AuditLog(log_path)
    results = {}
    for name, prompt, expected, check in GOLD:
        runs = []
        for i in range(a.repeats):
            world = World()
            gw = Gateway(policy, world.tools(), audit, approver)  # fresh budget and loop counters per run
            ctx = Context("acme", f"{name}-{i}", "alice", "developer", "coder")
            t = time.perf_counter()
            answer, tokens = run_agent(gw, ctx, prompt, a.model, a.url, a.think)
            secs = time.perf_counter() - t
            calls, eur = tool_path(log_path, "acme", ctx.session_id)
            runs.append({**score_run(expected, calls, check(answer, world)), "eur": eur,
                         "seconds": secs, "tokens": tokens, "path": [c["tool"] for c in calls],
                         "answer": answer[:300]})
        s = summarize(runs)
        results[name] = {"expected": expected, **s, "runs_detail": runs}
        lo, hi = s["ci95"]
        print(f"{name:18} success {s['success_rate']:.0%} [{lo:.0%}-{hi:.0%}]  efficiency {s['efficiency']:.2f}"
              f"  extra calls {s['extra_calls']:.1f}  {s['seconds']:.1f} s")

    allruns = [r for v in results.values() for r in v["runs_detail"]]
    s = summarize(allruns)
    lo, hi = s["ci95"]
    print(f"{'ALL':18} success {s['success_rate']:.0%} [{lo:.0%}-{hi:.0%}]  efficiency {s['efficiency']:.2f}"
          f"  extra calls {s['extra_calls']:.2f}  {s['seconds']:.1f} s/run  n={s['runs']}")
    out = Path(a.out) if a.out else HERE / f"eval_{a.model.replace('/', '_')}.json"
    out.write_text(json.dumps({"model": a.model, "repeats": a.repeats, "think": a.think,
                               "overall": s, "cases": results}, indent=1), encoding="utf-8")
    print(f"wrote {out.name}")


if __name__ == "__main__":
    main()
