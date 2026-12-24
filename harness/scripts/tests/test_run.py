#!/usr/bin/env python3
"""Tests for run.py's branch-extraction and per-stage cadence logic
(issue #40, extended when run.py moved off a shared cycle counter to
independent per-stage intervals).

extract_branch() was previously inlined in the daemon's `while True` loop
with no direct test, only indirect coverage from other scripts' tests.
Pulled out so it can be exercised without running the daemon loop itself.

due() replaces the old should_run_tuner()/in-process cycle counter: each
stage's last-run time is persisted in .harness/state.json (lib.get_last_run/
set_last_run) rather than kept in a local variable, so cadence survives a
daemon restart (see issue #37).
"""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import lib  # noqa: E402
import overseer  # noqa: E402
import run  # noqa: E402


class ExtractBranchTest(unittest.TestCase):
    def test_returns_last_line_on_success(self):
        result = SimpleNamespace(returncode=0, stdout="cloning...\nbuilding...\nauto/issue-42\n")

        self.assertEqual(run.extract_branch(result), "auto/issue-42")

    def test_ignores_extra_output_before_final_line(self):
        # Regression guard for the exact failure mode issue #40 calls out:
        # an extra print added before build.py's final branch line should
        # not change which line gets picked.
        result = SimpleNamespace(returncode=0, stdout="a\nb\nc\nauto/issue-99")

        self.assertEqual(run.extract_branch(result), "auto/issue-99")

    def test_nonzero_returncode_yields_none(self):
        result = SimpleNamespace(returncode=1, stdout="auto/issue-42\n")

        self.assertIsNone(run.extract_branch(result))

    def test_empty_stdout_yields_none(self):
        result = SimpleNamespace(returncode=0, stdout="")

        self.assertIsNone(run.extract_branch(result))

    def test_whitespace_only_stdout_yields_none(self):
        result = SimpleNamespace(returncode=0, stdout="   \n  \n")

        self.assertIsNone(run.extract_branch(result))


class RunBuildStageTest(unittest.TestCase):
    def test_no_ready_issue_never_invokes_build_or_verify(self):
        issue_result = ""
        build_runner = mock.Mock()
        verify_runner = mock.Mock()

        run.run_build_stage(issue_result, build_runner, verify_runner)

        build_runner.assert_not_called()
        verify_runner.assert_not_called()

    def test_build_success_invokes_verify_with_issue_and_branch(self):
        issue_result = "42"
        build_runner = mock.Mock(
            return_value=SimpleNamespace(returncode=0, stdout="cloning...\nauto/issue-42\n", stderr="")
        )
        verify_runner = mock.Mock()

        run.run_build_stage(issue_result, build_runner, verify_runner)

        build_runner.assert_called_once_with("42")
        verify_runner.assert_called_once_with("verify.py", "42", "auto/issue-42")

    def test_build_failure_never_invokes_verify(self):
        # build_infra_failure or similar: build.py exits nonzero, so
        # extract_branch() returns None and verify.py must not run.
        issue_result = "42"
        build_runner = mock.Mock(
            return_value=SimpleNamespace(returncode=1, stdout="", stderr="boom")
        )
        verify_runner = mock.Mock()

        run.run_build_stage(issue_result, build_runner, verify_runner)

        build_runner.assert_called_once_with("42")
        verify_runner.assert_not_called()

    def test_build_success_but_no_branch_line_never_invokes_verify(self):
        issue_result = "42"
        build_runner = mock.Mock(
            return_value=SimpleNamespace(returncode=0, stdout="", stderr="")
        )
        verify_runner = mock.Mock()

        run.run_build_stage(issue_result, build_runner, verify_runner)

        verify_runner.assert_not_called()


class WaitingTest(unittest.TestCase):
    def gh(self, states, ready=()):
        def reply(cmd):
            if cmd[2] == "list":
                return SimpleNamespace(returncode=0, stdout=json.dumps([{"number": n, "body": b} for n, b in ready]))
            return SimpleNamespace(returncode=0, stdout=states.get(cmd[3], ""))
        patcher = mock.patch.object(lib, "run", side_effect=reply)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_only_open_or_unreadable_issues_hold_it_back(self):
        self.gh({"7": "CLOSED", "8": "OPEN", "9": "MERGED"})
        self.assertEqual(run.waiting_for("Text\r\nAfter: #7, #8 and #404\r\nmore"), ["#8", "#404"])
        self.assertEqual(run.waiting_for("after #7, #9"), [])
        self.assertEqual(run.waiting_for("Look after #8.\nThe day after: 8"), [])

    def test_oldest_first_and_waiting_ones_are_passed_over(self):
        self.gh({"9": "OPEN"}, ready=[(12, ""), (9, "After: #9"), (10, "")])
        self.assertEqual(run.next_issue("ready"), "10")
        self.assertEqual(run.next_issue("ready", only="12"), "12")
        self.assertEqual(run.next_issue("ready", only="9"), "")
        self.assertEqual(run.next_issue("in-review", only="9"), "9")  # already built, so it is finished

    def test_one_put_first_goes_before_older_ones(self):
        listed = [{"number": 3, "body": "", "labels": []}, {"number": 8, "body": "", "labels": [{"name": lib.FIRST}]}]
        with mock.patch.object(lib, "run", return_value=SimpleNamespace(returncode=0, stdout=json.dumps(listed))):
            self.assertEqual(run.next_issue("ready"), "8")


class RunJobTest(unittest.TestCase):
    def job(self, args, statuses, code=0, halted=(False,) * 9, calls=0):
        targets = [{"cwd": Path("a"), "env": {"HARNESS_REPO_CONFIG": "/x/site.env"}}]
        with mock.patch.object(run, "issue_status", side_effect=statuses), \
             mock.patch.object(lib, "is_halted", side_effect=halted), mock.patch.object(lib, "HALT_FILE"), \
             mock.patch.object(lib, "bump_counter"), mock.patch.object(lib, "reset_daily_counters_if_new_day"), \
             mock.patch.object(lib, "run", return_value=SimpleNamespace(stdout="url")), \
             mock.patch.object(lib, "get_counter", return_value=calls), \
             mock.patch.object(run.time, "sleep"), \
             mock.patch.object(run.subprocess, "run", return_value=SimpleNamespace(returncode=code)) as sub:
            return run.run_job(args, {"LOOP_TICK_SECONDS": "1", "MAX_DAILY_CLAUDE_CALLS": "9"}, targets), sub.call_count

    def test_runs_until_a_person_is_needed(self):
        self.assertEqual(self.job(["site", "7"], ["ready", "ready", "in-review", "awaiting-merge"]), (0, 3))
        self.assertEqual(self.job(["site", "7"], ["ready", "needs-human"]), (1, 1))

    def test_stops_when_it_cannot_start_crashes_or_is_halted(self):
        self.assertEqual(self.job(["site", "7"], ["ready"], code=lib.CANT_START), (1, 1))
        self.assertEqual(self.job(["site", "7"], ["ready"], code=1), (1, 1))
        self.assertEqual(self.job(["site", "7"], ["ready"], halted=[False, True]), (1, 1))

    def test_does_not_wait_for_the_next_day(self):
        self.assertEqual(self.job(["site", "7"], ["ready", "in-review"], calls=9), (1, 1))
        self.assertEqual(self.job(["site", "7"], ["ready", "awaiting-merge"], calls=9), (0, 1))

    def test_refuses_bad_input_before_working(self):
        for args in (["site"], ["site", ""], ["site", "x"], ["nope", "7"], ["7"], []):
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.job(args, ["ready", "awaiting-merge"])
        with self.assertRaises(SystemExit):
            self.job(["site", "7"], ["triage"])
        with self.assertRaises(SystemExit):
            self.job(["site", "7"], ["ready"], halted=[True])


class ResumeReviewTest(unittest.TestCase):
    def test_interrupted_review_is_finished_first(self):
        runner = mock.Mock()
        self.assertTrue(run.resume_review("7", runner))
        runner.assert_called_once_with("verify.py", "7", "auto/issue-7")

    def test_nothing_in_review(self):
        runner = mock.Mock()
        self.assertFalse(run.resume_review("", runner))
        runner.assert_not_called()


class OverseerCrashTest(unittest.TestCase):
    def test_crash_halts_the_loop(self):
        with mock.patch.object(sys, "argv", ["run.py"]), \
             mock.patch.object(lib, "load_config", return_value={}), \
             mock.patch.object(run, "create_labels"), mock.patch.object(run, "repo_targets", return_value=[]), \
             mock.patch.object(run, "run_stage", return_value=SimpleNamespace(returncode=1)), \
             mock.patch.object(lib, "is_halted", side_effect=[False, True, True, True]), \
             mock.patch.object(lib, "HALT_FILE"), \
             mock.patch.object(lib, "halt_daemon") as halt:
            self.assertEqual(run.main(), 1)
        halt.assert_called_once()


class DailyLimitTest(unittest.TestCase):
    CONFIG = {"MAX_DAILY_CYCLES": "50", "MAX_DAILY_CLAUDE_CALLS": "9", "REJECT_RATE_WINDOW": "3", "MAX_REJECT_RATE": "0.5",
              "HALT_ON_HUMAN_REOPEN": "false", "SCAN_INTERVAL_SECONDS": "0", "TRIAGE_INTERVAL_SECONDS": "1",
              "BUILD_INTERVAL_SECONDS": "0", "TUNER_INTERVAL_SECONDS": "0"}

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        for name, file in (("STATE_FILE", "state.json"), ("HALT_FILE", "halt.lock"), ("LOG_FILE", "log.jsonl")):
            patcher = mock.patch.object(lib, name, Path(folder.name) / file)
            patcher.start()
            self.addCleanup(patcher.stop)

    def round(self, calls, day, cycles=0, log=""):
        """Overseer and one round, as on that day. Returns (stages started, messages sent, stopped)."""
        lib.LOG_FILE.write_text(log, encoding="utf-8")
        state = json.loads(lib.STATE_FILE.read_text(encoding="utf-8")) if lib.STATE_FILE.exists() else {}
        if calls is not None:
            state.update(date="2026-01-01", daily_claude_calls=calls, daily_cycles=cycles)
        lib.STATE_FILE.write_text(json.dumps(state), encoding="utf-8")
        started = []

        def stage(name, *args):
            if name == "overseer.py":
                return SimpleNamespace(returncode=overseer.main())
            started.append(name)
        with mock.patch.object(run, "run_stage", side_effect=stage), mock.patch.object(lib, "datetime") as clock, \
             mock.patch.object(lib, "load_config", return_value=self.CONFIG), mock.patch.object(lib, "tell_person") as told:
            clock.now.return_value.strftime.return_value = day
            run.one_round(self.CONFIG)
        return started, told.call_count, lib.is_halted()

    def test_waits_until_the_count_starts_again_and_says_so_once(self):
        self.assertEqual(self.round(8, "2026-01-01"), (["triage.py"], 0, False))
        self.assertEqual(self.round(9, "2026-01-01"), ([], 1, False))
        self.assertEqual(self.round(None, "2026-01-01"), ([], 0, False))
        with mock.patch.object(run, "due", side_effect=lambda stage, seconds: stage == "triage"):
            self.assertEqual(self.round(None, "2026-01-02"), (["triage.py"], 0, False))
        self.assertEqual(lib.get_counter("daily_claude_calls"), 0)

    def test_other_reasons_still_stop_it_until_a_person_looks(self):
        self.assertEqual(self.round(9, "2026-01-01", cycles=50), ([], 0, True))
        lib.HALT_FILE.unlink()
        rejected = '{"event": "verify_reject_final", "issue": "1"}\n' * 3
        self.assertEqual(self.round(9, "2026-01-01", log=rejected)[2], True)


class SeveralReposTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.root, ignore_errors=True))
        (self.root / "repos").mkdir()
        patcher = mock.patch.object(run, "REPOS_DIR", self.root / "repos")
        patcher.start()
        self.addCleanup(patcher.stop)

    def add(self, name, extra=""):
        (self.root / name / ".git").mkdir(parents=True)
        (self.root / "repos" / f"{name}.env").write_text(f"REPO_DIR={self.root / name}\n{extra}", encoding="utf-8")

    def test_no_files_means_the_current_repo(self):
        self.assertEqual(run.repo_targets(), [])

    def test_each_repo_has_its_own_log_and_sign_in_but_shares_the_stop_button(self):
        self.add("site", "GH_CONFIG_DIR=/x/gh-site\n")
        self.add("tools")
        with mock.patch.dict("os.environ"):
            run.os.environ.pop("GH_CONFIG_DIR", None)
            site, tools = run.repo_targets()
        self.assertEqual((site["cwd"].name, tools["cwd"].name), ("site", "tools"))
        self.assertEqual(site["env"]["HARNESS_DIR"], str(self.root / "site" / ".harness"))
        self.assertEqual(site["env"]["HARNESS_SHARED"], tools["env"]["HARNESS_SHARED"])
        self.assertEqual(site["env"]["GH_CONFIG_DIR"], str(Path("/x/gh-site")))
        self.assertNotIn("GH_CONFIG_DIR", tools["env"])

    def test_missing_clone_is_refused_at_the_start(self):
        for text in ("", f"REPO_DIR={self.root / 'nope'}\n"):
            (self.root / "repos" / "bad.env").write_text(text, encoding="utf-8")
            with self.assertRaises(SystemExit):
                run.repo_targets()

    def test_stop_between_repos_and_crashes_stop_everything(self):
        targets = [{"cwd": Path("a"), "env": {}}, {"cwd": Path("b"), "env": {}}]
        for code, halted, rounds in ((0, [False, False, True, True, True], 1), (1, [False, False, True, True, True], 1)):
            with self.subTest(code=code), \
                 mock.patch.object(sys, "argv", ["run.py"]), \
                 mock.patch.object(lib, "load_config", return_value={}), \
                 mock.patch.object(run, "repo_targets", return_value=targets), \
                 mock.patch.object(lib, "bump_counter"), mock.patch.object(lib, "reset_daily_counters_if_new_day"), \
                 mock.patch.object(lib, "is_halted", side_effect=halted), mock.patch.object(lib, "HALT_FILE"), \
                 mock.patch.object(lib, "halt_daemon") as halt, \
                 mock.patch.object(run.subprocess, "run", return_value=SimpleNamespace(returncode=code)) as sub:
                self.assertEqual(run.main(), 1)
                self.assertEqual([c.args[0][-1] for c in sub.call_args_list].count("--round"), rounds)
                self.assertEqual(halt.called, code == 1)


class TidyMergedTest(unittest.TestCase):
    def test_clears_the_label_once_a_person_merged(self):
        reply = SimpleNamespace(returncode=0, stdout='[{"number": 4}]')
        with mock.patch.object(lib, "run", return_value=reply) as gh, mock.patch.object(lib, "log_event") as log:
            run.tidy_merged()
        self.assertEqual(gh.call_args_list[1].args[0], ["gh", "issue", "edit", "4", "--remove-label", "state:awaiting-merge"])
        log.assert_called_once_with("closed_by_person", "4", {})


class DueTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.state_file = self.tmpdir / "state.json"
        self.state_file.write_text('{"daily_cycles": 0, "daily_claude_calls": 0, "date": ""}', encoding="utf-8")
        self._patcher = mock.patch.object(lib, "STATE_FILE", self.state_file)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_never_run_is_immediately_due(self):
        self.assertTrue(run.due("scan", 600))

    def test_not_due_right_after_running(self):
        lib.set_last_run("scan")

        self.assertFalse(run.due("scan", 600))

    def test_due_once_interval_elapses(self):
        state = lib._read_state()
        state["last_scan_ts"] = time.time() - 601
        lib._write_state(state)

        self.assertTrue(run.due("scan", 600))

    def test_zero_or_negative_interval_never_due(self):
        # A stage with interval_seconds <= 0 is disabled outright, matching
        # the old should_run_tuner()'s tuner_every=0 short-circuit -- never
        # true, regardless of how long it's been since the last run.
        self.assertFalse(run.due("tune", 0))
        lib.set_last_run("tune")
        self.assertFalse(run.due("tune", 0))

    def test_stages_are_independent(self):
        lib.set_last_run("scan")

        self.assertFalse(run.due("scan", 600))
        self.assertTrue(run.due("triage", 600))


if __name__ == "__main__":
    unittest.main()
