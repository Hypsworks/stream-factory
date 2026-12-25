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


class ProjectRunTest(unittest.TestCase):
    """The factory's own runs of a project's tests, check and prove."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        (self.tmp / "copy").mkdir()
        (self.tmp / "secret").write_text("the-login", encoding="utf-8")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.tmp / "copy")
        mock.patch.multiple(lib, CONFIG_FILE=self.tmp / "config.env", log_event=mock.Mock(), is_halted=lambda: False).start()
        mock.patch.object(tryit, "ran_open", False).start()
        self.addCleanup(mock.patch.stopall)

    def run_code(self, code: str, **options):
        try:
            result, pictures = tryit.project_run(["python3", "-c", code], **options)
        except tryit.Unprotected as error:
            self.skipTest(str(error))
        return result.returncode, result.stdout + (result.stderr or ""), pictures

    def test_nothing_outside_the_copy_can_be_read_or_changed(self):
        with mock.patch.dict(os.environ, {"GH_TOKEN": "from-the-factory"}):
            code, out, _ = self.run_code(
                "import os\nprint(os.environ.get('GH_TOKEN'))\nopen('made', 'w').write('x')\n"
                f"open({str(self.tmp / 'secret')!r}).read()")
        self.assertEqual(code, 1)
        self.assertIn("FileNotFoundError", out)
        self.assertNotIn("from-the-factory", out)
        self.assertFalse(Path("made").exists())  # it ran on a duplicate

    def test_no_internet_but_a_local_server_works(self):
        _, out, _ = self.run_code(
            "import socket\nserver = socket.create_server(('127.0.0.1', 0))\nsocket.create_connection(('localhost', server.getsockname()[1]), 5)\n"
            "print('served', flush=True)\nsocket.create_connection(('1.1.1.1', 443), 5)")
        self.assertRegex(out, r"(?s)^served\n.*Network is unreachable")

    def test_pictures_come_back_but_never_through_a_link(self):
        Path("shots").symlink_to(self.tmp)  # as a branch could commit it
        Path("file").write_text("x", encoding="utf-8")  # this too
        for shots in ("shots", "file"):
            _, _, pictures = self.run_code(
                "import os\nf = os.environ['SCREENSHOTS']\nopen(f + '/a.png', 'w').write('seen')\n"
                f"os.symlink({str(self.tmp / 'secret')!r}, f + '/b.png')", shots=shots)
            self.assertEqual(pictures, {"a.png": b"seen"})
        self.assertFalse((self.tmp / "a.png").exists())

    def test_an_ordinary_user_with_an_empty_home_that_can_be_written(self):
        code, out, _ = self.run_code(
            "import os, subprocess\nhome = os.path.expanduser('~')\nprint(os.getuid() != 0, os.listdir(home))\n"
            "open(home + '/x', 'w')\nsubprocess.run(['unshare', '--user', '--map-root-user', 'true'], check=True)\n"
            "subprocess.run(['python', '-c', ''], check=True)")
        self.assertEqual((code, out), (0, "True []\n"))

    def test_git_sees_a_fresh_repository_of_every_committed_file(self):
        for name in ("fixtures/config.env", "fixtures/node_modules/a", "é", "config.env", "other/config.env"):
            Path(name).parent.mkdir(parents=True, exist_ok=True)
            Path(name).write_text("x", encoding="utf-8")
        Path(".gitignore").write_text("config.env\n", encoding="utf-8")
        Path(".gitattributes").write_text("* filter=planted\n", encoding="utf-8")
        Path("node_modules").symlink_to(self.tmp)  # committed, so it is not followed
        subprocess.run("git init -q && git remote add origin https://me:key@host/x && git add -f .git* fixtures é node_modules"
                       " && git config filter.planted.clean 'touch ran; cat'", shell=True, check=True)
        _, out, _ = self.run_code(
            "import os, subprocess\nfor args in ('-c core.quotePath=off ls-files', 'status --porcelain', 'diff HEAD', 'remote', 'log --format=%s'):\n"
            "    print(subprocess.run(['git', *args.split()], capture_output=True, text=True, check=True).stdout.split('\\n'))\n"
            f"print(os.path.exists('other/config.env'), os.path.exists({str(self.tmp / 'secret')!r}))")
        self.assertEqual(out.splitlines(), [
            "['.gitattributes', '.gitignore', 'fixtures/config.env', 'fixtures/node_modules/a', 'node_modules', 'é', '']",
            "['']", "['']", "['']", "['The version being checked', '']", "False False"])
        self.assertFalse(Path("ran").exists())

    def test_a_cache_in_node_modules_never_reaches_the_original(self):
        packages = self.tmp / "repo" / "node_modules"
        packages.mkdir(parents=True)
        (packages / "tool").write_text("original", encoding="utf-8")
        Path("node_modules").symlink_to(packages)  # as the review's copy has it
        code, out, _ = self.run_code(
            "import os\nprint(open('node_modules/tool').read())\nos.makedirs('node_modules/.astro/a')\n"
            "open('node_modules/.astro/a/b', 'w').write('cache')\nopen('node_modules/tool', 'w').write('changed')\n"
            "print(open('node_modules/.astro/a/b').read(), open('node_modules/tool').read())")
        self.assertEqual((code, out), (0, "original\ncache changed\n"))
        self.assertEqual([(f.name, f.read_text(encoding="utf-8")) for f in packages.iterdir()], [("tool", "original")])

    def test_the_browser_in_opt_is_there_and_nothing_else_of_opt(self):
        opt, wall = self.tmp / "opt", tryit._wall
        for name in ("chrome-headless-shell/chrome-headless-shell", "test-harness/config.env"):
            (opt / name).parent.mkdir(parents=True)
            (opt / name).write_text('#!/bin/sh\necho picture >"$1"\n', encoding="utf-8")
            (opt / name).chmod(0o755)
        with mock.patch.object(tryit, "_wall", lambda *args: [  # the same run on a machine with this /opt
                "unshare", "--user", "--map-root-user", "--mount", "sh", "-ec", 'mount --rbind "$0" /opt; exec "$@"', str(opt), *wall(*args)]):
            _, out, pictures = self.run_code(
                "import os, subprocess\nprint(os.listdir('/opt'))\n"
                "subprocess.run(['/opt/chrome-headless-shell/chrome-headless-shell', os.environ['SCREENSHOTS'] + '/a.png'])", shots="shots")
        self.assertEqual((out, pictures), ("['chrome-headless-shell']\n", {"a.png": b"picture\n"}))

    def test_the_public_certificates_are_there_and_no_private_keys(self):
        if not os.path.isdir("/etc/ssl/certs"):
            self.skipTest("no certificates on this machine")
        _, out, _ = self.run_code("import os\nprint(os.listdir('/etc/ssl'), len(os.listdir('/etc/ssl/certs')))")
        self.assertEqual(out, f"['certs'] {len(os.listdir('/etc/ssl/certs'))}\n")

    def test_a_real_browser_with_its_own_sandbox_saves_a_picture(self):
        paths = ("/opt/chrome-headless-shell/chrome-headless-shell", "/usr/bin/google-chrome", "/usr/bin/chromium")
        browser = next(filter(os.path.exists, paths), None)
        if not browser:
            self.skipTest("no browser on this machine")
        with mock.patch.object(lib, "MAX_RUN_SECONDS", 90):
            code, out, pictures = self.run_code(
                f"import os, subprocess\nsys = subprocess.run([{browser!r}, '--headless', '--disable-gpu', "
                "'--screenshot=' + os.environ['SCREENSHOTS'] + '/a.png', 'data:text/html,hello'])\n"
                "raise SystemExit(sys.returncode)", shots="shots")
        self.assertEqual((code, list(pictures)), (0, ["a.png"]), out[-2000:])

    def test_time_limit_and_merged_output(self):
        with mock.patch.object(lib, "MAX_RUN_SECONDS", 2):
            code, out, _ = self.run_code("import sys, time\nprint('begun', file=sys.stderr, flush=True)\ntime.sleep(30)", merge=True)
        self.assertNotEqual(code, 0)
        self.assertIn("begun", out)

    def test_without_the_protection(self):
        with mock.patch.object(tryit, "SANDBOX", "echo no namespaces here >&2; exit 1"):
            with self.assertRaisesRegex(tryit.Unprotected, "no namespaces here|unshare"):
                tryit.project_run(["python3", "-c", "open('ran', 'w')"])
            self.assertFalse(Path("ran").exists())
            (self.tmp / "config.env").write_text("OPEN_TESTS=true\n", encoding="utf-8")
            self.assertEqual(tryit.project_run(["python3", "-c", "open('ran', 'w')"])[0].returncode, 0)
        self.assertTrue(Path("ran").exists() and tryit.ran_open)

    def test_a_change_that_breaks_the_preparation_never_runs_openly(self):
        self.run_code("")  # skips where the protection can't be set up
        (self.tmp / "config.env").write_text("OPEN_TESTS=true\n", encoding="utf-8")
        Path(".gitattributes").write_text("a working-tree-encoding=no-such-one\n", encoding="utf-8")
        Path("a").write_text("x", encoding="utf-8")
        subprocess.run("git init -q && git add .gitattributes && git update-index --add --cacheinfo"
                       " 100644,$(git hash-object -w --no-filters a),a", shell=True, check=True)
        code, out, _ = self.run_code(f"open({str(self.tmp / 'ran')!r}, 'w')")
        self.assertEqual((code, tryit.ran_open, (self.tmp / "ran").exists()), (1, False, False))
        self.assertIn("could not be prepared for a closed-off run", out)


class UnprotectedReviewTest(test_verify._MainPipelineTestBase):
    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""
    auto_merge = "false"

    def test_a_hook_the_change_brings_along_never_runs(self):
        ran = self.repo_dir / "hook-ran"
        subprocess.run(f"git checkout -q {self.branch} && mkdir hooks && printf '#!/bin/sh\\ntouch {ran}\\n' >hooks/post-checkout"
                       " && chmod +x hooks/post-checkout && git add hooks && git commit -q -m hook && git checkout -q main"
                       " && git commit -q --allow-empty -m moved"  # so the review checks out in its copy, to combine the two
                       " && git config core.hooksPath hooks", shell=True, check=True)  # a path in the project, as husky sets it
        self.assertEqual(self._run_main(), 0)
        self.assertFalse(ran.exists())

    def test_it_stops_for_a_person_and_the_report_says_when_it_ran_open(self):
        for opened in (False, True):
            with mock.patch.object(tryit, "ran_open", opened):
                self.assertEqual(self._run_main(), 0)
            self.assertEqual("ran without protection" in self._gh_call("gh", "issue", "comment")[-1], opened)
            self.gh_calls, self.claude_calls = [], 0
        with mock.patch.object(tryit, "project_run", side_effect=tryit.Unprotected("no namespaces")):
            self.assertEqual(self._run_main(), 1)
        said = self._gh_call("gh", "issue", "comment")[-1]
        self.assertRegex(said, r"(?s)OPEN_TESTS=true.*no namespaces")
        self.assertEqual(self.claude_calls, 0)
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:needs-human"))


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
