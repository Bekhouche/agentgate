import tempfile
import unittest
from pathlib import Path

from agentgate import AuditLog
from agentgate.evaluate import score_run, summarize, tool_path, wilson


def calls(*pairs):
    return [{"tool": t, "event": e} for t, e in pairs]


class TestEvaluate(unittest.TestCase):
    def test_wasteful_success_scores_lower(self):
        exact = score_run(["read_file", "run_tests", "deploy"],
                          calls(("read_file", "ok"), ("run_tests", "ok"), ("deploy", "ok")), True)
        waste = score_run(["read_file", "run_tests", "deploy"],
                          calls(*[("read_file", "ok")] * 4, ("run_tests", "ok"), ("run_tests", "ok"), ("deploy", "ok")), True)
        self.assertEqual(exact["efficiency"], 1.0)
        self.assertAlmostEqual(waste["efficiency"], 3 / 7)
        self.assertEqual(waste["extra_calls"], 4)
        self.assertTrue(waste["path_ok"])

    def test_failure_scores_zero_and_order_matters(self):
        r = score_run(["run_tests", "deploy"], calls(("deploy", "ok"), ("run_tests", "ok")), False)
        self.assertEqual(r["efficiency"], 0.0)
        self.assertFalse(r["path_ok"])

    def test_denied_calls_count_but_do_not_complete_the_path(self):
        r = score_run(["deploy"], calls(("deploy", "denied")), True)
        self.assertEqual(r["denied"], 1)
        self.assertFalse(r["path_ok"])

    def test_wilson(self):
        lo, hi = wilson(5, 5)
        self.assertEqual(hi, 1.0)
        self.assertAlmostEqual(lo, 0.566, places=3)  # 5 of 5 still allows a true rate near 57%
        self.assertEqual(wilson(0, 0), (0.0, 1.0))

    def test_tool_path_reads_one_session_from_the_audit_log(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "a.jsonl"
            self.assertEqual(tool_path(p, "acme", "s1"), ([], 0.0))
            log = AuditLog(p)
            ids = dict(tenant="acme", session="s1", user="u", role="developer", agent="coder")
            log.append(event="ok", **ids, tool="run_tests", eur=0.5)
            log.append(event="charge", **ids, what="tokens", eur=0.1)
            log.append(event="denied", **ids, tool="deploy", reason="x")
            log.append(event="ok", **{**ids, "session": "s2"}, tool="read_file", eur=0.0)
            path, eur = tool_path(p, "acme", "s1")
            self.assertEqual([c["tool"] for c in path], ["run_tests", "deploy"])
            self.assertAlmostEqual(eur, 0.6)

    def test_summarize(self):
        runs = [{**score_run(["a"], calls(("a", "ok")), ok), "eur": 0.0, "seconds": 1.0} for ok in (True, False)]
        s = summarize(runs)
        self.assertEqual(s["success_rate"], 0.5)
        self.assertEqual(s["efficiency"], 0.5)


if __name__ == "__main__":
    unittest.main()
