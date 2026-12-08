import tempfile
import threading
import unittest
from pathlib import Path

from agentgate import AuditLog, Context, Gateway, Policy, ToolDenied, verify

POLICY = Policy(
    roles={"dev": {"read": "allow", "test": "allow", "deploy": "approve"},
           "viewer": {"read": "allow"}},
    agents={"coder": ["read", "test", "deploy"], "bot": ["read"]},
    tool_cost={"test": 1.0, "deploy": 1.0},
    budgets={"t1": 3.0},
    max_steps=10, max_repeats=2,
)
TOOLS = {"read": lambda ctx, path: f"{ctx.tenant_id}:{path}",
         "test": lambda ctx, n: "ok",
         "deploy": lambda ctx, svc: "deployed"}
DEV = Context("t1", "s1", "u1", "dev", "coder")


class GatewayTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.log = Path(self.dir.name) / "audit.jsonl"

    def tearDown(self):
        self.dir.cleanup()

    def gw(self, approver=None, policy=POLICY):
        return Gateway(policy, TOOLS, AuditLog(self.log), approver)

    def test_allowed_call_runs_and_is_audited(self):
        self.assertEqual(self.gw().call(DEV, "read", path="a"), "t1:a")
        self.assertTrue(verify(self.log)[0])

    def test_default_deny(self):
        gw = self.gw()
        with self.assertRaises(ToolDenied):  # role lacks the tool
            gw.call(Context("t1", "s", "u", "viewer", "coder"), "test", n=1)
        with self.assertRaises(ToolDenied):  # agent lacks the tool
            gw.call(Context("t1", "s", "u", "dev", "bot"), "test", n=1)
        with self.assertRaises(ToolDenied):  # unknown role
            gw.call(Context("t1", "s", "u", "admin", "coder"), "read", path="a")

    def test_missing_identity_denied(self):
        with self.assertRaises(ToolDenied):
            self.gw().call(Context("t1", "", "u1", "dev", "coder"), "read", path="a")

    def test_approval_required_and_refunded_when_rejected(self):
        with self.assertRaises(ToolDenied):  # no approver means no
            self.gw().call(DEV, "deploy", svc="x")
        gw = self.gw(approver=lambda ctx, tool, args: args["svc"] == "ok")
        with self.assertRaises(ToolDenied):
            gw.call(DEV, "deploy", svc="bad")
        self.assertEqual(gw.remaining("t1"), 3.0)
        self.assertEqual(gw.call(DEV, "deploy", svc="ok"), "deployed")
        self.assertEqual(gw.remaining("t1"), 2.0)

    def test_loop_guard_and_step_limit(self):
        gw = self.gw(policy=Policy(**{**POLICY.__dict__, "max_steps": 3}))
        gw.call(DEV, "read", path="a")
        gw.call(DEV, "read", path="a")
        with self.assertRaisesRegex(ToolDenied, "loop guard"):
            gw.call(DEV, "read", path="a")
        gw.call(DEV, "read", path="b")
        with self.assertRaisesRegex(ToolDenied, "step limit"):
            gw.call(DEV, "read", path="c")

    def test_budget_includes_model_charges(self):
        gw = self.gw()
        gw.charge(DEV, 1.5, "tokens")
        gw.call(DEV, "test", n=1)
        with self.assertRaisesRegex(ToolDenied, "budget"):
            gw.call(DEV, "test", n=2)

    def test_parallel_calls_cannot_overspend(self):
        gw = self.gw(policy=Policy(**{**POLICY.__dict__, "max_steps": 100, "max_repeats": 100}))
        results = []

        def worker(i):
            try:
                gw.call(Context("t1", f"s{i}", "u", "dev", "coder"), "test", n=i)
                results.append(1)
            except ToolDenied:
                pass

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(results), 3)  # budget 3.0, cost 1.0 each

    def test_tool_error_is_audited_and_raised(self):
        gw = Gateway(POLICY, {**TOOLS, "read": lambda ctx, path: 1 / 0}, AuditLog(self.log))
        with self.assertRaises(ZeroDivisionError):
            gw.call(DEV, "read", path="a")
        self.assertIn('"event": "error"', self.log.read_text())

    def test_audit_tamper_detected(self):
        gw = self.gw()
        for p in "abc":
            gw.call(DEV, "read", path=p)
        lines = self.log.read_text().splitlines()
        lines[1] = lines[1].replace('"u1"', '"intruder"')
        self.log.write_text("\n".join(lines) + "\n")
        self.assertEqual(verify(self.log), (False, 3, 2))

    def test_audit_chain_continues_after_restart(self):
        self.gw().call(DEV, "read", path="a")
        self.gw().call(DEV, "read", path="b")  # new AuditLog on the same file
        self.assertEqual(verify(self.log), (True, 2, None))


if __name__ == "__main__":
    unittest.main()
