"""Smoke tests for the CLI surface (subcommands + exit codes)."""

import io
import unittest
from contextlib import redirect_stdout

from lsr.cli import main


def run(*argv):
    buf = io.StringIO()
    with redirect_stdout(buf):
        code = main(list(argv))
    return code, buf.getvalue()


class CliTests(unittest.TestCase):
    def test_topologies_lists_all_scenarios(self):
        code, out = run("topologies")
        self.assertEqual(code, 0)
        for name in ("cross", "diamond", "line", "ring"):
            self.assertIn(name, out)

    def test_replay_reports_convergence(self):
        code, out = run("replay", "--scenario", "diamond", "--design", "sync")
        self.assertEqual(code, 0)
        self.assertIn("recovery converged cleanly: True", out)

    def test_search_finds_a_loop(self):
        code, out = run("search", "--scenario", "diamond", "--kind", "loop")
        self.assertEqual(code, 0)
        self.assertIn("loop at local update", out)

    def test_search_reports_absence(self):
        code, out = run("search", "--scenario", "diamond", "--kind", "stale-summary")
        self.assertEqual(code, 0)
        self.assertIn("no such sequence found", out)

    def test_guard_shows_version_guard_effect(self):
        code, out = run("guard", "--scenario", "cross", "--link", "x1", "r1")
        self.assertEqual(code, 0)
        self.assertIn("version guard", out)

    def test_minimal_renders_each_kind(self):
        code, out = run("minimal", "--scenario", "diamond")
        self.assertEqual(code, 0)
        for kind in ("lost", "loop", "half-link", "stale-summary"):
            self.assertIn(kind, out)

    def test_report_checks_pass(self):
        code, out = run("report")
        self.assertEqual(code, 0)
        self.assertNotIn("[FAIL]", out)
        self.assertIn("[ok] summaries only while physically reachable", out)


if __name__ == "__main__":
    unittest.main()
