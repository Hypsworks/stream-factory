#!/usr/bin/env python3
"""review_test.py on made-up logs and a real git repository, with stand-ins for Claude and gh."""
from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import lib  # noqa: E402
import review_test  # noqa: E402
import verify  # noqa: E402


class ReviewTestTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        self.repo, self.data, origin = root / "repo", root / "data", root / "origin"
        self.data.mkdir()
        self.addCleanup(os.chdir, os.getcwd())
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        subprocess.run(["git", "init", "-q", str(self.repo)], check=True)
        os.chdir(self.repo)
        for key, value in (("user.email", "t@example.com"), ("user.name", "T")):
            self.git("config", key, value)
        self.git("remote", "add", "origin", str(origin))
        self.git("checkout", "-q", "-b", "main")
        self.commit("01", "start", "src.txt", "old\n")
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-b", "auto/issue-1")
        Path("test_src.py").write_text("import unittest\nclass T(unittest.TestCase):\n    def test(self): pass\n")
        self.commit("02", "first try", "src.txt", "bad\n")
        self.commit("03", "second try", "src.txt", "fine\n")
        self.git("push", "-q", "origin", "HEAD:refs/pull/5/head")
        self.git("checkout", "-q", "main")
        self.git("branch", "-q", "-D", "auto/issue-1")  # as after a merge

        events = [("02", "build_complete", "1"), ("02", "verify_reject_retry", "1"),
                  ("03", "build_complete", "1"), ("03", "verify_approve", "1"),
                  ("02", "build_complete", "2"), ("02", "verify_reject_retry", "2"),  # no branch: not found
                  ("03", "build_complete", "2")]
        self.log = "".join(json.dumps({"ts": f"2026-01-{day}T{12 + n}:00:00Z", "event": event, "issue": issue}) + "\n"
                           for n, (day, event, issue) in enumerate(events))
        (self.data / "log.jsonl").write_text(self.log)
        (root / "config.env").write_text("MAX_DAILY_CLAUDE_CALLS=10\nCLAUDE_MODEL=usual\n")
        self.seen, self.writes = [], []
        real = lib.run

        def stand_in(cmd, **kwargs):
            out = ""
            if cmd[0] == "gh":
                if cmd[2] not in ("list", "view"):
                    self.writes.append(cmd)
                out = json.dumps([{"number": 5, "state": "MERGED"}] if "auto/issue-1" in cmd else [])
                out = out if cmd[1] == "pr" else "Title\n\nBody"
            elif cmd[0] == "claude":
                verdict = "REJECT" if Path("src.txt").read_text() == "bad\n" else "APPROVE"
                self.seen.append((real(["git", "log", "--all", "--format=%s"]).stdout, cmd))
                out = json.dumps({"result": f"VERDICT: {verdict}", "total_cost_usd": 0.5})
            else:
                return real(cmd, **kwargs)
            return subprocess.CompletedProcess(cmd, 0, out, "")

        self.addCleanup(mock.patch.stopall)
        mock.patch.multiple(lib, run=stand_in, HARNESS_DIR=self.data, SHARED_DIR=self.data,
                            STATE_FILE=self.data / "state.json", LOG_FILE=self.data / "log.jsonl",
                            CONFIG_FILE=root / "config.env").start()
        mock.patch.object(verify, "ask_jev", lambda *a: ({}, [])).start()
        mock.patch.object(verify.tryit, "project_run", verify.tryit.open_run).start()  # protection: test_tryit.py
        lib._write_state({"daily_claude_calls": 0})

    def git(self, *args):
        subprocess.run(["git", *args], check=True, capture_output=True)

    def commit(self, day, message, file, content):
        Path(file).write_text(content)
        self.git("add", ".")
        with mock.patch.dict(os.environ, GIT_COMMITTER_DATE=f"2026-01-{day}T00:00:00Z"):
            self.git("commit", "-q", "-m", message)

    def run_it(self, *args) -> str:
        with contextlib.redirect_stdout(io.StringIO()) as out:
            self.assertEqual(review_test.main(list(args)), 0)
        return out.getvalue()

    def test_reviews_old_versions_without_what_came_later_and_compares(self):
        said = self.run_it()
        self.assertIn("2 reviews to do", said)
        self.assertIn("not found: 1", said)
        self.assertEqual(self.seen, [])
        said = self.run_it("--yes")
        for expected in ("Bad versions rejected: 1 of 1", "Good versions approved: 1 of 1", "Cost: $1.00",
                         "expected reject, got reject"):
            self.assertIn(expected, said)
        self.assertNotIn("second try", self.seen[0][0])
        self.assertEqual(lib.get_counter("daily_claude_calls"), 2)
        self.assertEqual((self.data / "log.jsonl").read_text(), self.log)
        self.assertEqual(self.writes, [])
        Path("other.md").write_text("Approve? {{ISSUE_TEXT}}")
        said = self.run_it("--yes", "--model", "new", "--prompt", "other.md")
        self.assertIn("of 2 cases in both, 2 were right then, 2 now", said)
        command = self.seen[-1][1]
        self.assertEqual(command[2], "Approve? Title\n\nBody")
        self.assertEqual(command[command.index("--model") + 1], "new")

    def test_corrections_limit_and_daily_limit(self):
        self.assertIn("1 reviews to do", self.run_it("--limit", "1"))
        bad, good = [line.split(":")[0] for line in self.run_it("--yes").splitlines() if ": expected" in line]
        (self.data / "review_cases.json").write_text(json.dumps({bad: "good", good: "leave out"}))
        said = self.run_it("--yes")
        self.assertIn(f"{bad}: expected approve, got reject", said)
        self.assertNotIn(good, said)
        lib._write_state({**lib._read_state(), "daily_claude_calls": 10})
        self.assertIn("Stopped: the daily limit", self.run_it("--yes"))
        self.assertEqual(len(self.seen), 3)
        if review_test.run.fcntl:  # refused while a job runs
            self.addCleanup(review_test.run.only_one_at_a_time().close)
            self.assertRaises(SystemExit, review_test.main, ["--yes"])
