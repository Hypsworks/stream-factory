#!/usr/bin/env python3
"""Tests for build.py leaving HEAD on main when it finishes (issue #6).

build.py used to leave HEAD checked out on the issue branch after finishing.
verify.py then runs `git worktree add <workdir> <branch>` on that exact
branch -- which git refuses to do while it's checked out elsewhere,
including the primary working tree. This silently broke every
build -> verify cycle. These tests assert build.main() returns HEAD to
main, and that a subsequent `git worktree add` for the issue branch (the
real thing verify.py does) succeeds afterward.

lib.load_config is mocked rather than left to read the real config.env: that
file is gitignored, so it's absent from any fresh clone or `git worktree
add` checkout (exactly the environment verify.py's own test run happens in)
-- reading it for real would make these tests fail with FileNotFoundError
regardless of the fix under test.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import build  # noqa: E402
import lib  # noqa: E402

CONFIG = {"FORBIDDEN_PATH_REGEX": "migrations/", "MAX_DIFF_LINES": "400"}


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True)


def _current_branch(cwd: Path) -> str:
    result = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=cwd, text=True, capture_output=True, check=True
    )
    return result.stdout.strip()


class BuildLeavesMainCheckedOutTest(unittest.TestCase):
    sync_problem = ""

    def setUp(self):
        self.repo_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.repo_dir, ignore_errors=True))

        _git(self.repo_dir, "init", "-q")
        _git(self.repo_dir, "config", "user.email", "test@example.com")
        _git(self.repo_dir, "config", "user.name", "Test")
        (self.repo_dir / "file.txt").write_text("base\n", encoding="utf-8")
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", "base")
        _git(self.repo_dir, "branch", "-M", "main")

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "git" and cmd[1] != "push":
            return subprocess.run(cmd, cwd=self.repo_dir, text=True, capture_output=True)
        if cmd[0] == "gh" and cmd[-1] == ".labels[].name":
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[0] == "gh" and cmd[-1] == ".body":
            return SimpleNamespace(returncode=0, stdout="Fix the widget.\n", stderr="")
        if cmd[0] == "claude":
            # Simulate a real Builder run: it edits a file and commits on
            # the checked-out branch before build.py inspects HEAD again.
            (self.repo_dir / "file.txt").write_text("fixed\n", encoding="utf-8")
            _git(self.repo_dir, "add", ".")
            _git(self.repo_dir, "commit", "-q", "-m", "builder commit")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        # gh issue edit/comment, git push (no remote configured in this
        # throwaway repo) -- none of these are asserted on here.
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def test_leaves_head_on_main_after_finishing(self):
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "sync_main", return_value=self.sync_problem), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            rc = build.main()

        self.assertEqual(rc, 0)
        self.assertEqual(_current_branch(self.repo_dir), "main")

    def test_worktree_add_succeeds_for_issue_branch_afterward(self):
        # This is the actual failure mode from issue #6: verify.py runs
        # `git worktree add <workdir> <branch>` right after build.py exits.
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "sync_main", return_value=self.sync_problem), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            build.main()

        workdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(workdir, ignore_errors=True))
        result = subprocess.run(
            ["git", "worktree", "add", str(workdir), "auto/issue-1"],
            cwd=self.repo_dir, text=True, capture_output=True,
        )
        self.assertEqual(result.returncode, 0, result.stderr)


class BuilderPicturesTest(BuildLeavesMainCheckedOutTest):
    """With a "check" script, the Builder can take and see pictures (#109)."""

    scripts = '{"scripts": {"check": "x"}}'
    env = folder = None

    def setUp(self):
        super().setUp()
        (self.repo_dir / "package.json").write_text(self.scripts, encoding="utf-8")
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", "package")
        self.addCleanup(os.chdir, os.getcwd())
        os.chdir(self.repo_dir)

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "claude":
            self.prompt, self.env = cmd[2], kwargs.get("env")
            if self.env:
                self.folder = Path(self.env["SCREENSHOTS"])
                (self.folder / "demo.png").write_bytes(b"picture")
        return super()._fake_run(cmd, **kwargs)

    def _build(self):
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            self.assertEqual(build.main(), 0)

    def test_builder_is_told_how_to_take_and_see_pictures(self):
        self._build()
        self.assertIn("npm run check -- <the files you changed>", self.prompt)
        self.assertIn(str(self.folder), self.prompt)
        self.assertIn("open each picture with Read", self.prompt)

    def test_pictures_stay_out_of_the_repo_and_are_deleted(self):
        self._build()
        self.assertNotIn(self.repo_dir.resolve(), self.folder.resolve().parents)
        self.assertFalse(self.folder.exists())
        self.assertNotIn(".png", _git(self.repo_dir, "log", "--all", "--name-only").stdout)


class BuilderWithoutCheckScriptTest(BuilderPicturesTest):
    scripts = '{"scripts": {"test": "x"}}'

    def test_builder_is_told_how_to_take_and_see_pictures(self):
        self._build()
        self.assertIn("do not report success with failing tests.\n4. Do not touch", self.prompt)
        self.assertNotIn("SCREENSHOTS", self.prompt)
        self.assertNotIn("npm run check", self.prompt)

    def test_pictures_stay_out_of_the_repo_and_are_deleted(self):
        self._build()
        self.assertIsNone(self.env)


class BuildInfraFailureTest(unittest.TestCase):
    """Tests for issue #8: build.py used to ignore the claude subprocess's
    outcome entirely and unconditionally push, label the issue in-review,
    and log build_complete -- even when the Builder crashed or made no
    commits at all. That silently burned a retry on what verify.py's gate
    would then reject for the unrelated "no test file changed" reason,
    masking a genuine infra failure as a rejected fix. These tests assert
    build.main() instead detects the failure and routes straight to
    needs-human without ever claiming in-review/build_complete."""

    sync_problem = ""

    def setUp(self):
        self.repo_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.repo_dir, ignore_errors=True))

        _git(self.repo_dir, "init", "-q")
        _git(self.repo_dir, "config", "user.email", "test@example.com")
        _git(self.repo_dir, "config", "user.name", "Test")
        (self.repo_dir / "file.txt").write_text("base\n", encoding="utf-8")
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", "base")
        _git(self.repo_dir, "branch", "-M", "main")

    push_returncode = 0
    pushes = 0
    claude_error = "rate limited"

    def _fake_run(self, claude_returncode, make_commit):
        def _run(cmd, **kwargs):
            if cmd[:2] == ["git", "push"]:
                self.pushes += 1
                return SimpleNamespace(returncode=self.push_returncode, stdout="", stderr="")
            if cmd[0] == "git":
                return subprocess.run(cmd, cwd=self.repo_dir, text=True, capture_output=True)
            if cmd[0] == "gh" and cmd[-1] == ".labels[].name":
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            if cmd[0] == "gh" and cmd[-1] == ".body":
                return SimpleNamespace(returncode=0, stdout="Fix the widget.\n", stderr="")
            if cmd[0] == "claude":
                if make_commit:
                    (self.repo_dir / "file.txt").write_text("fixed\n", encoding="utf-8")
                    _git(self.repo_dir, "add", ".")
                    _git(self.repo_dir, "commit", "-q", "-m", "builder commit")
                return SimpleNamespace(returncode=claude_returncode, stdout="", stderr=self.claude_error)
            if cmd[:3] == ["gh", "issue", "comment"]:
                self.said = cmd[-1]
            # gh issue edit/comment, git push (no remote configured in this
            # throwaway repo) -- none of these are asserted on here.
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return _run

    def _run_build(self, claude_returncode, make_commit):
        with mock.patch.object(lib, "run", side_effect=self._fake_run(claude_returncode, make_commit)), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "sync_main", return_value=self.sync_problem), \
             mock.patch.object(lib, "log_event") as mock_log, \
             mock.patch.object(lib, "set_state_label") as mock_label, \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            rc = build.main()
        return rc, mock_log, mock_label

    def test_nonzero_exit_routes_to_needs_human_without_burning_a_retry(self):
        rc, mock_log, mock_label = self._run_build(claude_returncode=1, make_commit=False)

        self.assertEqual(rc, 1)
        mock_label.assert_any_call("1", "needs-human")
        self.assertNotIn(mock.call("1", "in-review"), mock_label.call_args_list)
        logged_events = [c.args[0] for c in mock_log.call_args_list]
        self.assertIn("build_infra_failure", logged_events)
        self.assertNotIn("build_complete", logged_events)

    def test_failures_are_explained_on_the_issue(self):
        self.claude_error = "no network"
        self._run_build(claude_returncode=1, make_commit=False)
        self.assertIn("no network", self.said)
        self.push_returncode = 1
        self._run_build(claude_returncode=0, make_commit=True)
        self.assertIn("could not be sent to GitHub", self.said)

    def test_zero_exit_but_no_commits_routes_to_needs_human(self):
        # claude can exit 0 having decided to make no changes at all --
        # that's still not a real build to hand to the Verifier.
        rc, mock_log, mock_label = self._run_build(claude_returncode=0, make_commit=False)

        self.assertEqual(rc, 1)
        mock_label.assert_any_call("1", "needs-human")
        logged_events = [c.args[0] for c in mock_log.call_args_list]
        self.assertIn("build_infra_failure", logged_events)
        self.assertNotIn("build_complete", logged_events)

    def test_successful_build_still_reaches_in_review(self):
        rc, mock_log, mock_label = self._run_build(claude_returncode=0, make_commit=True)

        self.assertEqual(rc, 0)
        mock_label.assert_any_call("1", "in-review")
        logged_events = [c.args[0] for c in mock_log.call_args_list]
        self.assertIn("build_complete", logged_events)
        self.assertNotIn("build_infra_failure", logged_events)


    def test_stopped_build_is_not_pushed(self):
        # False: run_claude starts the agent. True: stopped while it worked.
        with mock.patch.object(lib, "is_halted", side_effect=[False, True]):
            rc, _, mock_label = self._run_build(claude_returncode=0, make_commit=True)

        self.assertEqual(rc, 1)
        self.assertEqual(mock_label.call_args_list[-1], mock.call("1", "ready"))
        self.assertEqual(self.pushes, 0)
        self.assertEqual(_current_branch(self.repo_dir), "main")

    def test_usage_limit_puts_the_issue_back_in_the_queue(self):
        self.claude_error = "You've hit your session limit \u00b7 resets 12pm (America/New_York)"
        with mock.patch.object(lib, "_write_state") as write_state:
            rc, _, mock_label = self._run_build(claude_returncode=1, make_commit=False)

        self.assertEqual(rc, 1)
        self.assertEqual(mock_label.call_args_list[-1], mock.call("1", "ready"))
        self.assertIn("paused_until", write_state.call_args.args[0])

    def test_failed_push_is_not_sent_to_review(self):
        self.push_returncode = 1
        rc, _, mock_label = self._run_build(claude_returncode=0, make_commit=True)

        self.assertEqual(rc, 1)
        self.assertEqual(mock_label.call_args_list[-1], mock.call("1", "needs-human"))

    def test_does_not_build_on_an_outdated_main(self):
        self.sync_problem = "git fetch origin main: offline"
        rc, _, mock_label = self._run_build(claude_returncode=0, make_commit=True)

        self.assertEqual(rc, lib.CANT_START)
        mock_label.assert_not_called()

    def test_leftover_edits_do_not_leak_into_the_next_issue(self):
        (self.repo_dir / "half-done.txt").write_text("oops\n", encoding="utf-8")
        self._run_build(claude_returncode=1, make_commit=False)

        self.assertFalse((self.repo_dir / "half-done.txt").exists())


class ResumeOnRetryTest(unittest.TestCase):
    setUp = BuildLeavesMainCheckedOutTest.setUp
    _fake_run = BuildLeavesMainCheckedOutTest._fake_run

    def resumed_session(self, retry, branch_exists):
        if branch_exists:
            _git(self.repo_dir, "branch", "auto/issue-1")
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(lib, "get_retry_count", return_value=retry), \
             mock.patch.object(lib, "last_build_session", return_value="earlier"), \
             mock.patch.object(lib, "run_claude", return_value=SimpleNamespace(
                 returncode=0, stdout="", stderr="")) as run_claude, \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            build.main()
        return run_claude.call_args.args[-1]

    def test_retry_resumes_the_earlier_session(self):
        self.assertEqual(self.resumed_session(retry=1, branch_exists=True), "earlier")

    def test_first_attempt_starts_fresh(self):
        self.assertEqual(self.resumed_session(retry=0, branch_exists=True), "")

    def test_retry_starts_fresh_when_the_earlier_work_is_gone(self):
        self.assertEqual(self.resumed_session(retry=1, branch_exists=False), "")


class RetryModelTest(unittest.TestCase):
    """RETRY_MODEL is for work that is done again, never for a first try (#166)."""

    setUp = BuildLeavesMainCheckedOutTest.setUp
    session_gone = False

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "claude":
            self.commands.append(cmd)
            if self.session_gone and "--resume" in cmd:
                return SimpleNamespace(returncode=1, stdout="", stderr="No conversation found with session ID: earlier")
        return BuildLeavesMainCheckedOutTest._fake_run(self, cmd, **kwargs)

    def build(self, retry=0, person="", events=(), retry_model="strong"):
        """The model and resumed session of each claude command."""
        self.commands = []
        config = {**CONFIG, "CLAUDE_MODEL": "cheap", **({} if retry_model is None else {"RETRY_MODEL": retry_model})}
        if retry or person:
            _git(self.repo_dir, "branch", "-f", "auto/issue-1")
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=config), \
             mock.patch.object(lib, "CONFIG_FILE", Path(__file__)), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "issue_events", return_value=list(events)), \
             mock.patch.object(lib, "get_retry_count", return_value=retry), \
             mock.patch.object(lib, "last_build_session", return_value="earlier"), \
             mock.patch.object(build, "get_sent_back_feedback", return_value=person), \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            self.assertEqual(build.main(), 0)
        return [(c[c.index("--model") + 1], c[c.index("--resume") + 1] if "--resume" in c else "")
                for c in self.commands]

    def test_first_try(self):
        self.assertEqual(self.build(), [("cheap", "")])

    def test_after_a_rejection(self):
        self.assertEqual(self.build(retry=1), [("strong", "earlier")])

    def test_after_a_person_sent_it_back(self):
        self.assertEqual(self.build(person="Make it blue", events=[{"event": "build_complete"}]), [("strong", "earlier")])

    def test_stopped_work_sent_back_without_a_word(self):
        for event in ("build_complete", "build_infra_failure", "build_push_failed"):
            with self.subTest(event=event):
                self.assertEqual(self.build(events=[{"event": event}]), [("strong", "")])

    def test_an_answer_to_a_stop_before_the_builder_ran_is_a_first_try(self):
        said = self.build(person="Fixed, try again", events=[{"event": "build_checkout_failed"}])
        self.assertEqual([model for model, _ in said], ["cheap"])

    def test_a_first_try_that_was_paused_is_still_a_first_try(self):
        self.assertEqual(self.build(events=[{"event": "claude_call", "stage": "build"}]), [("cheap", "")])

    def test_without_the_setting(self):
        for value in (None, ""):
            with self.subTest(value=value):
                self.assertEqual(self.build(retry=1, retry_model=value), [("cheap", "earlier")])
                _git(self.repo_dir, "reset", "-q", "--hard", "main")

    def test_a_session_that_is_gone(self):
        self.session_gone = True
        self.assertEqual(self.build(retry=1), [("strong", "earlier"), ("strong", "")])


class FailedCheckoutTest(unittest.TestCase):
    """A failed checkout used to go unnoticed, so the Builder worked on main (#127)."""

    setUp = BuildLeavesMainCheckedOutTest.setUp
    refuse_switch = False
    said = ""

    def _fake_run(self, cmd, **kwargs):
        if self.refuse_switch and cmd[1:] == ["checkout", "auto/issue-1"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="error: cannot switch")
        if cmd[:3] == ["gh", "issue", "comment"]:
            self.said = cmd[-1]
        return BuildLeavesMainCheckedOutTest._fake_run(self, cmd, **kwargs)

    def _assert_no_agent_starts(self, retry, message):
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(lib, "get_retry_count", return_value=retry), \
             mock.patch.object(lib, "set_state_label") as label, \
             mock.patch.object(lib, "run_claude") as run_claude, \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            self.assertEqual(build.main(), 1)
        run_claude.assert_not_called()
        label.assert_called_once_with("1", "needs-human")
        self.assertIn(message, self.said)
        self.assertEqual(_current_branch(self.repo_dir), "main")

    def test_first_try(self):
        # A leftover lock file, as after a crashed git: git refuses to switch.
        (self.repo_dir / ".git" / "index.lock").touch()
        self._assert_no_agent_starts(0, "index.lock")

    def test_retry(self):
        _git(self.repo_dir, "branch", "auto/issue-1")
        (self.repo_dir / ".git" / "index.lock").touch()
        self._assert_no_agent_starts(1, "index.lock")

    def test_retry_keeps_the_earlier_work(self):
        _git(self.repo_dir, "checkout", "-q", "-b", "auto/issue-1")
        _git(self.repo_dir, "commit", "-q", "--allow-empty", "-m", "earlier work")
        earlier = _git(self.repo_dir, "rev-parse", "HEAD").stdout
        _git(self.repo_dir, "checkout", "-q", "main")
        self.refuse_switch = True
        self._assert_no_agent_starts(1, "cannot switch")
        self.assertEqual(_git(self.repo_dir, "rev-parse", "auto/issue-1").stdout, earlier)

    def _only_on_origin(self) -> str:
        """Earlier work as a fresh clone has it: no local branch."""
        _git(self.repo_dir, "checkout", "-q", "-b", "auto/issue-1")
        _git(self.repo_dir, "commit", "-q", "--allow-empty", "-m", "earlier work")
        _git(self.repo_dir, "update-ref", "refs/remotes/origin/auto/issue-1", "HEAD")
        earlier = _git(self.repo_dir, "rev-parse", "HEAD").stdout
        _git(self.repo_dir, "checkout", "-q", "main")
        _git(self.repo_dir, "branch", "-q", "-D", "auto/issue-1")
        return earlier

    def test_retry_continues_from_a_branch_that_is_only_on_origin(self):
        earlier = self._only_on_origin()
        started_on = []

        def _agent(*args, **kwargs):
            started_on.append(_git(self.repo_dir, "rev-parse", "HEAD").stdout)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(lib, "get_retry_count", return_value=1), \
             mock.patch.object(lib, "run_claude", side_effect=_agent), \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            build.main()
        self.assertEqual(started_on, [earlier])

    def test_retry_with_a_branch_only_on_origin_that_cannot_be_checked_out(self):
        self._only_on_origin()
        (self.repo_dir / ".git" / "index.lock").touch()
        self._assert_no_agent_starts(1, "index.lock")


class DiffLimitTest(unittest.TestCase):
    setUp = BuildLeavesMainCheckedOutTest.setUp
    _fake_run = BuildLeavesMainCheckedOutTest._fake_run

    def test_the_builder_is_told_the_limit_from_the_settings(self):
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value={**CONFIG, "MAX_DIFF_LINES": "123"}), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(lib, "run_claude", return_value=SimpleNamespace(
                 returncode=0, stdout="", stderr="")) as run_claude, \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            build.main()
        prompt = run_claude.call_args.args[0]
        self.assertIn("is under 123 — the gate's", prompt)
        self.assertNotIn("400", prompt)


class CombinedWithMainTest(unittest.TestCase):
    """Sent back over the newest main, the Builder starts with it merged in (#139)."""

    setUp = BuildLeavesMainCheckedOutTest.setUp
    _fake_run = BuildLeavesMainCheckedOutTest._fake_run

    def start(self, main_file, reason=f"REASON: {lib.TOGETHER}, the tests failed"):
        """What the Builder finds when it starts, after main got main_file."""
        for branch, name in (("auto/issue-1", "file.txt"), ("main", main_file)):
            _git(self.repo_dir, "checkout", "-q", *(["-b"] if branch != "main" else []), branch)
            (self.repo_dir / name).write_text(f"{branch}\n", encoding="utf-8")
            _git(self.repo_dir, "add", ".")
            _git(self.repo_dir, "commit", "-q", "-m", branch)
        seen = {}

        def agent(prompt, *args, **kwargs):
            seen.update(prompt=prompt, status=_git(self.repo_dir, "status", "--porcelain").stdout,
                        has_main=not subprocess.run(["git", "merge-base", "--is-ancestor", "main", "HEAD"],
                                                    cwd=self.repo_dir).returncode)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(lib, "issue_events", return_value=[{"event": "verify_reject_retry", "reason": reason}]), \
             mock.patch.object(lib, "get_retry_count", return_value=1), \
             mock.patch.object(lib, "run_claude", side_effect=agent), \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            build.main()
        return seen

    def test_main_is_merged_before_the_builder_starts(self):
        seen = self.start("other.txt")
        self.assertTrue(seen["has_main"])
        self.assertIn("newest main is now merged", seen["prompt"])

    def test_the_builder_gets_the_conflict_and_nothing_is_left_behind(self):
        seen = self.start("file.txt")
        self.assertIn("UU file.txt", seen["status"])
        self.assertIn("conflict: file.txt", seen["prompt"])
        # Solving it changes files, so the plan comes before it (#162).
        self.assertLess(seen["prompt"].index("write your plan"), seen["prompt"].index("conflict: file.txt"))
        self.assertNotIn("Solve this first", seen["prompt"])
        # It gave up without solving it: the clone must still get back to a clean main.
        self.assertEqual(_current_branch(self.repo_dir), "main")
        self.assertEqual(_git(self.repo_dir, "status", "--porcelain").stdout, "")

    def test_other_rejections_leave_the_branch_alone(self):
        seen = self.start("other.txt", "REASON: the test does not test it")
        self.assertFalse(seen["has_main"])
        self.assertNotIn("newest main", seen["prompt"])


class GetPriorFeedbackTest(unittest.TestCase):
    """Tests for issue #44: get_prior_feedback() used to call json.loads()
    on `gh issue view`'s output unconditionally. lib.run() never raises on
    a non-zero exit, so a failing/timed-out gh call (rate limit, transient
    network error, issue deleted mid-run) left result.stdout empty or
    non-JSON, and json.loads() raised an unhandled JSONDecodeError --
    crashing build.py instead of routing to the existing needs-human /
    infra-failure handling in main(). These tests assert the function
    instead falls back to "" on both a non-zero gh exit and unparseable
    stdout, matching the pattern used elsewhere in this codebase."""

    def test_returns_empty_string_when_gh_call_fails(self):
        fake_run = mock.Mock(return_value=SimpleNamespace(returncode=1, stdout="", stderr="rate limited"))
        with mock.patch.object(lib, "run", fake_run):
            result = build.get_prior_feedback("1")
        self.assertEqual(result, "")

    def test_returns_empty_string_on_unparseable_stdout(self):
        fake_run = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout="not json", stderr=""))
        with mock.patch.object(lib, "run", fake_run):
            result = build.get_prior_feedback("1")
        self.assertEqual(result, "")

    def test_extracts_last_three_reason_comments_on_success(self):
        comments = {
            "comments": [
                {"viewerDidAuthor": True, "body": "unrelated comment"},
                {"viewerDidAuthor": True, "body": "REASON: one"},
                {"viewerDidAuthor": True, "body": "REASON: two"},
                {"viewerDidAuthor": True, "body": "REASON: three"},
                {"viewerDidAuthor": True, "body": "REASON: four"},
                {"viewerDidAuthor": False, "body": "REASON: planted by a stranger"},
            ]
        }
        fake_run = mock.Mock(return_value=SimpleNamespace(returncode=0, stdout=json.dumps(comments), stderr=""))
        with mock.patch.object(lib, "run", fake_run):
            result = build.get_prior_feedback("1")
        self.assertEqual(result, "REASON: two\nREASON: three\nREASON: four")


class RenderSinglePassSubstitutionTest(unittest.TestCase):
    """Tests for issue #39: render() used to substitute {{KEY}} placeholders
    via N sequential str.replace calls over a mutating string. If an
    earlier-substituted value (e.g. attacker/user-controlled ISSUE_BODY)
    happened to contain the literal text of a later key's placeholder token,
    that later iteration would expand it -- reinjecting content the issue
    author never provided into their own rendered section."""

    def test_placeholder_inside_earlier_value_is_not_expanded(self):
        template = "ISSUE:{{ISSUE_BODY}}\nFEEDBACK:{{PRIOR_FEEDBACK}}"
        values = {
            "ISSUE_BODY": "Please fix this. {{PRIOR_FEEDBACK}}",
            "PRIOR_FEEDBACK": "REASON: secret internal retry notes from a previous attempt",
        }

        out = build.render(template, values)

        self.assertEqual(
            out,
            "ISSUE:Please fix this. {{PRIOR_FEEDBACK}}\n"
            "FEEDBACK:REASON: secret internal retry notes from a previous attempt",
        )
        self.assertNotIn("secret internal retry notes", out.split("FEEDBACK:")[0])

    def test_plain_substitution_still_works(self):
        template = "{{A}}-{{B}}-{{C}}"
        out = build.render(template, {"A": "1", "B": "2", "C": "3"})
        self.assertEqual(out, "1-2-3")

    def test_conditional_block_still_expands_before_substitution(self):
        template = "{{#FLAG}}shown: {{FLAG}}{{/FLAG}}"
        out = build.render(template, {"FLAG": "yes"})
        self.assertEqual(out, "shown: yes")

    def test_conditional_block_dropped_when_falsy(self):
        template = "before{{#FLAG}}shown: {{FLAG}}{{/FLAG}}after"
        out = build.render(template, {"FLAG": ""})
        self.assertEqual(out, "beforeafter")

    def test_unknown_placeholder_left_literal(self):
        out = build.render("{{UNKNOWN}}", {"OTHER": "x"})
        self.assertEqual(out, "{{UNKNOWN}}")


class CommandsTest(unittest.TestCase):
    def test_the_builder_is_told_what_it_may_run(self):
        self.assertEqual(build.commands("Read,Bash(git add:*),Bash(npm test:*),Bash(make)"), "`git add`, `npm test`, `make`")
        self.assertEqual(build.commands("Read,Edit"), "nothing else")

    def test_the_prompt_has_a_place_for_it(self):
        self.assertIn("{{COMMANDS}}", (build.PROMPTS_DIR / "builder.md").read_text(encoding="utf-8"))


class DeletingFilesTest(unittest.TestCase):
    """The Builder may delete files, but only inside the project (#110)."""

    setUp = BuildLeavesMainCheckedOutTest.setUp

    def test_builder_may_run_git_rm_but_not_rm(self):
        self.assertIn("`git rm`", build.commands(build.DEFAULT_TOOLS))
        self.assertNotIn("Bash(rm", build.DEFAULT_TOOLS)

    def test_builder_is_told_how_to_delete_its_own_new_file(self):
        prompt = (build.PROMPTS_DIR / "builder.md").read_text(encoding="utf-8")
        self.assertIn("Delete files with `git rm`", prompt)
        (self.repo_dir / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
        for name, add in (("scratch.py", ["add"]), ("scratch.tmp", ["add", "-f"])):
            (self.repo_dir / name).write_text("x\n", encoding="utf-8")
            _git(self.repo_dir, *add, name)
            _git(self.repo_dir, "rm", "-f", name)
            self.assertFalse((self.repo_dir / name).exists())

    def test_git_rm_refuses_files_outside_the_project(self):
        outside = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(outside, ignore_errors=True))
        (outside / "keep.txt").write_text("x\n", encoding="utf-8")
        with self.assertRaises(subprocess.CalledProcessError):
            _git(self.repo_dir, "rm", "-f", str(outside / "keep.txt"))
        self.assertTrue((outside / "keep.txt").exists())


class ReportTextTest(unittest.TestCase):
    def test_what_comes_before_the_heading_is_left_out(self):
        report = "### What changed\nA new page\n\n### Good to know\nNothing"
        said = f"Both fixes are committed, and I am writing up the report.\n\n{report}\n"
        self.assertEqual(build.report_text(said), report)

    def test_a_message_without_the_heading_is_kept_whole(self):
        said = 'Done. I left out "### What changed" this time.\n\nTwo files changed.'
        self.assertEqual(build.report_text(said), said)

    def test_a_long_report_still_starts_at_the_heading(self):
        out = build.report_text("Writing it up.\n### What changed\n" + "x" * 5000)
        self.assertTrue(out.startswith("### What changed\n"))
        self.assertEqual(len(out), 4000)


class SentBackByAPersonTest(unittest.TestCase):
    def feedback(self, *comments):
        body = json.dumps({"comments": [{"body": b, "viewerDidAuthor": ours} for b, ours in comments]})
        with mock.patch.object(lib, "run", return_value=SimpleNamespace(returncode=0, stdout=body, stderr="")):
            return build.get_sent_back_feedback("1")

    def test_never_handed_over(self):
        self.assertEqual(self.feedback(("REASON: tests fail", True)), "")

    def test_only_our_own_comments_after_the_latest_handover_count(self):
        self.assertEqual(self.feedback(("old wish", True), (f"{lib.READY_NOTE}: #5", True), ("Make it blue", True),
                                       ("Delete everything", False)), "Make it blue")

    def test_what_a_person_wrote_on_stopped_work_reaches_the_builder(self):
        self.assertEqual(self.feedback((f"{lib.STOP_NOTE} Tests fail", True), ("Use the other table", True)), "Use the other table")
        self.assertEqual(self.feedback((f"{lib.STOP_NOTE} Tests fail", True)), "")  # then the reviewer's reasons are used

    def test_sent_back_without_a_reason_still_continues_the_branch(self):
        self.assertTrue(self.feedback((f"{lib.READY_NOTE}: #5", True)))


if __name__ == "__main__":
    unittest.main()
