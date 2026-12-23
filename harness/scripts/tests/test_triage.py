#!/usr/bin/env python3
"""Tests for triage.py: Jev answers, the code decides, and a missing answer never counts as safe."""
from __future__ import annotations

import io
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


def answers(**likely):
    return json.dumps({"answers": {name: {"type": "noul", "noul": likely.get(name, 0.02)} for name in triage.RISKS}})


class TriageTest(unittest.TestCase):
    def triage(self, issues, *replies, gh_code=0, key="k"):
        """Returns (exit code, labels set, logged events, requests sent to Jev)."""
        gh = SimpleNamespace(returncode=gh_code, stdout=json.dumps(issues), stderr="")
        replies = [r if isinstance(r, Exception) else io.BytesIO(r.encode()) for r in replies]
        with mock.patch.object(lib, "run", return_value=gh) as run, \
             mock.patch.object(lib, "run_claude") as claude, \
             mock.patch.object(lib, "load_config", return_value={"TYPESAFE_API_KEY": key} if key else {}), \
             mock.patch.object(lib, "log_event") as log, \
             mock.patch.object(lib, "is_halted", return_value=False), \
             mock.patch.object(triage.urllib.request, "urlopen", side_effect=replies) as sent:
            code = triage.main()
        claude.assert_not_called()
        edits = [c.args[0][3:] for c in run.call_args_list if c.args[0][2] == "edit"]
        return code, edits, [c.args[0] for c in log.call_args_list], [c.args[0] for c in sent.call_args_list]

    def test_labels_by_the_answers_and_never_starts_a_build(self):
        code, edits, events, sent = self.triage([issue(1), issue(2), issue(3)], answers(), answers(database=0.9), answers(sign_in=0.3))
        self.assertEqual((code, events), (0, ["triage_complete"] * 3))
        self.assertEqual(edits, [["1", "--add-label", "risk:low"], ["2", "--add-label", "risk:high"], ["3", "--add-label", "risk:high"]])
        body = json.loads(sent[0].data)
        self.assertEqual(body["state"], {"request": {"title": "Bug", "body": "It breaks."}})
        self.assertEqual(set(body["questions"]), set(triage.RISKS))

    def test_no_answer_means_no_label_and_the_rest_carries_on(self):
        for bad in (OSError("offline"), "not json", "{}", '{"answers": {}}', '{"answers": null}', '{"answers": {"database": {"noul": null}}}'):
            with self.subTest(bad=bad):
                code, edits, events, _ = self.triage([issue(1), issue(2)], bad, answers())
                self.assertEqual((code, edits), (1, [["2", "--add-label", "risk:low"]]))
                self.assertEqual(events, ["triage_infra_failure", "triage_complete"])

    def test_not_a_number_is_not_a_clear_no(self):
        self.assertEqual(self.triage([issue(1)], answers(secrets=float("nan")))[1], [["1", "--add-label", "risk:high"]])

    def test_nothing_is_sent_without_a_key_or_without_new_issues(self):
        self.assertEqual(self.triage([issue(1)], key=""), (1, [], ["triage_infra_failure"], []))
        for issues in ([], [issue(1, "state:triage", "risk:high")]):
            self.assertEqual(self.triage(issues), (0, [], [], []))

    def test_failed_issue_list_is_reported(self):
        self.assertEqual(self.triage([], gh_code=1), (1, [], ["triage_infra_failure"], []))

    def test_halted_does_nothing(self):
        with mock.patch.object(lib, "run") as run, mock.patch.object(lib, "HALT_FILE"), \
             mock.patch.object(lib, "is_halted", return_value=True):
            self.assertEqual(triage.main(), 0)
        run.assert_not_called()


if __name__ == "__main__":
    unittest.main()
