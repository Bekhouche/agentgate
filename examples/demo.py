"""Walk through every guardrail with fake tools (nothing touches the real system).

Run:  python examples/demo.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from agentgate import AuditLog, Context, Gateway, Policy, ToolDenied, verify  # noqa: E402
from agentgate.router import Router, models_from_policy  # noqa: E402

HERE = Path(__file__).parent
MEMORY = {}  # (tenant, key) -> value: the tool scopes by ctx.tenant_id, the model never picks the tenant


def read_file(ctx, path):
    return f"<contents of {path}>"


def run_tests(ctx, target):
    return f"tests passed for {target}"


def deploy(ctx, service):
    return f"{service} deployed"


def remember(ctx, key, value):
    MEMORY[(ctx.tenant_id, key)] = value
    return "stored"


def recall(ctx, key):
    return MEMORY.get((ctx.tenant_id, key), "<nothing>")


def approver(ctx, tool, args):
    """Stand-in for a human: approves deploys to staging only."""
    ok = args.get("service", "").startswith("staging")
    print(f"    [human] {ctx.user_id} asked to {tool} {args} -> {'approved' if ok else 'rejected'}")
    return ok


def attempt(gw, ctx, tool, **args):
    try:
        print(f"  OK      {tool}{args}: {gw.call(ctx, tool, **args)}")
    except ToolDenied as e:
        print(f"  DENIED  {tool}{args}: {e}")


def main():
    log_path = HERE / "audit.jsonl"
    log_path.unlink(missing_ok=True)
    policy = Policy.load(HERE / "policy.toml")
    gw = Gateway(policy,
                 {f.__name__: f for f in (read_file, run_tests, deploy, remember, recall)},
                 AuditLog(log_path), approver)

    dev = Context("acme", "s1", "alice", "developer", "coder")
    viewer = Context("acme", "s2", "bob", "viewer", "coder")
    other = Context("globex", "s3", "carol", "developer", "coder")
    bot = Context("acme", "s4", "alice", "developer", "support_bot")

    print("1. Role and agent permissions (effective right = agent allowlist AND user role)")
    attempt(gw, dev, "read_file", path="src/app.py")
    attempt(gw, viewer, "run_tests", target="app")      # viewer role cannot run tests
    attempt(gw, bot, "read_file", path="src/app.py")    # support_bot agent never may

    print("2. Human in the loop for risky actions")
    attempt(gw, dev, "deploy", service="staging-api")
    attempt(gw, dev, "deploy", service="prod-api")

    print("3. Tenant isolation: the tool scopes memory by the authenticated tenant")
    attempt(gw, dev, "remember", key="db_password_hint", value="acme-secret")
    attempt(gw, other, "recall", key="db_password_hint")  # globex sees nothing of acme

    print("4. Loop guard: an agent repeating the same call is stopped")
    for _ in range(4):
        attempt(gw, dev, "run_tests", target="app")

    print("5. Cost control: tenant budget")
    gw.charge(other, 0.40, "LLM tokens")
    attempt(gw, other, "run_tests", target="web")
    attempt(gw, other, "run_tests", target="api")         # 0.40 + 0.50 + 0.50 > 1.00
    print(f"  globex remaining: {gw.remaining('globex'):.2f} EUR")

    print("6. LLM routing: data sensitivity, then capability, then budget, then cheapest")
    router = Router(models_from_policy(policy), gw)
    for prompt, label, tier in [("Summarise this public README", "public", 1),
                                ("Review this internal design doc", "internal", 3),
                                ("Fix this config: password = hunter2hunter2", "public", 2),
                                ("Draft the confidential acquisition plan", "confidential", 3)]:
        try:
            m, why = router.choose(dev, prompt, label, min_tier=tier)
            print(f"  {label:12} tier {tier} -> {m.name} ({'local' if m.local else 'cloud'}, data level {why['level']})")
        except ToolDenied as e:
            print(f"  {label:12} tier {tier} -> REFUSED: {str(e)[:70]}...")

    print("7. Audit: every decision logged, hash-chained")
    ok, n, bad = verify(log_path)
    print(f"  verify: ok={ok}, records={n}")
    lines = log_path.read_text(encoding="utf-8").splitlines()
    rec = json.loads(lines[2])
    rec["user"] = "mallory"  # someone rewrites who made the call
    lines[2] = json.dumps(rec)
    tampered = HERE / "audit_tampered.jsonl"
    tampered.write_text("\n".join(lines) + "\n", encoding="utf-8")
    ok, n, bad = verify(tampered)
    print(f"  after editing the user on line 3: ok={ok}, first bad line={bad}")
    tampered.unlink()


if __name__ == "__main__":
    main()
