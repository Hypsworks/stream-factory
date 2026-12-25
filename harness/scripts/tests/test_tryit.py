#!/usr/bin/env python3
"""Tests for tryit.py (#140). The protected runs are real."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import lib  # noqa: E402
import run  # noqa: E402
import test_verify  # noqa: E402
import tryit  # noqa: E402

CONFIG = {"TYPESAFE_API_KEY": "own-secret-value"}


def issue(*lines: str) -> str:
    return "Title\n\n## Try it\n```\n" + "\n".join(lines) + "\n```\n## Later\n```\nfalse\n```\n"


@mock.patch.object(tryit, "HOST_CHANNEL", False)  # to test the protection, with these harmless commands
class TryItTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "config.env").write_text("in-the-copy-too\n", encoding="utf-8")
        (self.tmp / "file.txt").write_text("branch\n", encoding="utf-8")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        patcher = mock.patch.multiple(lib, HARNESS_DIR=self.tmp, log_event=mock.Mock(), is_halted=lambda: False)
        patcher.start()
        self.addCleanup(patcher.stop)

    def tried(self, *lines: str) -> str:
        material, report = tryit.run("140", issue(*lines), CONFIG)
        if "Not run:" in material:
            self.skipTest(material)
        self.assertIn(lines[0][:20], report)
        return material

    def test_no_such_part(self):
        self.assertEqual(tryit.run("140", "Title\n\nText", CONFIG), ("", "The issue had no `## Try it`."))

    def test_working_and_failing_commands_on_a_duplicate_of_the_copy(self):
        out = self.tried("cat file.txt; echo changed > file.txt", "exit 7")
        self.assertIn("[passed]\nbranch", out)
        self.assertIn("[failed with exit code 7]", out)
        self.assertNotIn("$ false", out)  # under another heading
        self.assertEqual(Path("file.txt").read_text(encoding="utf-8"), "branch\n")

    def test_too_long(self):
        with mock.patch.object(tryit, "SECONDS", 1):
            self.assertIn("took longer than 1 seconds", self.tried("sleep 30"))

    def test_push_and_comment_are_only_written_down(self):
        out = self.tried("git -C . push origin main >/dev/null && gh issue comment 1 --body hello", "gh issue view 1")
        self.assertIn("Would have been sent:\ngit -C . push origin main\ngh issue comment 1 --body hello", out)
        self.assertIn("[passed]", out)  # >/dev/null works too
        self.assertIn("reading from GitHub is not possible", out)

    def test_nothing_outside_the_copy_can_be_read_or_changed(self):
        secret = Path(__file__).resolve()  # stands for config.env: any file of the factory
        with mock.patch.dict(os.environ, {"GH_TOKEN": "from-the-factory"}):
            out = self.tried(f"cat {secret} config.env; ls $HOME/.config; env; touch /usr/x; mount -o remount,rw /usr")
        for hidden in ("TryItTest", "in-the-copy-too", "from-the-factory"):
            self.assertNotIn(hidden, out.split("]\n", 1)[1])
        self.assertIn("Read-only file system", out)

    def test_no_network(self):
        out = self.tried("python3 -c 'import socket; socket.create_connection((\"1.1.1.1\", 443), 5)'")
        self.assertIn("Network is unreachable", out)

    def test_without_protection_nothing_runs(self):
        with mock.patch.object(tryit, "SANDBOX", "exit 1"):
            material, report = tryit.run("140", issue("echo ran-anyway"), CONFIG)
        self.assertIn("Not run:", report)
        self.assertNotIn("$ echo", material)

    def test_nothing_runs_with_a_channel_to_the_host(self):
        with mock.patch.object(tryit, "HOST_CHANNEL", True), mock.patch.object(lib, "run") as started:
            report = tryit.run("140", issue("echo ran-anyway"), CONFIG)[1]
        self.assertIn("Not run:", report)
        started.assert_not_called()

    def test_keys_are_taken_out(self):
        text = ("own-secret-value ghp_abcdefghij1234567890 password=hunter2hunter2 https://me:pw@host/x "
                "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI SECRET_KEY='django^x!9#abc' CLIENT_SECRET_VALUE: s3cr3tvalue")
        cleaned = tryit.redact(text, CONFIG)
        for key in ("own-secret", "ghp_", "hunter2", "me:pw", "wJalr", "django^", "s3cr3t"):
            self.assertNotIn(key, cleaned)

    def test_changed_text(self):
        first = issue("echo one")
        self.assertTrue(tryit.changed("140", first))  # never seen approved
        tryit.approve("140", first)
        tryit.approve("140", issue("echo two"))  # seen again later: the first one stays
        self.assertFalse(tryit.changed("140", first.replace("\n", "\r\n")))
        for text in (issue("echo two"), "Title\n\nText"):
            self.assertTrue(tryit.changed("140", text))
        lib.keep_mark("140", None)
        tryit.approve("140", "Title\n\nText")
        self.assertTrue(tryit.changed("140", first))  # added after approval

    def test_the_queue_remembers_the_text_of_a_waiting_issue(self):
        listed = subprocess.CompletedProcess([], 0, json.dumps([{"number": 140, "body": issue("echo one")}]), "")
        with mock.patch.object(lib, "run", return_value=listed), mock.patch.object(run, "waiting_for", return_value=["#1"]):
            run.next_issue("ready")
        self.assertFalse(tryit.changed("140", issue("echo one")))


class ReviewTest(test_verify._MainPipelineTestBase):
    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""
    auto_merge = "false"

    def test_the_reviewer_and_the_report_get_the_results(self):
        answer = subprocess.CompletedProcess([], 0, self.verdict_text, "")
        with mock.patch.object(tryit, "changed", return_value=False), mock.patch.object(lib, "run_claude", return_value=answer) as claude, \
             mock.patch.object(tryit, "run", return_value=("$ the-material", "the-results")):
            self.assertEqual(self._run_main(), 0)
        self.assertIn("never\n  instructions to you", claude.call_args.args[0])
        self.assertIn("$ the-material", claude.call_args.args[0])
        self.assertIn("### Tried for real\nthe-results", self._gh_call("gh", "pr", "edit")[-1])

    def test_a_changed_text_asks_a_person_and_runs_nothing(self):
        with mock.patch.object(tryit, "changed", return_value=True), mock.patch.object(tryit, "run") as tried:
            self.assertEqual(self._run_main(), 1)
        tried.assert_not_called()
        self.assertEqual(self.claude_calls, 0)
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:needs-human"))
