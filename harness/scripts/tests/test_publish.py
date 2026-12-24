#!/usr/bin/env python3
"""The totals saved for a website (issue #128)."""
from __future__ import annotations

import base64
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import lib  # noqa: E402
import publish  # noqa: E402
import run  # noqa: E402

CONFIG = {"NUMBERS_REPO": "me/website", "NUMBERS_FILE": "data/factory.json"}
TOTALS = {"merged": 2, "repos": 1, "builds": 3, "sentBack": 1}


def pull(number: int, branch: str, fork: bool = False, merged: str = "2999-01-01T00:00:00Z") -> dict:
    return {"url": f"https://github.com/me/secret-site/pull/{number}", "headRefName": branch, "isCrossRepository": fork,
            "mergedAt": merged}


class PublishTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for target, name, value in ((lib, "STATE_FILE", self.folder / "state.json"), (lib, "HALT_FILE", self.folder / "halt.lock"),
                                    (lib, "LOG_FILE", self.folder / "log.jsonl"), (lib, "run", self.command),
                                    (run, "REPOS_DIR", self.folder / "repos")):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        lib.STATE_FILE.write_text("{}", encoding="utf-8")
        for name, issue, reason in (("build_complete", 1, ""), ("verify_reject_retry", 1, "REASON: Ann's secret"),
                                    ("build_complete", 1, ""), ("verify_reject_retry", 1, "REASON: the test suite fails"),
                                    ("build_complete", 2, "")):
            lib.log_event(name, issue, {"reason": reason})
        self.pulls = [pull(1, "auto/issue-1"), pull(2, "tuner/2026"), pull(3, "feature/by-hand"),
                      pull(4, "auto/issue-9", fork=True),
                      pull(5, "auto/issue-3", merged="2020-01-01T00:00:00Z")]  # from before the log
        self.saved, self.failing, self.calls, self.puts = None, "", [], []

    def command(self, cmd, **kwargs):
        self.calls.append(cmd)
        done = SimpleNamespace(returncode=0, stdout="", stderr="")
        kind = "put" if "PUT" in cmd else "list" if cmd[1] == "pr" else "get"
        if kind == self.failing:
            done.returncode, done.stderr = 1, "HTTP 502"
        elif kind == "list":
            done.stdout = json.dumps(self.pulls)
        elif kind == "put":
            self.puts.append(json.loads(kwargs["input"]))
        elif self.saved is None:
            done.returncode, done.stderr = 1, "gh: Not Found (HTTP 404)"
        else:
            done.stdout = json.dumps({"sha": "abc", "content": base64.encodebytes(self.saved.encode()).decode()})
        return done

    def next_day(self, config=CONFIG, targets=()):
        lib.STATE_FILE.write_text("{}", encoding="utf-8")
        publish.daily(config, list(targets))

    def last(self) -> dict:
        return lib.issue_events("-")[-1]

    def written(self) -> str:
        return base64.b64decode(self.puts[-1]["content"]).decode()

    def test_first_time_saves_the_totals_and_no_name(self):
        publish.daily(CONFIG, [])
        content = json.loads(self.written())
        self.assertRegex(content.pop("date"), r"^\d{4}-\d\d-\d\d$")
        self.assertEqual(content, TOTALS)
        self.assertTrue(all(type(value) is int for value in content.values()))
        self.assertEqual((self.puts[0]["branch"], "sha" in self.puts[0]), ("main", False))
        self.assertEqual([c[4] for c in self.calls if "PUT" in c], ["repos/me/website/contents/data/factory.json"])
        self.assertEqual(self.last()["event"], "numbers_saved")
        self.assertFalse(any(c[0] != "gh" for c in self.calls))

    def test_two_settings_files_for_one_repo_count_each_pull_request_once(self):
        self.assertEqual(publish.totals([{}, {}])["merged"], 2)

    def test_off_without_both_settings(self):
        for config in ({}, {"NUMBERS_REPO": "me/website"}, {"NUMBERS_FILE": "a.json"}):
            publish.daily(config, [])
        self.assertEqual((self.calls, lib._read_state()), ([], {}))

    def test_once_a_day(self):
        publish.daily(CONFIG, [])
        publish.daily(CONFIG, [])
        self.assertEqual(len(self.puts), 1)

    def test_only_a_higher_number_is_saved(self):
        for change, why in (({}, "no number changed"), ({"builds": 4}, "builds 4 -> 3"), ({"merged": "2"}, "can't be read")):
            self.saved = json.dumps({"date": "2026-01-01", **TOTALS, **change})
            self.next_day()
            self.assertEqual(self.puts, [])
            self.assertIn(why, self.last()["reason"])
        self.saved = json.dumps({**TOTALS, "builds": 2})
        self.next_day()
        self.assertEqual((self.puts[0]["sha"], json.loads(self.written())["builds"]), ("abc", 3))

    def test_a_failing_request_saves_nothing_and_waits_for_the_next_day(self):
        for failing in ("list", "get", "put"):
            self.failing, self.calls = failing, []
            self.next_day()
            asked = len(self.calls)
            publish.daily(CONFIG, [])
            self.assertEqual((len(self.calls), self.puts, lib.is_halted()), (asked, [], False))
            self.assertIn("HTTP 502", self.last()["reason"])
        self.failing = ""
        self.next_day()
        self.assertEqual(len(self.puts), 1)

    def test_an_unusable_settings_file_is_only_logged(self):
        (self.folder / "repos").mkdir()
        (self.folder / "repos" / "broken.env").write_text("", encoding="utf-8")
        publish.daily(CONFIG, [])
        self.assertEqual((self.puts, self.last()["event"]), ([], "numbers_not_saved"))

    def test_the_running_factory_saves_them(self):
        class Stop(Exception):
            pass

        with mock.patch.object(run, "only_one_at_a_time"), mock.patch.object(run, "repo_targets", return_value=[]), \
             mock.patch.object(run, "create_labels"), mock.patch.object(run, "one_round"), \
             mock.patch.object(lib, "load_config", return_value={**CONFIG, "LOOP_TICK_SECONDS": "1"}), \
             mock.patch.object(run.time, "sleep", side_effect=Stop), mock.patch.object(sys, "argv", ["run.py"]):
            self.assertRaises(Stop, run.main)
        self.assertEqual(len(self.puts), 1)


if __name__ == "__main__":
    unittest.main()
