#!/usr/bin/env python3
"""Smoke test for triage.py's claude-CLI invocation (issue #40).

Same rationale as test_scan.py: triage.py is a thin claude-CLI wrapper, so
the one thing worth pinning down is that it hands the Triager prompt and
the expected --allowedTools argv to lib.run.
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import lib  # noqa: E402
import triage  # noqa: E402


def issue(number, *labels):
    return {"number": number, "title": "Bug", "body": "It breaks.", "labels": [{"name": n} for n in labels]}


def gh_reply(cmd, issues=(issue(1, "state:triage"),)):
    return SimpleNamespace(returncode=0, stdout=json.dumps(list(issues)) if cmd[2] == "list" else "risk:low\n", stderr="")


class TriageClaudeInvocationTest(unittest.TestCase):
    def test_passes_triager_prompt_and_allowed_tools(self):
        calls = []

        def fake_run(cmd, **kwargs):
            if cmd[0] == "gh":
                return gh_reply(cmd)
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(lib, "run", side_effect=fake_run), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(lib, "is_halted", return_value=False):
            rc = triage.main()

        self.assertEqual(rc, 0)
        self.assertEqual(len(calls), 1)
        claude_cmd = calls[0]
        self.assertEqual(claude_cmd[0], "claude")
        self.assertEqual(claude_cmd[1], "-p")
        expected_prompt = triage.PROMPTS_DIR.joinpath("triager.md").read_text(encoding="utf-8")
        self.assertEqual(claude_cmd[2], expected_prompt)
        self.assertEqual(claude_cmd[3:], ["--allowedTools", "Bash(gh:*),Read,Grep,Glob", "--output-format", "json", *lib.ISOLATION_FLAGS])

    def test_halted_skips_claude_call(self):
        fake_halt_file = mock.Mock()
        fake_halt_file.read_text.return_value = "halted for testing"

        with mock.patch.object(lib, "run") as mock_run, \
             mock.patch.object(lib, "is_halted", return_value=True), \
             mock.patch.object(lib, "HALT_FILE", fake_halt_file):
            rc = triage.main()

        self.assertEqual(rc, 0)
        mock_run.assert_not_called()


class TriageInfraFailureTest(unittest.TestCase):
    """Tests for issue #51: triage.py used to log triage_complete
    unconditionally, even when the claude CLI crashed or hit an
    auth/rate-limit error. That left no signal in .harness/log.jsonl that
    the Triager stage silently failed."""

    def _fake_run(self, claude_returncode):
        def _run(cmd, **kwargs):
            if cmd[0] == "gh":
                return gh_reply(cmd)
            return SimpleNamespace(returncode=claude_returncode, stdout="", stderr="rate limited")
        return _run

    def test_nonzero_exit_logs_infra_failure_not_complete(self):
        with mock.patch.object(lib, "run", side_effect=self._fake_run(1)), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "log_event") as mock_log, \
             mock.patch.object(lib, "is_halted", return_value=False):
            rc = triage.main()

        self.assertEqual(rc, 1)
        logged_events = [c.args[0] for c in mock_log.call_args_list]
        self.assertIn("triage_infra_failure", logged_events)
        self.assertNotIn("triage_complete", logged_events)

    def test_zero_exit_still_logs_complete(self):
        with mock.patch.object(lib, "run", side_effect=self._fake_run(0)), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "log_event") as mock_log, \
             mock.patch.object(lib, "is_halted", return_value=False):
            rc = triage.main()

        self.assertEqual(rc, 0)
        logged_events = [c.args[0] for c in mock_log.call_args_list]
        self.assertIn("triage_complete", logged_events)
        self.assertNotIn("triage_infra_failure", logged_events)


class SkipTest(unittest.TestCase):
    def triage(self, issues, gh_code=0):
        """Returns (exit code, number of Claude calls, logged events)."""
        def fake_run(cmd, **kwargs):
            result = gh_reply(cmd, issues)
            result.returncode = gh_code
            return result

        done = SimpleNamespace(returncode=0, stdout="", stderr="")
        with mock.patch.object(lib, "run", side_effect=fake_run), \
             mock.patch.object(lib, "run_claude", return_value=done) as claude, \
             mock.patch.object(lib, "log_event") as log, \
             mock.patch.object(lib, "is_halted", return_value=False):
            code = triage.main()
        return code, claude.call_count, [c.args for c in log.call_args_list]

    def test_no_claude_call_when_nothing_is_waiting(self):
        for issues in ([], [issue(1, "state:triage", "risk:high")]):
            self.assertEqual(self.triage(issues), (0, 0, []))

    def test_failed_issue_list_is_reported(self):
        code, claude_calls, events = self.triage([], gh_code=1)
        self.assertEqual((code, claude_calls, events[0][0]), (1, 0, "triage_infra_failure"))


if __name__ == "__main__":
    unittest.main()
