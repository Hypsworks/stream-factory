import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import lib  # noqa: E402
import run  # noqa: E402
import test_verify  # noqa: E402
import tryit  # noqa: E402

CONFIG = {"TYPESAFE_API_KEY": "own-secret-value"}


def issue(*lines: str) -> str:
    return "Title\n\n## Try it\n```\n" + "\n".join(lines) + "\n```\n## Later\n```\nfalse\n```\n"


class TryItTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "config.env").write_text("in-the-copy-too\n", encoding="utf-8")
        (self.tmp / "file.txt").write_text("branch\n", encoding="utf-8")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp)
        mock.patch.multiple(lib, HARNESS_DIR=self.tmp, log_event=mock.Mock(), is_halted=lambda: False).start()
        self.addCleanup(mock.patch.stopall)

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
        out = self.tried("git -C . push origin main >/dev/null && gh -R o/r issue comment 1 --body hello",
                         "gh api repos/o/r/comments -f body=hi && echo data | gh api -X PUT x --input -",
                         "gh issue view 1 || gh api repos/o/r/issues")
        self.assertIn("Would have been sent:\ngit -C . push origin main\ngh -R o/r issue comment 1 --body hello\n"
                      "gh api repos/o/r/comments -f body=hi\ngh api -X PUT x --input -\ndata", out)
        self.assertEqual(out.count("[passed]"), 2)  # >/dev/null works too
        self.assertEqual(out.count("reading from GitHub is not possible"), 2)
        self.assertIn("calls to Claude from inside this run are not built", out)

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

    def test_no_channel_to_the_host(self):
        Path("vsock.py").write_text(
            "import ctypes, socket\n"
            "for make in (socket.socket, socket.socketpair):\n"
            "    try:\n        make(40)\n        print('opened')\n"
            "    except PermissionError:\n        print('refused')\n"
            "libc = ctypes.CDLL(None, use_errno=True)\n"
            "print('io_uring', libc.syscall(425, 1, ctypes.create_string_buffer(120)), ctypes.get_errno())\n",
            encoding="utf-8")
        out = self.tried("python3 vsock.py", "sh -c 'sh -c \"python3 vsock.py\"'")
        self.assertEqual(out.count("[passed]\nrefused\nrefused\nio_uring -1 38"), 2)

    def test_ordinary_commands_still_work(self):
        Path("test_it.py").write_text("import socket, unittest\n\nclass T(unittest.TestCase):\n"
                                      "    def test(self):\n        for end in socket.socketpair():\n"
                                      "            end.close()\n        socket.socket().close()\n", encoding="utf-8")
        out = self.tried("python3 -m unittest test_it", "yes | head -n 1")
        self.assertIn("OK", out)
        self.assertIn("$ yes | head -n 1\n[passed]\ny\n", out + "\n")
        self.assertNotIn("Broken pipe", out)
        if shutil.which("node", path="/usr/local/bin:/usr/bin:/bin"):
            self.assertIn("[passed]\nfrom-node", self.tried(
                "node -e 'require(\"child_process\").execSync(\"echo from-node\", {stdio: \"inherit\"})'"))

    def test_without_every_protection_nothing_runs(self):
        for name, value in (("SANDBOX", "exit 1"), ("GUARD", "raise SystemExit('no seccomp here')")):
            with self.subTest(name), mock.patch.object(tryit, name, value):
                material, report = tryit.run("140", issue("echo ran-anyway"), CONFIG)
                self.assertIn("Not run:", report)
                self.assertNotIn("$ echo", material)

    def test_keys_are_taken_out(self):
        text = ("own-secret-value ghp_abcdefghij1234567890 password=hunter2hunter2 https://me:pw@host/x "
                "AWS_SECRET_ACCESS_KEY=wJalrXUtnFEMI SECRET_KEY='django^x!9#abc' CLIENT_SECRET_VALUE: s3cr3tvalue "
                "Authorization: token 0123456789abcdef \"Authorization\": \"Basic dXNlcjpwYXNz\"")
        cleaned = tryit.redact(text, CONFIG)
        for key in ("own-secret", "ghp_", "hunter2", "me:pw", "wJalr", "django^", "s3cr3t", "012345", "dXNlcj"):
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

    def test_every_ready_issue_is_recorded_before_one_is_chosen(self):
        both = [{"number": n, "body": issue(f"echo {n}")} for n in (140, 141)]
        listed = subprocess.CompletedProcess([], 0, json.dumps(both), "")
        with mock.patch.multiple(lib, run=mock.Mock(return_value=listed), is_paused=mock.Mock(return_value=False),
                                 daily_limit_reached=mock.Mock(return_value=False), set_last_run=mock.DEFAULT), \
             mock.patch.multiple(run, run_stage=mock.Mock(return_value=listed), tidy_merged=mock.DEFAULT, resume_review=mock.DEFAULT), \
             mock.patch.object(run.lessons, "learn"), mock.patch.object(run.stats, "ask_after_ten"):
            run.one_round({}, "140")  # only the first is asked for, and a review is finished instead
            listed.stdout = json.dumps([{"number": 141, "body": issue("echo edited")}])
            run.next_issue("ready")
        self.assertFalse(tryit.changed("141", issue("echo 141")))
        self.assertTrue(tryit.changed("141", issue("echo edited")))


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
