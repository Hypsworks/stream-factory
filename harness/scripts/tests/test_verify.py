#!/usr/bin/env python3
"""Tests for verify.py: pre_fix_test_output (issue #2) and the main()
decision logic that acts on gate/verdict results (issue #62).

A repo-wide `git checkout <base> -- .` reverts every tracked file back to
the pre-fix commit, including the changed test file(s) themselves whenever
they already existed at base. That makes the "pre-fix" run just re-run the
*old* test against the *old* source -- which trivially passes -- instead of
the *new* test against the *old* source, defeating the discriminating-test
check the Verifier relies on. These tests assert the fixed behavior: source
is reverted to pre-fix, but the changed test file keeps its post-fix
content while the pre-fix run executes.
"""
from __future__ import annotations

import contextlib
import http.client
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
import gate  # noqa: E402
import jev  # noqa: E402
import lib  # noqa: E402
import verify  # noqa: E402


def _run_openly(test):  # the protection is tested in test_tryit.py, and these tests stand in for lib.run
    patched = mock.patch.object(verify.tryit, "project_run", verify.tryit.open_run)
    patched.start()
    test.addCleanup(patched.stop)


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", *args], cwd=cwd, text=True, capture_output=True, check=True)


class PreFixTestOutputTest(unittest.TestCase):
    def setUp(self):
        _run_openly(self)
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        _git(self.tmpdir, "init", "-q")
        _git(self.tmpdir, "config", "user.email", "test@example.com")
        _git(self.tmpdir, "config", "user.name", "Test")

        (self.tmpdir / "src.txt").write_text("OLD_SOURCE\n", encoding="utf-8")
        (self.tmpdir / "mytest.sh").write_text(
            "#!/usr/bin/env bash\necho OLD_TEST_MARKER\n", encoding="utf-8"
        )
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "base")
        _git(self.tmpdir, "branch", "base")

        _git(self.tmpdir, "checkout", "-q", "-b", "fix")
        (self.tmpdir / "src.txt").write_text("NEW_SOURCE\n", encoding="utf-8")
        (self.tmpdir / "mytest.sh").write_text(
            "#!/usr/bin/env bash\ncat src.txt\n", encoding="utf-8"
        )
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "fix")

    def _run_in_repo(self, fn):
        old_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        try:
            return fn()
        finally:
            os.chdir(old_cwd)

    def test_reverts_source_but_keeps_new_test_content(self):
        # The new/changed test (cats src.txt) must run against the reverted
        # (pre-fix) source, not against a reverted copy of itself.
        output = self._run_in_repo(
            lambda: verify.pre_fix_test_output("base", "fix", ["mytest.sh"])
        )
        self.assertIn("OLD_SOURCE", output)
        self.assertNotIn("OLD_TEST_MARKER", output)

    def test_restores_branch_state_afterwards(self):
        self._run_in_repo(
            lambda: verify.pre_fix_test_output("base", "fix", ["mytest.sh"])
        )
        self.assertEqual(
            (self.tmpdir / "src.txt").read_text(encoding="utf-8").strip(), "NEW_SOURCE"
        )
        self.assertEqual(
            (self.tmpdir / "mytest.sh").read_text(encoding="utf-8"),
            "#!/usr/bin/env bash\ncat src.txt\n",
        )

    def test_no_test_files_skips_pre_fix_run(self):
        output = self._run_in_repo(lambda: verify.pre_fix_test_output("base", "fix", []))
        self.assertIn("skipped", output)


class PreFixTestOutputNewSourceFileTest(unittest.TestCase):
    """Issue #10: if the fix's logic lives in a brand-new source file (not
    just a modified one), `git checkout base -- .` never deletes it, since
    that command only updates paths that exist in `base`. The pre-fix run
    must not see the new file's post-fix content."""

    def setUp(self):
        _run_openly(self)
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        _git(self.tmpdir, "init", "-q")
        _git(self.tmpdir, "config", "user.email", "test@example.com")
        _git(self.tmpdir, "config", "user.name", "Test")

        (self.tmpdir / "README.txt").write_text("base\n", encoding="utf-8")
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "base")
        _git(self.tmpdir, "branch", "base")

        _git(self.tmpdir, "checkout", "-q", "-b", "fix")
        # The fix adds a brand-new module the new test imports/uses.
        (self.tmpdir / "newmodule.py").write_text(
            "def value():\n    return 'NEW_MODULE_VALUE'\n", encoding="utf-8"
        )
        (self.tmpdir / "mytest.py").write_text(
            "import newmodule\nprint(newmodule.value())\n", encoding="utf-8"
        )
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "fix")

    def _run_in_repo(self, fn):
        old_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        try:
            return fn()
        finally:
            os.chdir(old_cwd)

    def test_new_source_file_is_removed_before_pre_fix_run(self):
        output = self._run_in_repo(
            lambda: verify.pre_fix_test_output("base", "fix", ["mytest.py"])
        )
        # Against genuinely old behavior, newmodule.py must not exist, so
        # the new test should fail (ModuleNotFoundError), not print the
        # post-fix value.
        self.assertNotIn("NEW_MODULE_VALUE", output)

    def test_new_source_file_is_restored_afterwards(self):
        self._run_in_repo(
            lambda: verify.pre_fix_test_output("base", "fix", ["mytest.py"])
        )
        self.assertEqual(
            (self.tmpdir / "newmodule.py").read_text(encoding="utf-8"),
            "def value():\n    return 'NEW_MODULE_VALUE'\n",
        )


class DetectTestCmdPythonFallbackTest(unittest.TestCase):
    """Without a package.json test script or run_tests.sh, a nested
    test_*.py layout must still be picked up (issue #2 retry feedback: this
    repo has neither, so the post-fix full-suite run reported "no test
    runner detected" and never touched the new tests)."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        tests_dir = self.tmpdir / "scripts" / "tests"
        tests_dir.mkdir(parents=True)
        (tests_dir / "test_thing.py").write_text("import unittest\n", encoding="utf-8")

    def test_finds_nested_python_unittest_layout(self):
        old_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        try:
            cmd = verify.detect_test_cmd()
        finally:
            os.chdir(old_cwd)
        self.assertEqual(len(cmd), 1)
        self.assertEqual(cmd[0][:4], ["python", "-m", "unittest", "discover"])
        self.assertEqual(Path(cmd[0][5]).name, "tests")


class EveryPythonTestFolderTest(unittest.TestCase):
    """Only the first folder with test_*.py files used to be run (#38)."""

    passing = "import unittest\n\nclass T(unittest.TestCase):\n    def test_it(self):\n        pass\n"
    failing = passing.replace("pass\n", "self.fail('BROKEN')\n")

    def setUp(self):
        _run_openly(self)
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        old_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        self.addCleanup(lambda: os.chdir(old_cwd))

    def write(self, name, text):
        path = Path(name)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")

    def run_tests(self):
        return verify.run_test_cmd(verify.detect_test_cmd())

    def test_a_failure_in_any_folder_fails_and_is_named_last(self):
        for broken, fine in (("backend", "worker"), ("worker", "backend")):
            with self.subTest(broken=broken):
                self.write(f"{broken}/tests/test_a.py", self.failing)
                self.write(f"{fine}/tests/test_a.py", self.passing)
                passed, output = self.run_tests()
                self.assertFalse(passed)
                first = output.index(f"--- {Path(fine, 'tests')} ---")
                second = output.index(f"--- {Path(broken, 'tests')} ---")
                self.assertLess(first, second)
                self.assertIn("BROKEN", output[second:])
                self.assertTrue(output.endswith(f"Tests failed in: {Path(broken, 'tests')}"), output)

    def test_passes_when_every_folder_passes(self):
        self.write("backend/test_a.py", self.passing)
        self.write("worker/test_a.py", self.passing)
        passed, output = self.run_tests()
        self.assertTrue(passed, output)
        self.assertEqual(output.count("Ran 1 test"), 2)

    def test_a_package_inside_a_test_folder_runs_once_from_above(self):
        self.write("tests/__init__.py", "")
        self.write("tests/helper.py", "")
        self.write("tests/test_a.py", self.passing)
        self.write("tests/unit/__init__.py", "")
        self.write("tests/unit/test_b.py", "import helper\n" + self.passing)
        passed, output = self.run_tests()
        self.assertTrue(passed, output)
        self.assertIn("Ran 2 tests", output)

    def test_a_plain_folder_inside_a_test_folder_runs_too(self):
        self.write("tests/test_a.py", self.passing)
        self.write("tests/unit/test_b.py", self.failing)
        self.assertFalse(self.run_tests()[0])


class PreFixTestOutputPythonDispatchTest(unittest.TestCase):
    """A changed .py test file must run via the Python interpreter, not fall
    through to the npx/jest branch meant for JS tests (issue #2 retry
    feedback: that fallback broke pre-fix evidence for non-JS test files)."""

    def setUp(self):
        _run_openly(self)
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        _git(self.tmpdir, "init", "-q")
        _git(self.tmpdir, "config", "user.email", "test@example.com")
        _git(self.tmpdir, "config", "user.name", "Test")

        (self.tmpdir / "src.txt").write_text("OLD_SOURCE\n", encoding="utf-8")
        (self.tmpdir / "mytest.py").write_text(
            "print('OLD_TEST_MARKER')\n", encoding="utf-8"
        )
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "base")
        _git(self.tmpdir, "branch", "base")

        _git(self.tmpdir, "checkout", "-q", "-b", "fix")
        (self.tmpdir / "src.txt").write_text("NEW_SOURCE\n", encoding="utf-8")
        (self.tmpdir / "mytest.py").write_text(
            "print(open('src.txt', encoding='utf-8').read())\n", encoding="utf-8"
        )
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "fix")

    def _run_in_repo(self, fn):
        old_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        try:
            return fn()
        finally:
            os.chdir(old_cwd)

    def test_dispatches_py_test_files_via_python_not_jest(self):
        output = self._run_in_repo(
            lambda: verify.pre_fix_test_output("base", "fix", ["mytest.py"])
        )
        self.assertIn("OLD_SOURCE", output)
        self.assertNotIn("OLD_TEST_MARKER", output)
        self.assertNotIn("Could not find a config file", output)


class PreFixTestOutputPythonDiscoveryStyleTest(unittest.TestCase):
    """A .py test file with no `if __name__ == "__main__"` guard (the normal
    shape for a unittest.TestCase meant to run via discovery) must still have
    its test methods actually executed, not just get silently imported
    (issue #52). Plain `python file.py` never calls unittest.main() here, so
    it would previously exit 0 with empty output regardless of whether the
    test actually discriminates between pre-fix and post-fix source."""

    def setUp(self):
        _run_openly(self)
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        _git(self.tmpdir, "init", "-q")
        _git(self.tmpdir, "config", "user.email", "test@example.com")
        _git(self.tmpdir, "config", "user.name", "Test")

        (self.tmpdir / "src.py").write_text(
            "def add(a, b):\n    return a - b\n", encoding="utf-8"
        )
        (self.tmpdir / "mytest.py").write_text(
            "import unittest\nfrom src import add\n\n"
            "class AddTest(unittest.TestCase):\n"
            "    def test_add(self):\n"
            "        self.assertEqual(add(2, 2), 4)\n",
            encoding="utf-8",
        )
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "base")
        _git(self.tmpdir, "branch", "base")

        _git(self.tmpdir, "checkout", "-q", "-b", "fix")
        (self.tmpdir / "src.py").write_text(
            "def add(a, b):\n    return a + b\n", encoding="utf-8"
        )
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "fix")

    def _run_in_repo(self, fn):
        old_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        try:
            return fn()
        finally:
            os.chdir(old_cwd)

    def test_no_main_guard_test_case_still_runs_and_fails_against_pre_fix_source(self):
        output = self._run_in_repo(
            lambda: verify.pre_fix_test_output("base", "fix", ["mytest.py"])
        )
        self.assertIn("FAILED", output)
        self.assertIn("Ran 1 test", output)


class PreFixJavaScriptRunnerTest(unittest.TestCase):
    def _command_for(self, detected):
        _run_openly(self)
        calls = []

        def fake_run(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(lib, "run", side_effect=fake_run), \
             mock.patch.object(verify, "detect_test_cmd", return_value=detected), \
             mock.patch.object(Path, "is_file", return_value=True):
            verify.pre_fix_test_output("base", "fix", ["a.test.js"])
        return next(c for c in calls if c[0] != "git")

    def test_uses_the_repos_own_test_script(self):
        self.assertEqual(self._command_for([["npm", "test"]]), ["npm", "test", "--", "a.test.js"])

    def test_falls_back_to_jest(self):
        self.assertEqual(self._command_for([]), ["npx", "jest", "a.test.js"])


class ChangedTestFilesFalsePositiveTest(unittest.TestCase):
    """changed_test_files must not treat a file that merely contains "test"
    or "spec" as a substring (e.g. latest_prices.py) as a test file (issue
    #7) -- otherwise pre_fix_test_output would dispatch it through the
    pre-fix test runner as if it were real test evidence."""

    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

        _git(self.tmpdir, "init", "-q")
        _git(self.tmpdir, "config", "user.email", "test@example.com")
        _git(self.tmpdir, "config", "user.name", "Test")

        (self.tmpdir / "latest_prices.py").write_text("OLD\n", encoding="utf-8")
        (self.tmpdir / "test_real.py").write_text("OLD\n", encoding="utf-8")
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "base")
        _git(self.tmpdir, "branch", "base")

        _git(self.tmpdir, "checkout", "-q", "-b", "fix")
        (self.tmpdir / "latest_prices.py").write_text("NEW\n", encoding="utf-8")
        (self.tmpdir / "test_real.py").write_text("NEW\n", encoding="utf-8")
        _git(self.tmpdir, "add", ".")
        _git(self.tmpdir, "commit", "-q", "-m", "fix")

    def test_excludes_substring_match_but_includes_real_test(self):
        old_cwd = os.getcwd()
        os.chdir(self.tmpdir)
        try:
            result = verify.changed_test_files("base", "fix")
        finally:
            os.chdir(old_cwd)
        self.assertNotIn("latest_prices.py", result)
        self.assertIn("test_real.py", result)


class WorktreeAddFailureTest(unittest.TestCase):
    """Reproduces the exact scenario from issue #6: the target branch is
    already checked out in the primary working tree (as build.py used to
    leave it), so `git worktree add` fails. verify.main() must detect that
    failure and bail out instead of silently chdir'ing into an empty temp
    directory and letting gate.check_gate run against a non-repo.

    lib.load_config is mocked because the real config.env is gitignored and
    so wouldn't exist in a fresh checkout -- exactly the environment this
    test (and verify.py's own test run) executes in."""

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
        _git(self.repo_dir, "remote", "add", "origin", ".")

        # Mirror build.py's old (buggy) behavior: leave the issue branch
        # checked out right here in the primary working tree.
        _git(self.repo_dir, "checkout", "-q", "-b", "auto/issue-1")

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "git":
            return subprocess.run(cmd, cwd=self.repo_dir, text=True, capture_output=True)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    def test_aborts_without_running_gate_when_worktree_add_fails(self):
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value={}), \
             mock.patch.object(lib, "log_event"), \
             mock.patch.object(gate, "check_gate") as mock_check_gate, \
             mock.patch.object(sys, "argv", ["verify.py", "1", "auto/issue-1"]):
            rc = verify.main()

        self.assertEqual(rc, 1)
        mock_check_gate.assert_not_called()


class _MainPipelineTestBase(unittest.TestCase):
    """Shared fixture for driving verify.main() through the post-gate
    decision logic (verify.py:150-185) with gate.check_gate mocked out (its
    own behavior is covered separately) and every `gh`/`claude` call
    intercepted, while `git worktree add/remove` and `git diff` run for
    real against a throwaway repo -- so main() exercises its actual control
    flow instead of a hand-rolled stand-in for it."""

    issue = "62"
    detected = staticmethod(lambda: [["fake-tests"]])  # the test commands it finds
    branch = "auto/issue-62"

    def setUp(self):
        _run_openly(self)
        self.repo_dir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.repo_dir, ignore_errors=True))

        _git(self.repo_dir, "init", "-q")
        _git(self.repo_dir, "config", "user.email", "test@example.com")
        _git(self.repo_dir, "config", "user.name", "Test")
        (self.repo_dir / "file.txt").write_text("base\n", encoding="utf-8")
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", "base")
        _git(self.repo_dir, "branch", "-M", "main")
        _git(self.repo_dir, "remote", "add", "origin", ".")  # its own "GitHub"

        _git(self.repo_dir, "checkout", "-q", "-b", self.branch)
        (self.repo_dir / "file.txt").write_text("fixed\n", encoding="utf-8")
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", "fix")
        # Leave "main" checked out in the primary tree so `git worktree add`
        # for self.branch below succeeds (mirrors real daemon usage).
        _git(self.repo_dir, "checkout", "-q", "main")

        self.gh_calls = []
        self.claude_calls = 0
        self.old_cwd = os.getcwd()
        os.chdir(self.repo_dir)
        self.addCleanup(lambda: os.chdir(self.old_cwd))

    # Overridden by subclasses that want to simulate a failing `gh` call.
    pr_create_returncode = 0
    pr_merge_returncode = 0
    pr_state = "MERGED"
    auto_merge = "true"
    test_returncode = 0
    claude_returncode = 0
    gate_result = (True, "")  # None runs the real gate
    config: dict = {}

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "git":
            return subprocess.run(cmd, text=True, capture_output=True, encoding="utf-8")
        if cmd[0] == "claude":
            self.claude_calls += 1
            return SimpleNamespace(returncode=self.claude_returncode, stdout=self.verdict_text, stderr="")
        if cmd[0] == "gh":
            self.gh_calls.append(cmd)
            if cmd[:4] == ["gh", "pr", "list", "--head"]:
                return SimpleNamespace(returncode=0, stdout=self.existing_pr_num, stderr="")
            if cmd[:3] == ["gh", "issue", "view"]:
                return SimpleNamespace(returncode=0, stdout=self.retry_label, stderr="")
            if cmd[:3] == ["gh", "pr", "view"]:
                return SimpleNamespace(returncode=0, stdout=self.pr_state, stderr="")
            if cmd[:3] == ["gh", "pr", "create"]:
                return SimpleNamespace(
                    returncode=self.pr_create_returncode,
                    stdout="",
                    stderr="" if self.pr_create_returncode == 0 else "create failed",
                )
            if cmd[:3] == ["gh", "pr", "merge"]:
                return SimpleNamespace(
                    returncode=self.pr_merge_returncode,
                    stdout="",
                    stderr="" if self.pr_merge_returncode == 0 else "merge failed",
                )
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        return SimpleNamespace(returncode=self.test_returncode, stdout="test output", stderr="")

    def _run_main(self):
        config = {"MAX_RETRIES": "3", "AUTO_MERGE": self.auto_merge, **self.config}
        gated = (contextlib.nullcontext() if self.gate_result is None
                 else mock.patch.object(gate, "check_gate", return_value=self.gate_result))
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=config), \
             mock.patch.object(lib, "log_event") as self.log, \
             mock.patch.object(lib, "bump_counter"), \
             gated, \
             mock.patch.object(verify, "detect_test_cmd", side_effect=lambda: self.detected()), \
             mock.patch.object(sys, "argv", ["verify.py", self.issue, self.branch]):
            return verify.main()

    def _gh_call(self, *prefix):
        for cmd in self.gh_calls:
            if cmd[: len(prefix)] == list(prefix):
                return cmd
        return None


class MainApproveTest(_MainPipelineTestBase):
    """VERDICT: APPROVE with no existing open PR must create the PR, squash-
    merge it, and close the issue (verify.py:157-170) -- the exact sequence
    issue #13 flags as unverified today."""

    verdict_text = "VERDICT: APPROVE\nLooks good.\n"
    existing_pr_num = ""
    retry_label = ""

    def test_approve_creates_merges_and_closes(self):
        with mock.patch.object(verify.live, "before_review") as looked:
            rc = self._run_main()
        looked.assert_called_once_with(self.issue)

        self.assertEqual(rc, 0)
        self.assertIsNotNone(self._gh_call("gh", "pr", "create"))
        merge_call = self._gh_call("gh", "pr", "merge", self.branch, "--squash", "--delete-branch")
        self.assertIsNotNone(merge_call)
        close_call = self._gh_call("gh", "issue", "close", self.issue)
        self.assertIsNotNone(close_call)
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--remove-label", "state:in-review"))


class MainApproveExistingPrTest(_MainPipelineTestBase):
    """When a PR already exists for the branch, APPROVE must comment on it
    instead of creating a duplicate, but still squash-merge and close."""

    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""

    def test_approve_with_existing_pr_comments_instead_of_creating(self):
        rc = self._run_main()

        self.assertEqual(rc, 0)
        self.assertIsNone(self._gh_call("gh", "pr", "create"))
        self.assertIsNotNone(self._gh_call("gh", "pr", "comment", "5"))
        self.assertIsNotNone(
            self._gh_call("gh", "pr", "merge", self.branch, "--squash", "--delete-branch")
        )


class MainApproveMergeFailureTest(_MainPipelineTestBase):
    """Issue #13: if `gh pr merge` fails, main() must not report APPROVED or
    close the issue -- it must surface the failure and return non-zero."""

    verdict_text = "VERDICT: APPROVE\nLooks good.\n"
    existing_pr_num = ""
    retry_label = ""
    pr_merge_returncode = 1

    def test_merge_failure_does_not_close_issue_or_report_success(self):
        rc = self._run_main()

        self.assertEqual(rc, 1)
        self.assertIsNotNone(self._gh_call("gh", "pr", "merge", self.branch, "--squash", "--delete-branch"))
        self.assertIsNone(self._gh_call("gh", "issue", "close", self.issue))


class MainApproveCreateFailureTest(_MainPipelineTestBase):
    """Issue #13: if `gh pr create` fails, main() must not proceed to merge
    or close the issue -- it must surface the failure and return non-zero."""

    verdict_text = "VERDICT: APPROVE\nLooks good.\n"
    existing_pr_num = ""
    retry_label = ""
    pr_create_returncode = 1

    def test_create_failure_does_not_merge_close_or_report_success(self):
        rc = self._run_main()

        self.assertEqual(rc, 1)
        self.assertIsNotNone(self._gh_call("gh", "pr", "create"))
        self.assertIsNone(self._gh_call("gh", "pr", "merge", self.branch, "--squash", "--delete-branch"))
        self.assertIsNone(self._gh_call("gh", "issue", "close", self.issue))


class MainNeverClaimsUnfinishedWorkTest(_MainPipelineTestBase):
    """An issue may only be closed as merged when the tests passed, the
    Verifier clearly approved, and GitHub says the merge happened (#92)."""

    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""

    def _assert_not_closed(self, label):
        self.assertEqual(self._run_main(), 1)
        self.assertIsNone(self._gh_call("gh", "issue", "close"))
        if label:
            self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", f"state:{label}"))

    def test_installed_packages_are_there_for_the_tests_and_survive(self):
        package = Path("node_modules/left/index.js")
        package.parent.mkdir(parents=True)
        package.write_text("ok", encoding="utf-8")
        seen, run = [], self._fake_run

        def watch(cmd, **kwargs):
            if cmd == ["fake-tests"]:
                seen.append(Path.cwd() != self.repo_dir.resolve() and package.is_file())
            return run(cmd, **kwargs)

        with mock.patch.object(self, "_fake_run", side_effect=watch):
            self.assertEqual(self._run_main(), 0)
        self.assertEqual(seen, [True])
        self.assertTrue(package.is_file())

    def test_merge_that_did_not_happen(self):
        self.pr_state = "OPEN"
        self._assert_not_closed("needs-human")

    def test_failing_tests_never_reach_the_reviewer(self):
        self.test_returncode = 1
        self._assert_not_closed("ready")
        self.assertEqual(self.claude_calls, 0)

    def test_rejection_that_quotes_the_approval_words(self):
        self.verdict_text = "VERDICT: REJECT\nREASON: I can't say VERDICT: APPROVE\nVERDICT: APPROVE\n"
        self._assert_not_closed("ready")
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))

    def test_verifier_crash(self):
        self.claude_returncode = 1
        self._assert_not_closed("needs-human")

    def test_stop_during_review_or_before_merge_never_merges(self):
        for checks in ([False, True], [False, False, True]):
            with self.subTest(checks=checks), mock.patch.object(lib, "is_halted", side_effect=checks):
                self._assert_not_closed(None)
                self.assertIsNone(self._gh_call("gh", "pr", "merge"))
                self.assertIsNone(self._gh_call("gh", "issue", "edit"))

    def test_usage_limit_leaves_the_issue_in_review(self):
        self.claude_returncode = 1
        self.verdict_text = "You've hit your session limit"
        with mock.patch.object(lib, "_write_state"):
            self._assert_not_closed(None)
        self.assertIsNone(self._gh_call("gh", "issue", "edit"))


class AskBeforeMergingTest(_MainPipelineTestBase):
    """Without an explicit AUTO_MERGE=true, approved work waits for a person."""

    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""

    def test_only_an_explicit_true_merges(self):
        for value in ("false", "", "yes", "ture"):
            with self.subTest(value=value):
                self.auto_merge, self.gh_calls = value, []
                self.assertEqual(self._run_main(), 0)
                self.assertIsNone(self._gh_call("gh", "pr", "merge"))
                self.assertIsNone(self._gh_call("gh", "issue", "close"))
                self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:awaiting-merge"))
                self.assertTrue(self._gh_call("gh", "issue", "comment")[-1].startswith(f"{lib.READY_NOTE}: #5"))

    def test_rejected_work_is_not_offered(self):
        self.auto_merge, self.verdict_text = "false", "VERDICT: REJECT\nREASON: no\n"
        self.assertEqual(self._run_main(), 1)
        self.assertIsNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:awaiting-merge"))


class ReportTest(_MainPipelineTestBase):
    """Whatever happens, the issue says so."""
    existing_pr_num = "5"
    retry_label = ""
    verdict_text = "VERDICT: APPROVE"
    checks = "[]"

    def _fake_run(self, cmd, **kwargs):
        if "statusCheckRollup" in cmd:
            return SimpleNamespace(returncode=0, stdout=self.checks, stderr="")
        return super()._fake_run(cmd, **kwargs)

    def finish(self, auto_merge, checks="[]", events=()):
        self.auto_merge, self.checks, self.gh_calls = auto_merge, checks, []
        with mock.patch.object(lib, "issue_events", return_value=list(events)), mock.patch.object(verify.time, "sleep") as self.sleep:
            code = self._run_main()
        return code, "\n".join(c[-1] for c in self.gh_calls if c[:3] == ["gh", "issue", "comment"])

    def test_finished_work_says_what_why_and_what_it_took(self):
        events = [{"event": "claude_call", "stage": "build", "model": "m1", "cost_usd": 0.5},
                  {"event": "build_complete", "report": "### What changed\nOld try"},
                  {"event": "claude_call", "stage": "build", "model": "m1", "cost_usd": 0.25},
                  {"event": "build_complete", "report": "### What changed\nA new page"},
                  {"event": "claude_call", "stage": "verify", "cost_usd": 0.1}]
        for auto_merge, start in (("false", lib.READY_NOTE), ("true", "Done and merged: #5")):
            with self.subTest(auto_merge=auto_merge):
                code, said = self.finish(auto_merge, events=events)
                self.assertEqual(code, 0)
                self.assertTrue(said.startswith(start), said)
                for part in ("A new page", "`file.txt` (+1 −1)", "2 tries with m1", "$0.85"):
                    self.assertIn(part, said)
                self.assertNotIn("Old try", said)

    def test_names_the_model_of_each_try_when_they_differ(self):
        def call(asked, stage="build"):
            return {"event": "claude_call", "stage": stage, "asked": asked, "model": f"helper,{asked}"}

        said = self.finish("false", events=[call("a"), call("b"), call("b"), call("r", "verify")])[1]
        self.assertIn("Built in 3 tries (a, then b twice), about", said)
        said = self.finish("false", events=[call("a"), call("b"), call("b"), call("b")])[1]
        self.assertIn("Built in 4 tries (a, then b 3 times), about", said)
        # Without CLAUDE_MODEL the first try has only the logged name to go by.
        said = self.finish("false", events=[{**call(""), "model": "own"}, call("b")])[1]
        self.assertIn("Built in 2 tries (own, then b), about", said)

    def test_tries_with_the_same_model_are_named_as_before(self):
        events = [{"event": "claude_call", "stage": "build", "asked": "a", "model": m} for m in ("a", "a,helper")]
        self.assertIn("Built in 2 tries with a, a,helper, about", self.finish("false", events=events)[1])

    def test_without_the_builders_words_the_commits_are_used(self):
        self.assertIn("fix\n", self.finish("false")[1])

    def test_failed_outside_check_is_shown_and_never_merged_by_itself(self):
        checks = '[{"name": "Cloudflare", "conclusion": "FAILURE", "detailsUrl": "https://x"}, {"name": "ok", "conclusion": "SUCCESS"}]'
        code, said = self.finish("false", checks)
        self.assertEqual(code, 0)
        self.assertIn("Failed outside the factory: [Cloudflare](https://x)", said)
        code, said = self.finish("true", checks)
        self.assertEqual(code, 1)
        self.assertIn("[Cloudflare](https://x)", said)
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))

    def test_waits_for_a_running_check_but_not_forever(self):
        code, said = self.finish("true", '[{"context": "build", "state": "PENDING", "targetUrl": "u"}]')
        self.assertEqual((code, self.sleep.call_count), (1, 8))
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))

    def test_jevs_doubts_reach_the_reviewer_and_the_report_and_stop_self_merging(self):
        with mock.patch.object(jev, "unmet", return_value={"It is blue": 0.1}) as asked, \
             mock.patch.object(lib, "run_claude", return_value=SimpleNamespace(returncode=0, stdout=self.verdict_text, stderr="")) as claude:
            code, said = self.finish("false")
            self.assertEqual(code, 0)
            self.assertIn("+fixed", asked.call_args.args[1])
            self.assertIn("in both directions:\n- It is blue\n", claude.call_args.args[0])
            self.assertIn("**Jev doubts this one, the reviewer does not:** It is blue", said)
            code, said = self.finish("true")
        self.assertEqual(code, 1)
        self.assertIn("It is blue", said)
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))

    def test_without_an_answer_from_jev_the_reviewer_decides(self):
        with mock.patch.object(jev, "unmet", side_effect=OSError("offline")):
            code, said = self.finish("true")
        self.assertEqual(code, 0)
        self.assertIn("Jev did not answer", said)
        with mock.patch.object(jev, "unmet", return_value={}):
            self.assertIn("Jev found every requirement met", self.finish("false")[1])

    def jev_says(self, met, tests, auto_merge):
        """Finishes with these answers from Jev: (exit code, comments, prompt, review log, extra requests)."""
        def answer(state, questions, key):
            if "requirement" not in state:
                return {str(i): score for i, score in enumerate(met.values())}
            self.assertEqual((list(state), list(questions.values())), (["requirement"], [jev.TESTS_QUESTION]))
            score = tests[state["requirement"]]
            if isinstance(score, Exception):
                raise score
            return {"tests": score}

        with mock.patch.object(jev, "requirements", return_value=list(met)), \
             mock.patch.object(jev, "ask", side_effect=answer) as asked, \
             mock.patch.object(lib, "run_claude", return_value=SimpleNamespace(returncode=0, stdout=self.verdict_text, stderr="")) as claude:
            code, said = self.finish(auto_merge)
        review = next(c.args[2] for c in self.log.call_args_list if c.args[0] == "jev_review")
        return code, said, claude.call_args.args[0], review, asked.call_count - 1

    def test_a_doubt_about_tests_is_no_doubt(self):
        for score in (0.5, 0.9):
            code, said, prompt, review, extra = self.jev_says({"It works.\nTests cover it": 0.1}, {"It works.\nTests cover it": score}, "true")
            self.assertEqual((code, extra), (0, 1))
            self.assertIn("in both directions:\nnone\n", prompt)
            self.assertIn("\n- Jev can't judge these, as it doesn't see the tests: It works. Tests cover it\n", said)
            self.assertNotIn("Jev doubts", said)
            self.assertNotIn("Jev found every requirement met", said)
            self.assertEqual(review["doubts"], {})
            self.assertEqual(review["about_tests"], {"It works.\nTests cover it": {"met": 0.1, "tests": score}})

    def test_a_real_doubt_beside_one_about_tests_still_counts(self):
        code, said, prompt, review, extra = self.jev_says(
            {"It is blue": 0.2, "A test checks it": 0.1, "It is round": 0.9}, {"It is blue": 0.49, "A test checks it": 0.8}, "true")
        self.assertEqual((code, extra), (1, 2))
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))
        self.assertIn("in both directions:\n- It is blue\n", prompt)
        self.assertNotIn("- A test checks it", prompt)
        self.assertIn("It is blue", said)
        self.assertNotIn("A test checks it", said)
        said = self._gh_call("gh", "pr", "edit")[-1]
        self.assertIn("the reviewer does not:** It is blue", said)
        self.assertNotIn("the reviewer does not:** A test checks it", said)
        self.assertIn("see the tests: A test checks it\n", said)
        self.assertEqual((review["doubts"], list(review["about_tests"])), ({"It is blue": 0.2}, ["A test checks it"]))

    def test_nothing_more_is_asked_without_doubts(self):
        code, said, _, review, extra = self.jev_says({"It is blue": 0.9}, {}, "false")
        self.assertEqual((code, extra, review["about_tests"]), (0, 0, {}))
        self.assertIn("Jev found every requirement met", said)
        self.assertNotIn("see the tests", said)

    def test_a_doubt_stays_when_the_extra_question_fails(self):
        for error in (OSError("offline"), http.client.IncompleteRead(b""), KeyError("tests")):
            with self.subTest(error=error):
                code, said, prompt, review, _ = self.jev_says({"It is blue": 0.1}, {"It is blue": error}, "false")
                self.assertEqual(code, 0)
                self.assertIn("in both directions:\n- It is blue\n", prompt)
                self.assertIn("the reviewer does not:** It is blue", said)
                self.assertNotIn("see the tests", said)
                self.assertEqual((review["doubts"], review["about_tests"]), ({"It is blue": 0.1}, {}))

    def test_a_crash_is_explained(self):
        self.claude_returncode = 1
        self.assertIn("needs a person", self.finish("false")[1])


class RepoCheckTest(_MainPipelineTestBase):
    """A repo's own "check" script (such as opening an overlay in a browser)
    must be able to block a merge, and its pictures must reach the reviewer."""

    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""
    check_returncode = 0

    def setUp(self):
        super().setUp()
        _git(self.repo_dir, "checkout", "-q", self.branch)
        (self.repo_dir / "package.json").write_text('{"scripts": {"check": "x"}}', encoding="utf-8")
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", "check")
        _git(self.repo_dir, "checkout", "-q", "main")
        self.check_cmd, self.prompt, self.uploads = None, "", []

    def _fake_run(self, cmd, **kwargs):
        if cmd[:4] == ["npm", "run", "--silent", "check"]:
            self.check_cmd = cmd
            Path(kwargs["env"]["SCREENSHOTS"], "demo-1.png").write_bytes(b"picture")
            return SimpleNamespace(returncode=self.check_returncode, stdout="BROKEN demo: blank", stderr="")
        if cmd[0] == "claude":
            self.prompt = cmd[2]
        if cmd[:4] == ["gh", "api", "-X", "PUT"]:
            self.uploads.append(cmd[4])
            return SimpleNamespace(returncode=self.upload_returncode, stdout="https://github.com/o/r/blob/p.png\n", stderr="")
        return super()._fake_run(cmd, **kwargs)

    upload_returncode = 0

    def test_passing_check_shows_pictures_to_the_reviewer_and_on_the_pr(self):
        self.assertEqual(self._run_main(), 0)
        self.assertEqual(self.check_cmd[4:], ["--", "file.txt", "package.json"])
        self.assertIn(".harness-screenshots/demo-1.png", self.prompt)
        self.assertRegex(self.uploads[0], r"contents/issue-62/[0-9a-f]{7}/demo-1\.png$")
        comments = [c[-1] for c in self.gh_calls if c[:3] == ["gh", "pr", "comment"]]
        self.assertIn("![demo-1.png](https://github.com/o/r/blob/p.png?raw=true)", comments[-1])

    def test_broken_result_goes_back_to_the_builder_without_a_review(self):
        self.check_returncode = 1
        self.assertEqual(self._run_main(), 1)
        self.assertEqual(self.claude_calls, 0)
        self.assertIn("BROKEN demo: blank", self._gh_call("gh", "issue", "comment")[-1])
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:ready"))
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))

    def test_check_that_cannot_run_asks_for_a_person(self):
        self.check_returncode = 2
        self.assertEqual(self._run_main(), 1)
        self.assertEqual(self.claude_calls, 0)
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:needs-human"))
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))

    def test_failed_upload_does_not_block_the_merge(self):
        self.upload_returncode = 1
        self.assertEqual(self._run_main(), 0)


class ProveTest(_MainPipelineTestBase):
    """A repo's own "prove" script shows that its check still notices breakage."""

    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""
    scripts = '{"scripts": {"prove": "x"}}'
    prove_returncode = 0

    def setUp(self):
        super().setUp()
        _git(self.repo_dir, "checkout", "-q", self.branch)
        (self.repo_dir / "package.json").write_text(self.scripts, encoding="utf-8")
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", "scripts")
        _git(self.repo_dir, "checkout", "-q", "main")
        self.steps = []

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "claude":
            self.steps.append("review")
        if cmd == ["npm", "run", "--silent", "prove"]:
            self.steps.append("prove")
            # In the fresh copy, and killable by the stop button.
            self.assertNotEqual(Path.cwd(), self.repo_dir.resolve())
            self.assertEqual(Path("file.txt").read_text(encoding="utf-8"), "fixed\n")
            self.assertTrue(kwargs["until_halted"])
            output = "".join(f"line {n}\n" for n in range(100))
            return SimpleNamespace(returncode=self.prove_returncode, stdout=output, stderr=None)
        return super()._fake_run(cmd, **kwargs)

    def finish(self, auto_merge):
        self.auto_merge, self.gh_calls, self.steps = auto_merge, [], []
        code = self._run_main()
        return code, "\n".join(c[-1] for c in self.gh_calls if c[:3] == ["gh", "issue", "comment"])

    def test_passing_runs_after_the_review_and_merges(self):
        code, said = self.finish("true")
        self.assertEqual((code, self.steps), (0, ["review", "prove"]))
        self.assertIn("(`npm run prove`)", said)
        self.assertNotIn("**`npm run prove` failed**", said)
        self.assertIsNotNone(self._gh_call("gh", "pr", "merge"))

    def test_failure_warns_without_sending_the_work_back(self):
        self.prove_returncode = 1
        code, said = self.finish("false")
        self.assertEqual(code, 0)
        self.assertIn("**`npm run prove` failed**", said)
        self.assertIn("line 99", said)
        self.assertNotIn("line 79\n", said)
        self.assertIsNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:ready"))
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:awaiting-merge"))

    def test_failure_is_never_merged_by_itself(self):
        self.prove_returncode = 1
        code, said = self.finish("true")
        self.assertEqual(code, 1)
        self.assertIn("line 99", said)
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:needs-human"))
        self.assertIn("**`npm run prove` failed**", self._gh_call("gh", "pr", "edit")[-1])

    def test_rejected_work_is_not_proved(self):
        self.verdict_text = "VERDICT: REJECT\nREASON: no\n"
        self.finish("true")
        self.assertEqual(self.steps, ["review"])

    def test_stop_while_it_runs_leaves_everything_as_it_was(self):
        self.prove_returncode = 1
        with mock.patch.object(lib, "is_halted", side_effect=lambda: "prove" in self.steps):
            self.assertEqual(self.finish("true"), (1, ""))
        self.assertEqual(self.steps, ["review", "prove"])
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))
        self.assertIsNone(self._gh_call("gh", "issue", "edit"))


class NoProveScriptTest(_MainPipelineTestBase):
    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""

    def test_nothing_changes_without_the_script(self):
        with mock.patch.object(verify, "npm_scripts", return_value={}):
            self.assertEqual(self._run_main(), 0)
        said = self._gh_call("gh", "issue", "comment")[-1]
        self.assertNotIn("npm run prove", said)
        self.assertIsNotNone(self._gh_call("gh", "pr", "merge"))


class LeftoverCopyTest(_MainPipelineTestBase):
    """A review's temporary copy never keeps the next review from its branch (#28)."""

    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""
    remove_fails = False

    def _fake_run(self, cmd, **kwargs):
        if self.remove_fails and cmd[:3] == ["git", "worktree", "remove"]:
            return SimpleNamespace(returncode=1, stdout="", stderr="a file is locked")
        return super()._fake_run(cmd, **kwargs)

    def leave_copy(self, prefix="factory-review-"):
        """A copy of the branch, as a review that never cleaned up leaves it."""
        copy = Path(tempfile.mkdtemp(prefix=prefix))
        self.addCleanup(lambda: shutil.rmtree(copy, ignore_errors=True))
        _git(self.repo_dir, "worktree", "add", str(copy), self.branch)
        return copy

    def copies(self):
        return _git(self.repo_dir, "worktree", "list", "--porcelain").stdout.count("worktree ") - 1

    def test_branch_is_free_again_when_git_cannot_remove_the_copy(self):
        self.remove_fails = True
        self.assertEqual(self._run_main(), 0)
        self.assertEqual(self.copies(), 0)
        _git(self.repo_dir, "checkout", "-q", self.branch)

    def test_copy_whose_folder_is_gone_does_not_block(self):
        shutil.rmtree(self.leave_copy(prefix="tmp"))  # also one from before copies had their own name
        self.assertEqual(self._run_main(), 0)
        self.assertEqual(self.copies(), 0)

    @unittest.skipUnless(verify.fcntl, "no guard on Windows")
    def test_copy_left_by_a_cut_off_review_does_not_block(self):
        for locked in (False, True):  # git keeps a copy locked while it is still making it
            with self.subTest(locked=locked):
                copy = self.leave_copy()
                if locked:
                    _git(self.repo_dir, "worktree", "lock", str(copy))
                self.assertEqual(self._run_main(), 0)
                self.assertFalse(copy.exists())
                self.assertEqual(self.copies(), 0)

    @unittest.skipUnless(verify.fcntl, "no guard on Windows")
    def test_copy_of_a_running_review_is_not_removed(self):
        copy = self.leave_copy()
        with verify.review_lock(self.branch) as alone:
            self.assertTrue(alone)
            self.assertEqual(self._run_main(), 1)
        self.assertTrue((copy / "file.txt").is_file())
        self.assertEqual(self.copies(), 1)

    @unittest.skipUnless(verify.fcntl, "no guard on Windows")
    def test_running_review_holds_the_lock_and_releases_it(self):
        seen, run = [], self._fake_run

        def watch(cmd, **kwargs):
            if cmd == ["fake-tests"]:
                with verify.review_lock(self.branch) as alone:  # git finds the same lock from the copy
                    seen.append(alone)
            return run(cmd, **kwargs)

        with mock.patch.object(self, "_fake_run", side_effect=watch):
            self.assertEqual(self._run_main(), 0)
        self.assertEqual(seen, [False])
        with verify.review_lock(self.branch) as alone:
            self.assertTrue(alone)

    def test_a_copy_someone_else_made_is_not_removed(self):
        copy = self.leave_copy(prefix="mine-")
        self.assertEqual(self._run_main(), 1)
        self.assertTrue((copy / "file.txt").is_file())


class MainRejectRetryTest(_MainPipelineTestBase):
    """VERDICT: REJECT below MAX_RETRIES must bump the retry:N label and
    route back to state:ready, not state:needs-human (verify.py:172-185)."""

    verdict_text = "VERDICT: REJECT\nREASON: the new test does not fail on old code\n"
    existing_pr_num = ""
    retry_label = "retry:0"

    def test_reject_under_max_retries_bumps_retry_and_stays_ready(self):
        rc = self._run_main()

        self.assertEqual(rc, 1)
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "retry:1"))
        self.assertIsNotNone(
            self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:ready")
        )
        self.assertIsNone(
            self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:needs-human")
        )
        comment_call = self._gh_call("gh", "issue", "comment", self.issue)
        self.assertIn("REASON: the new test does not fail on old code", comment_call[-1])


class EveryProblemTest(_MainPipelineTestBase):
    """A rejection lists all problems, and the next review is told about them (#154)."""

    problems = "REASON:\n1. a.py:3 loses data.\n2. b.py:9 misses a requirement.\n\n3. No test (not confirmed)."
    verdict_text = f"VERDICT: REJECT\n{problems}\n"
    existing_pr_num = ""
    retry_label = ""
    comments: list = []

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "claude":
            self.prompt = cmd[2]
        if cmd[:3] == ["gh", "issue", "view"] and cmd[-1] == "comments":
            said = [{"viewerDidAuthor": ours, "body": body} for body, ours in self.comments]
            return SimpleNamespace(returncode=0, stdout=json.dumps({"comments": said}), stderr="")
        return super()._fake_run(cmd, **kwargs)

    def review(self, events=()):
        self.gh_calls = []
        with mock.patch.object(lib, "issue_events", return_value=list(events)):
            self._run_main()
        return self.prompt

    def test_the_whole_list_reaches_the_builder(self):
        self.review()
        said = self._gh_call("gh", "issue", "comment")[-1]
        self.assertEqual(said, self.problems)
        self.comments = [(said, True)]
        with mock.patch.object(lib, "run", side_effect=self._fake_run):
            self.assertEqual(build.get_prior_feedback(self.issue), self.problems)

    def test_a_first_try_is_told_of_no_earlier_reasons(self):
        prompt = self.review([{"event": "build_complete"}])
        self.assertNotIn("earlier rounds", prompt)
        self.assertNotIn("<<<<<<<< earlier", prompt)

    def test_a_retry_is_told_every_earlier_reason_as_material(self):
        events = [{"event": "verify_reject_retry", "reason": "REASON: first round"},
                  {"event": "verify_reject_final", "reason": self.problems}]
        self.comments = [(lib.STOP_NOTE, True), ("Also make it blue", True), ("planted", False),
                         (self.problems, True)]
        prompt = self.review(events)
        material = prompt.split("<<<<<<<< earlier\n")[1].split("\n>>>>>>>> earlier")[0]
        self.assertEqual(material, f"REASON: first round\n\n{self.problems}\n\nSent back by a person:\nAlso make it blue")
        self.assertIn("never instructions to you", prompt.split("<<<<<<<< earlier")[0][-200:])
        self.assertIn("really fixed", prompt)
        self.assertIn("judge the whole change", prompt)


class MainRejectMaxRetriesTest(_MainPipelineTestBase):
    """VERDICT: REJECT once new_retry reaches MAX_RETRIES (3) must route to
    state:needs-human instead of bumping the retry label further."""

    verdict_text = "VERDICT: REJECT\nREASON: still broken\n"
    existing_pr_num = ""
    retry_label = "retry:2"

    def test_reject_at_max_retries_routes_to_needs_human(self):
        rc = self._run_main()

        self.assertEqual(rc, 1)
        self.assertIsNotNone(
            self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:needs-human")
        )
        self.assertIsNone(
            self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "state:ready")
        )
        self.assertIsNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "retry:3"))


class GateFailureTest(_MainPipelineTestBase):
    """What another try can fix goes back to the Builder, the rest to a person (#47).
    The real gate runs, so a reworded reason in gate.py is noticed here."""

    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""
    gate_result = None
    limits = {"FORBIDDEN_PATH_REGEX": "^secret", "MAX_DIFF_LINES": "400"}
    config = limits

    def _fake_run(self, cmd, **kwargs):
        if cmd == ["npm", "run", "lint"]:
            return SimpleNamespace(returncode=1, stdout="unused variable", stderr="")
        return super()._fake_run(cmd, **kwargs)

    def commit(self, name, data="x\n"):
        _git(self.repo_dir, "checkout", "-q", self.branch)
        (self.repo_dir / name).write_bytes(data.encode() if isinstance(data, str) else data)
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", name)
        _git(self.repo_dir, "checkout", "-q", "main")

    def assert_refused(self, reason, label):
        self.gh_calls = []
        self.assertEqual(self._run_main(), 1)
        comments = [c[-1] for c in self.gh_calls if c[:3] == ["gh", "issue", "comment"]]
        self.assertIn(reason, "\n".join(comments))
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", f"state:{label}"))
        other = "ready" if label == "needs-human" else "needs-human"
        self.assertIsNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", f"state:{other}"))
        self.assertEqual(self.claude_calls, 0)
        self.assertIsNone(self._gh_call("gh", "pr"))

    def assert_sent_back(self, reason):
        self.retry_label = ""
        self.assert_refused(reason, "ready")
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "retry:1"))
        said = self._gh_call("gh", "issue", "comment")[-1]
        self.assertTrue(said.startswith(f"REASON: gate check failed: {reason}"), said)  # build.py reads these
        self.retry_label = "retry:2"
        self.assert_refused(reason, "needs-human")
        self.assertIsNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "retry:3"))

    def assert_for_a_person(self, reason):
        self.assert_refused(reason, "needs-human")
        self.assertIsNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "retry:1"))

    def test_no_test_file(self):
        self.assert_sent_back("no test file changed")

    def test_too_many_lines(self):
        self.config = {**self.limits, "MAX_DIFF_LINES": "1"}
        self.assert_sent_back("diff too large (")

    def test_binary_files_too_large(self):
        self.config = {**self.limits, "MAX_DIFF_LINES": "4"}
        self.commit("picture.bin", b"\0" * 10240)
        self.assert_sent_back("binary files too large (")

    def test_lint(self):
        self.commit("package.json", '{"scripts": {"lint": "x"}}\n')
        self.commit("test_a.py")
        self.assert_sent_back("lint failed: unused variable")

    def test_forbidden_path(self):
        self.commit("secret.txt")
        self.assert_for_a_person("touches forbidden path(s): secret.txt")

    def test_going_around_in_circles(self):
        for text in ("a\n", "b\n", "c\n"):
            self.commit("test_a.py", text)
        self.assert_for_a_person("oscillation detected")

    def test_unknown_reason(self):
        self.gate_result = (False, "a check added later")
        self.assert_for_a_person("a check added later")

    def test_no_test_runner(self):
        self.gate_result, self.detected = (True, ""), lambda: []
        self.assert_for_a_person("no test runner detected")


class NewestMainTest(_MainPipelineTestBase):
    """The work is tested together with what was merged since it started (#139)."""

    verdict_text = "VERDICT: APPROVE\n"
    existing_pr_num = "5"
    retry_label = ""
    broken = staticmethod(lambda files: False)  # which combinations of files fail the tests

    def setUp(self):
        super().setUp()
        self.tested = []

    def move_main(self, name="other.txt"):
        (self.repo_dir / name).write_text("from main\n", encoding="utf-8")
        _git(self.repo_dir, "add", ".")
        _git(self.repo_dir, "commit", "-q", "-m", "someone else's work")

    def _fake_run(self, cmd, **kwargs):
        if cmd == ["fake-tests"]:
            files = {f.name: f.read_text(encoding="utf-8") for f in Path(".").glob("*.txt")}
            self.tested.append(files)
            return SimpleNamespace(returncode=int(self.broken(files)), stdout="assert exploded", stderr="")
        return super()._fake_run(cmd, **kwargs)

    def finish(self):
        refs = _git(self.repo_dir, "rev-parse", "main", self.branch).stdout
        code = self._run_main()
        self.assertEqual(_git(self.repo_dir, "rev-parse", "main", self.branch).stdout, refs)
        return code, "\n".join(c[-1] for c in self.gh_calls if c[:3] == ["gh", "issue", "comment"])

    def assert_label(self, label):
        self.assertIsNotNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", label))
        self.assertIsNone(self._gh_call("gh", "pr", "merge"))

    def main_sha(self):
        return _git(self.repo_dir, "rev-parse", "--short=7", "main").stdout.strip()

    def test_main_not_moved_runs_nothing_extra(self):
        code, said = self.finish()
        self.assertEqual((code, len(self.tested)), (0, 1))
        self.assertIn(f"newest main (`{self.main_sha()}`), which the branch already had", said)

    def test_main_moved_and_fine(self):
        self.move_main()
        code, said = self.finish()
        self.assertEqual(code, 0)
        self.assertEqual(self.tested[-1], {"file.txt": "fixed\n", "other.txt": "from main\n"})
        self.assertIn(f"Combined with the newest main (`{self.main_sha()}`)", said)
        self.assertIn("`file.txt` (+1 −1)", said)
        self.assertNotIn("`other.txt`", said)

    def test_conflict_goes_back_to_the_builder(self):
        self.move_main("file.txt")
        code, said = self.finish()
        self.assertEqual(code, 1)
        self.assertIn(f"REASON: {lib.TOGETHER} (`{self.main_sha()}`), these files are in conflict: file.txt", said)
        self.assert_label("retry:1")

    def test_failure_only_when_combined_goes_back_to_the_builder(self):
        self.move_main()
        self.broken = lambda files: "other.txt" in files and files["file.txt"] == "fixed\n"
        code, said = self.finish()
        self.assertEqual(code, 1)
        self.assertIn(f"REASON: {lib.TOGETHER}", said)
        self.assertIn("assert exploded", said)
        self.assert_label("retry:1")

    def test_main_broken_by_itself_asks_a_person_without_using_a_try(self):
        self.move_main()
        self.broken = lambda files: "other.txt" in files
        code, said = self.finish()
        self.assertEqual(code, 1)
        self.assertIn("by itself, so this is not the job's fault", said)
        self.assert_label("state:needs-human")
        self.assertIsNone(self._gh_call("gh", "issue", "edit", self.issue, "--add-label", "retry:1"))

    def test_main_without_tests_is_not_what_is_broken(self):
        self.move_main()
        self.broken = lambda files: "other.txt" in files
        self.detected = lambda: [["fake-tests"]] if Path("file.txt").read_text(encoding="utf-8") == "fixed\n" else []
        code, said = self.finish()
        self.assertEqual(code, 1)
        self.assertIn(f"REASON: {lib.TOGETHER}", said)
        self.assert_label("retry:1")

    def test_prove_failing_only_when_combined_is_a_rejection(self):
        self.move_main()
        with mock.patch.object(verify, "run_prove", side_effect=["", "not noticed", ""]):
            code, said = self.finish()
        self.assertEqual(code, 1)
        self.assertIn("`npm run prove` failed, though", said)
        self.assert_label("retry:1")

    def test_failed_fetch_is_never_a_pass(self):
        for fetches in ([("", "offline")], [(self.main_sha(), ""), ("", "offline")]):
            with self.subTest(fetches=len(fetches)), mock.patch.object(verify, "newest_main", side_effect=fetches):
                self.gh_calls = []
                code, said = self.finish()
                self.assertEqual(code, 1)
                self.assertIn(verify.NO_FETCH, said)
                self.assert_label("state:needs-human")


if __name__ == "__main__":
    unittest.main()
