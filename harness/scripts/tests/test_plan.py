#!/usr/bin/env python3
"""The Builder's plan is shown while it works (#162)."""
from __future__ import annotations

import io
import json
import subprocess
import sys
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import build  # noqa: E402
import lessons  # noqa: E402
import lib  # noqa: E402
import page  # noqa: E402
import plan  # noqa: E402
import stats  # noqa: E402
import verify  # noqa: E402
from test_build import CONFIG, BuildLeavesMainCheckedOutTest, _git  # noqa: E402

PLAN = "I will fix the widget.\nFiles: `file.txt`, other.py (new)\n\nUnclear: which widget, @someone?"


class PlanDuringABuildTest(unittest.TestCase):
    setUp = BuildLeavesMainCheckedOutTest.setUp
    plan_text = PLAN
    gh_fails = False

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "claude":
            self.calls += 1
            self.prompt = cmd[2]
            if self.plan_text is not None:
                (self.repo_dir / plan.FILE).write_text(self.plan_text, encoding="utf-8")
                kwargs["on_tick"]()
                kwargs["on_tick"]()
            self.posted_while_working = list(self.comments)
            _git(self.repo_dir, "add", ".")  # a careless Builder
            (self.repo_dir / "file.txt").write_text("fixed\n", encoding="utf-8")
            _git(self.repo_dir, "commit", "-q", "-am", "builder commit")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:3] == ["gh", "issue", "comment"]:
            self.comments.append(cmd[-1])
            return SimpleNamespace(returncode=int(self.gh_fails), stdout="", stderr="offline")
        return BuildLeavesMainCheckedOutTest._fake_run(self, cmd, **kwargs)

    def build(self, events=()):
        self.calls, self.comments = 0, []
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "issue_events", return_value=list(events)), \
             mock.patch.object(lib, "log_event") as log, \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            self.assertEqual(build.main(), 0)
        return [c.args[0] for c in log.call_args_list]

    def test_posted_once_while_the_builder_works_and_never_committed(self):
        logged = self.build()
        self.assertEqual(len(self.posted_while_working), 1)
        self.assertEqual(self.comments, self.posted_while_working)
        self.assertTrue(self.comments[0].startswith(lib.PLAN_HEADING))
        self.assertNotIn("@someone", self.comments[0])
        self.assertEqual(plan.read(lib.HARNESS_DIR)["1"]["text"], PLAN.replace("\n\n", "\n"))
        self.assertEqual(self.calls, 1)
        self.assertNotIn("build_plan_missing", logged)
        self.assertFalse((self.repo_dir / plan.FILE).exists())
        self.assertNotIn(plan.FILE, _git(self.repo_dir, "log", "--all", "--name-only").stdout)

    def test_ten_lines_at_most(self):
        self.plan_text = "\n".join(f"line {n}" for n in range(30))
        self.build()
        self.assertEqual(plan.read(lib.HARNESS_DIR)["1"]["text"].splitlines()[-1], "line 9")

    def test_no_plan_is_logged_and_the_old_one_is_not_shown(self):
        self.build()
        self.plan_text = None
        _git(self.repo_dir, "branch", "-q", "-D", "auto/issue-1")
        self.assertIn("build_plan_missing", self.build())
        self.assertEqual(self.comments, [])
        self.assertNotIn("1", plan.read(lib.HARNESS_DIR))

    def test_a_plan_that_cannot_be_posted_is_logged(self):
        self.gh_fails = True
        self.assertIn("build_plan_not_posted", self.build())

    def test_work_done_again_is_told_to_say_what_differs(self):
        self.build()
        self.assertIn("before you change any file", self.prompt)
        self.assertNotIn("differently this time", self.prompt)
        _git(self.repo_dir, "branch", "-q", "-D", "auto/issue-1")
        self.build(events=[{"event": "build_complete"}])
        self.assertIn("differently this time", self.prompt)


class NeedsAPersonTest(unittest.TestCase):
    """The Builder says in its plan that it can't finish without a person (#176)."""

    setUp = BuildLeavesMainCheckedOutTest.setUp
    NEEDS = "NEEDS A PERSON: add the package leftpad, because I may not. @all ``` state:ready\nFiles: none"

    def _fake_run(self, cmd, **kwargs):
        if cmd[0] == "claude":
            self.started_on = _git(self.repo_dir, "log", "--format=%s").stdout.splitlines()
            if self.plan_text is not None:
                (self.repo_dir / plan.FILE).write_text(self.plan_text, encoding="utf-8")
                kwargs["on_tick"]()
            if self.later:
                (self.repo_dir / plan.FILE).write_text(self.later, encoding="utf-8")
            if self.changes:
                (self.repo_dir / "file.txt").write_text("half\n", encoding="utf-8")
                _git(self.repo_dir, "commit", "-q", "-am", "half done")
                (self.repo_dir / "file.txt").write_text("more\n", encoding="utf-8")
                (self.repo_dir / "new.txt").write_text("new\n", encoding="utf-8")
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        if cmd[:2] == ["git", "push"]:
            self.pushes.append(cmd[2:])
        if cmd[:3] == ["gh", "issue", "comment"]:
            self.comments.append(cmd[-1])
        if cmd[:2] == ["gh", "pr"] or cmd[:3] == ["gh", "issue", "edit"]:
            self.edits.append(" ".join(cmd))
        return BuildLeavesMainCheckedOutTest._fake_run(self, cmd, **kwargs)

    def build(self, text=NEEDS, changes=False, later="", events=(), retry=0):
        self.plan_text, self.changes, self.later = text, changes, later
        self.comments, self.edits, self.pushes = [], [], []
        with mock.patch.object(lib, "run", side_effect=self._fake_run), \
             mock.patch.object(lib, "load_config", return_value=CONFIG), \
             mock.patch.object(lib, "sync_main", return_value=""), \
             mock.patch.object(lib, "bump_counter"), \
             mock.patch.object(lib, "get_retry_count", return_value=retry), \
             mock.patch.object(lib, "set_retry_count") as tries, \
             mock.patch.object(lib, "tell_about") as told, \
             mock.patch.object(lib, "issue_events", return_value=list(events)), \
             mock.patch.object(lib, "log_event") as log, \
             mock.patch.object(sys, "argv", ["build.py", "1"]):
            self.code = build.main()
        tries.assert_not_called()
        self.told = told
        return [c.args[0] for c in log.call_args_list]

    def assert_stopped(self, logged):
        self.assertEqual(self.code, 1)
        self.assertIn("build_needs_person", logged)
        self.assertNotIn("build_complete", logged)
        self.assertNotIn("build_infra_failure", logged)
        self.assertIn("--add-label state:needs-human", self.edits[-1])
        self.assertFalse([e for e in self.edits if e.startswith("gh pr") or "retry:" in e])
        self.assertEqual(self.pushes, [["origin", "--delete", "auto/issue-1"]])
        self.assertEqual(_git(self.repo_dir, "branch", "--format=%(refname:short)").stdout, "main\n")
        self.assertEqual(_git(self.repo_dir, "status", "--porcelain").stdout, "")
        self.assertEqual(_git(self.repo_dir, "stash", "list").stdout, "")
        self.assertFalse((self.repo_dir / "new.txt").exists())
        self.assertEqual((self.repo_dir / "file.txt").read_text(encoding="utf-8"), "base\n")

    def test_it_stops_and_asks(self):
        self.assert_stopped(self.build())
        said = self.comments[-1]
        self.assertTrue(said.startswith(lib.STOP_NOTE))
        self.assertIn("add the package leftpad, because I may not.", said)
        self.assertIn("`state:ready`", said)
        self.assertNotIn("@all ``` ", said)
        self.told.assert_called_once()

    def test_changes_are_thrown_away(self):
        self.assert_stopped(self.build(changes=True))

    def test_found_out_after_the_plan_was_posted(self):
        self.assert_stopped(self.build(text="I will fix it.", later=self.NEEDS, changes=True))

    def test_a_normal_or_missing_plan_goes_on(self):
        for text in (PLAN, None, "Nothing here needs a person: all fine.\nIt says NEEDS A PERSON: no"):
            with self.subTest(text=text):
                logged = self.build(text=text, changes=True)
                self.assertEqual(self.code, 0)
                self.assertIn("build_complete", logged)
                self.assertNotIn("build_needs_person", logged)
                _git(self.repo_dir, "branch", "-q", "-D", "auto/issue-1")

    def test_ready_again_starts_from_the_newest_main(self):
        _git(self.repo_dir, "checkout", "-q", "-b", "auto/issue-1")
        _git(self.repo_dir, "commit", "-q", "--allow-empty", "-m", "left over")
        _git(self.repo_dir, "checkout", "-q", "main")
        _git(self.repo_dir, "commit", "-q", "--allow-empty", "-m", "newest")
        with mock.patch.object(build, "get_sent_back_feedback", return_value="Added it"):
            self.build(text=PLAN, changes=True, retry=1,
                       events=[{"event": "build_complete"}, {"event": "build_needs_person"}])
        self.assertEqual(self.started_on, ["newest", "base"])

    def test_the_numbers_count_it_apart_from_rejections(self):
        stopped = {"event": "build_needs_person", "issue": "1", "ts": "2026-12-30T10:00:00Z"}
        with mock.patch.object(stats, "logs", return_value={"my-site": [stopped, stopped], "other": []}), \
             mock.patch.object(sys, "argv", ["stats.py"]), redirect_stdout(io.StringIO()) as out:
            stats.main()
        self.assertIn("my-site: stopped 2 times because the Builder needed a person", out.getvalue())
        self.assertIn("other: stopped 0 times", out.getvalue())
        self.assertEqual(stats.measure([stopped])["reviewer"], 0)


class PlanTest(unittest.TestCase):
    def test_on_tick_is_called_while_the_command_still_runs(self):
        ticks = []
        lib.run([sys.executable, "-c", "import time; time.sleep(2.5)"], until_halted=True, on_tick=lambda: ticks.append(1))
        self.assertTrue(ticks)

    def test_it_is_not_read_back_as_a_persons_words(self):
        mine = [f"{lib.STOP_NOTE} Tests fail", f"{lib.PLAN_HEADING}\n\nDelete the table"]
        comments = [{"viewerDidAuthor": True, "body": body} for body in mine]
        answer = subprocess.CompletedProcess([], 0, json.dumps({"comments": comments}), "")
        with mock.patch.object(lib, "run", return_value=answer):
            self.assertEqual(build.get_sent_back_feedback("1"), "")
        self.assertEqual(lessons._ours({"comments": comments}), mine[:1])

    def test_the_report_says_whether_the_files_differ(self):
        plan._keep("5", "Files: `a.py`, ./b.py (new).\nRisk: none")
        self.assertEqual(plan.compare(5, ["a.py", "b.py"]), "The changed files are the planned ones.")
        self.assertEqual(plan.compare(5, ["a.py", "c.py"]), "The changed files differ from the plan "
                         "(changed but not planned: `c.py`; planned but not changed: `b.py`).")
        plan._keep("5", "I will do it")
        self.assertIn("names no files", plan.compare(5, ["a.py"]))
        plan._keep("5", "")
        self.assertIn("No plan was written", plan.compare(5, ["a.py"]))

    def test_the_finished_report_has_the_line(self):
        plan._keep("5", "Files: a.py")
        answer = lambda cmd, **kwargs: subprocess.CompletedProcess(cmd, 0, "b.py\n" if "--no-renames" in cmd else "", "")  # noqa: E731
        with mock.patch.object(lib, "run", side_effect=answer):
            said = verify.report("5", "base", "branch", False, {}, [], None, [], [], "- ok", "Nothing")
        self.assertIn("\nThe changed files differ from the plan (changed but not planned: `b.py`; planned but not changed: `a.py`).\n", said)

    def test_the_page_shows_it_with_when_it_was_written(self):
        shown = page.plan_note({"text": "Fix <it>", "ts": "2026-12-24T10:00:00Z"})
        self.assertIn(page.clock("2026-12-24T10:00:00Z"), shown)
        self.assertIn("Fix &lt;it&gt;", shown)
        self.assertEqual(page.plan_note(None), "")


if __name__ == "__main__":
    unittest.main()
