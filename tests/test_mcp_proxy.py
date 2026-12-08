"""End to end: a real MCP client talks to the proxy, which talks to a real MCP tool server."""
import asyncio
import sys
import tempfile
import unittest
from pathlib import Path

try:
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
except ImportError:  # the core library needs no MCP; skip these tests without it
    ClientSession = None

from agentgate import verify

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(ClientSession is None, "MCP SDK not installed")
class McpProxyTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.audit = Path(self.dir.name) / "audit.jsonl"
        self.store = Path(self.dir.name) / "store.json"

    def tearDown(self):
        self.dir.cleanup()

    def run_session(self, tenant, role, steps):
        """Start a proxy for one identity and run `steps(session)` against it."""
        args = ["-m", "agentgate.mcp_proxy", "--policy", str(ROOT / "examples" / "policy.toml"),
                "--audit", str(self.audit), "--tenant", tenant, "--session", f"{tenant}-s",
                "--user", "u", "--role", role, "--agent", "coder",
                "--", sys.executable, str(ROOT / "examples" / "tools_server.py"), str(self.store)]

        async def go():
            params = StdioServerParameters(command=sys.executable, args=args, cwd=str(ROOT))
            async with stdio_client(params) as (r, w), ClientSession(r, w) as s:
                await s.initialize()
                return await steps(s)
        return asyncio.run(go())

    def test_agent_sees_only_allowed_tools(self):
        async def steps(s):
            return sorted(t.name for t in (await s.list_tools()).tools)
        self.assertEqual(self.run_session("acme", "viewer", steps), ["read_file", "recall"])
        self.assertEqual(self.run_session("acme", "developer", steps),
                         ["deploy", "read_file", "recall", "remember", "run_tests"])

    def test_denied_call_returns_reason_and_is_audited(self):
        async def steps(s):
            ok = await s.call_tool("read_file", {"path": "a.py"})
            denied = await s.call_tool("run_tests", {"target": "app"})
            approval = await s.call_tool("deploy", {"service": "prod"})
            return ok, denied, approval
        ok, denied, approval = self.run_session("acme", "viewer", steps)
        self.assertFalse(ok.isError)
        self.assertIn("<contents of a.py>", ok.content[0].text)
        self.assertTrue(denied.isError)
        self.assertIn("not allowed for role 'viewer'", denied.content[0].text)
        self.assertTrue(approval.isError)
        log = self.audit.read_text()
        self.assertIn('"event": "ok"', log)
        self.assertIn('"event": "denied"', log)
        self.assertTrue(verify(self.audit)[0])

    def test_tenant_isolation_through_upstream(self):
        async def write(s):
            return await s.call_tool("remember", {"key": "k", "value": "acme-secret"})

        async def read(s):
            return (await s.call_tool("recall", {"key": "k"})).content[0].text
        self.run_session("acme", "developer", write)
        self.assertEqual(self.run_session("acme", "developer", read), "acme-secret")
        self.assertEqual(self.run_session("globex", "developer", read), "<nothing>")

    def test_loop_guard_over_mcp(self):
        async def steps(s):
            return [(await s.call_tool("read_file", {"path": "x"})).isError for _ in range(4)]
        self.assertEqual(self.run_session("acme", "developer", steps), [False, False, False, True])


if __name__ == "__main__":
    unittest.main()
