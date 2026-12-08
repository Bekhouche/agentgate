import json
import os
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from agentgate import AuditLog, Context, Gateway, Policy, ToolDenied, verify
from agentgate.router import Model, Router, classify

LOCAL_S = Model("small", "http://local", local=True, clearance="confidential", tier=1)
LOCAL_L = Model("large", "http://local", local=True, clearance="confidential", tier=2)
CLOUD = Model("cloud", "http://cloud", clearance="internal", tier=3,
              price_in=3.0, price_out=15.0, api_key_env="TEST_CLOUD_KEY")
CTX = Context("t1", "s1", "u1", "dev", "coder")


class FakeOpenAI(BaseHTTPRequestHandler):
    """Answers /chat/completions like an OpenAI-compatible server and records the request."""
    seen = []

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeOpenAI.seen.append((self.path, self.headers.get("Authorization"), body))
        out = json.dumps({"choices": [{"message": {"content": f"hi from {body['model']}"}}],
                          "usage": {"prompt_tokens": 1000, "completion_tokens": 2000}}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)

    def log_message(self, *a):
        pass


class RouterTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeOpenAI)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.url = f"http://127.0.0.1:{cls.server.server_port}/v1"

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.log = Path(self.dir.name) / "audit.jsonl"
        self.gw = Gateway(Policy(budgets={"t1": 1.0}), {}, AuditLog(self.log))
        self.router = Router([LOCAL_S, LOCAL_L, CLOUD], self.gw)
        FakeOpenAI.seen.clear()

    def tearDown(self):
        self.dir.cleanup()

    def test_cheapest_capable_model_local_first(self):
        self.assertEqual(self.router.choose(CTX, "hello")[0].name, "small")
        self.assertEqual(self.router.choose(CTX, "hello", min_tier=2)[0].name, "large")
        self.assertEqual(self.router.choose(CTX, "hello", "internal", min_tier=3)[0].name, "cloud")

    def test_confidential_never_goes_to_cloud(self):
        with self.assertRaisesRegex(ToolDenied, "clearance internal < confidential"):
            self.router.choose(CTX, "plan the merger", "confidential", min_tier=3)
        self.assertIn('"event": "route_denied"', self.log.read_text())

    def test_secret_in_text_overrides_label(self):
        prompt = "debug this: password = hunter2hunter2"
        self.assertEqual(classify(prompt, "public"), "confidential")
        self.assertEqual(self.router.choose(CTX, prompt, "public", min_tier=2)[0].name, "large")
        with self.assertRaises(ToolDenied):
            self.router.choose(CTX, prompt, "public", min_tier=3)

    def test_unknown_label_is_treated_as_confidential(self):
        self.assertEqual(classify("hi", "secret-ish"), "confidential")

    def test_budget_blocks_expensive_model(self):
        self.gw.charge(CTX, 0.995, "earlier calls")
        with self.assertRaisesRegex(ToolDenied, "budget left"):
            self.router.choose(CTX, "hello", "internal", min_tier=3)
        self.assertEqual(self.router.choose(CTX, "hello")[0].name, "small")  # local still free

    def test_complete_over_http_charges_real_usage_and_audits(self):
        cloud = Model("cloud", self.url, clearance="internal", tier=3,
                      price_in=3.0, price_out=15.0, api_key_env="TEST_CLOUD_KEY")
        router = Router([Model("small", self.url, local=True, clearance="confidential"), cloud], self.gw)
        os.environ["TEST_CLOUD_KEY"] = "test-key"
        try:
            text, used = router.complete(CTX, "hard question", "internal", min_tier=3)
        finally:
            del os.environ["TEST_CLOUD_KEY"]
        self.assertEqual((text, used), ("hi from cloud", "cloud"))
        path, auth, body = FakeOpenAI.seen[0]
        self.assertEqual((path, auth, body["model"]), ("/v1/chat/completions", "Bearer test-key", "cloud"))
        # 1000 in * 3 + 2000 out * 15, per million tokens = 0.033 EUR
        self.assertAlmostEqual(self.gw.remaining("t1"), 1.0 - 0.033)
        log = self.log.read_text()
        self.assertIn('"event": "route"', log)
        self.assertIn('"event": "charge"', log)
        self.assertNotIn("test-key", log)  # keys never reach the audit log
        self.assertTrue(verify(self.log)[0])


if __name__ == "__main__":
    unittest.main()
