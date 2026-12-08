import tempfile
import unittest
from pathlib import Path

try:
    from opentelemetry import trace
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor
    from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
    from opentelemetry.trace import StatusCode
except ImportError:
    trace = None

from agentgate import AuditLog, Context, Gateway, Policy, ToolDenied
from agentgate.router import Model, Router

CTX = Context("t1", "s1", "u1", "dev", "coder")
POLICY = Policy(roles={"dev": {"read": "allow"}}, agents={"coder": ["read", "write"]},
                budgets={"t1": 1.0})


@unittest.skipIf(trace is None, "OpenTelemetry SDK not installed")
class TracingTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.exporter = InMemorySpanExporter()
        provider = TracerProvider()
        provider.add_span_processor(SimpleSpanProcessor(cls.exporter))
        trace.set_tracer_provider(provider)

    def setUp(self):
        self.exporter.clear()
        self.dir = tempfile.TemporaryDirectory()
        tools = {"read": lambda ctx, path: "ok", "write": lambda ctx, path, text: "ok"}
        self.gw = Gateway(POLICY, tools, AuditLog(Path(self.dir.name) / "a.jsonl"))

    def tearDown(self):
        self.dir.cleanup()

    def spans(self):
        return self.exporter.get_finished_spans()

    def test_allowed_tool_call_span(self):
        self.gw.call(CTX, "read", path="secret/plan.txt")
        (s,) = self.spans()
        a = s.attributes
        self.assertEqual(s.name, "execute_tool read")
        self.assertEqual((a["gen_ai.tool.name"], a["gen_ai.agent.id"], a["gen_ai.conversation.id"]),
                         ("read", "coder", "s1"))
        self.assertEqual((a["agentgate.tenant"], a["agentgate.decision"]), ("t1", "allowed"))
        self.assertEqual(a["agentgate.arg_names"], "path")
        self.assertNotIn("secret/plan.txt", str(dict(a)))  # argument values never on spans

    def test_denied_call_is_an_error_span_with_reason(self):
        with self.assertRaises(ToolDenied):
            self.gw.call(CTX, "write", path="x", text="y")
        (s,) = self.spans()
        self.assertEqual(s.status.status_code, StatusCode.ERROR)
        self.assertEqual(s.attributes["agentgate.decision"], "denied")
        self.assertIn("not allowed for role 'dev'", s.attributes["agentgate.reason"])

    def test_agent_step_groups_calls_in_one_trace(self):
        tracer = trace.get_tracer("test")
        with tracer.start_as_current_span("agent step") as parent:
            self.gw.call(CTX, "read", path="a")
            self.gw.call(CTX, "read", path="b")
        children = [s for s in self.spans() if s.name == "execute_tool read"]
        self.assertEqual(len(children), 2)
        for c in children:
            self.assertEqual(c.context.trace_id, parent.get_span_context().trace_id)
            self.assertEqual(c.parent.span_id, parent.get_span_context().span_id)

    def test_llm_call_span_has_model_usage_and_cost(self):
        reply = {"choices": [{"message": {"content": "hi"}}],
                 "usage": {"prompt_tokens": 100, "completion_tokens": 50}}
        cloud = Model("cloud", "http://x", clearance="internal", tier=3, price_in=3.0, price_out=15.0)
        router = Router([cloud], self.gw, transport=lambda url, payload, headers: reply)
        router.complete(CTX, "private prompt text", "internal", min_tier=3)
        (s,) = self.spans()
        a = s.attributes
        self.assertEqual(s.name, "chat cloud")
        self.assertEqual((a["gen_ai.request.model"], a["gen_ai.usage.input_tokens"],
                          a["gen_ai.usage.output_tokens"]), ("cloud", 100, 50))
        self.assertAlmostEqual(a["agentgate.cost_eur"], (100 * 3 + 50 * 15) / 1e6)
        self.assertFalse(a["agentgate.route.local"])
        self.assertNotIn("private prompt text", str(dict(a)))


if __name__ == "__main__":
    unittest.main()
