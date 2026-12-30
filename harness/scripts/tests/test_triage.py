#!/usr/bin/env python3
"""Tests for triage.py: Jev answers, the code decides, and a missing answer never counts as safe."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import jev  # noqa: E402
import lib  # noqa: E402
import triage  # noqa: E402


def issue(number, *labels, author="OWNER", **extra):
    return {"number": number, "title": "Bug", "body": "It breaks.", "author_association": author,
            "labels": [{"name": n} for n in labels], **extra}


def answers(**likely):
    return json.dumps({"answers": {name: {"type": "noul", "noul": likely.get(name, 0.02)} for name in triage.RISKS | triage.OPEN}})


LOW = ["--add-label", "risk:low,state:ready", "--remove-label", "state:triage"]
MEDIUM = ["--add-label", "risk:medium,state:ready", "--remove-label", "state:triage"]
HIGH = ["--add-label", "risk:high,state:needs-approval", "--remove-label", "state:triage"]
HELD_LOW = ["--add-label", "risk:low,state:needs-approval", "--remove-label", "state:triage"]
HELD_MEDIUM = ["--add-label", "risk:medium,state:needs-approval", "--remove-label", "state:triage"]
UNCLEAR, CHOICE = "it is unclear what the result should be", "there is a choice to make"


class TriageTest(unittest.TestCase):
    def triage(self, issues, *replies, gh_code=0, edit_code=0, key="k", load=None, **config):
        """Returns (exit code, labels set, logged events, requests sent to Jev)."""
        gh = lambda cmd: SimpleNamespace(returncode=gh_code if cmd[1] == "api" else edit_code, stdout=json.dumps(issues), stderr="")
        replies = [r if isinstance(r, Exception) else io.BytesIO(r.encode()) for r in replies]
        with mock.patch.object(lib, "run", side_effect=gh) as run, \
             mock.patch.object(lib, "run_claude") as claude, \
             mock.patch.object(lib, "load_config", side_effect=load, return_value={"TYPESAFE_API_KEY": key, **config} if key else {}), \
             mock.patch.object(lib, "log_event") as log, \
             mock.patch.object(lib, "is_halted", return_value=False), \
             mock.patch.object(jev.urllib.request, "urlopen", side_effect=replies) as sent:
            code = triage.main()
        claude.assert_not_called()
        edits = [c.args[0][3:] for c in run.call_args_list if c.args[0][2] == "edit"]
        self.comments = [c.args[0][3] for c in run.call_args_list if c.args[0][2] == "comment"]
        self.bodies = [c.args[0][5] for c in run.call_args_list if c.args[0][2] == "comment"]
        return code, edits, [c.args[0] for c in log.call_args_list], [c.args[0] for c in sent.call_args_list]

    def test_holds_only_what_a_person_prepares_unless_nobody_reviews(self):
        care = answers(sign_in=0.9, deletes_data=0.9, security_problem=0.9)
        self.assertEqual(self.triage([issue(1)], care)[1], [["1", *MEDIUM]])
        self.assertEqual(self.triage([issue(1)], care, AUTO_MERGE="true")[1], [["1", *HIGH]])
        for wait in triage.WAIT:
            self.assertEqual(self.triage([issue(1)], answers(sign_in=0.9, **{wait: 0.9}))[1], [["1", *HIGH]])

    def own_tables(self, line, reply, shared="", **config):
        """Triage with real settings files: `line` in the project's own, `shared` in config.env."""
        with tempfile.TemporaryDirectory() as folder:
            own, common = Path(folder, "site.env"), Path(folder, "config.env")
            own.write_text(line, encoding="utf-8")
            common.write_text(shared, encoding="utf-8")
            load = lib.load_config
            read = lambda path, own_on_top=True: (
                load(path, own_on_top) if Path(path) == own
                else {"TYPESAFE_API_KEY": "k", **load(common, own_on_top), **config})
            with mock.patch.object(lib, "REPO_CONFIG", str(own)):
                return self.triage([issue(1)], reply, load=read)[1]

    def test_project_that_makes_its_own_tables_starts_database_work(self):
        for line in ("MAKES_OWN_TABLES=true", 'MAKES_OWN_TABLES="True"  # on start'):
            with self.subTest(line=line):
                self.assertEqual(self.own_tables(line, answers(database=0.9)), [["1", *MEDIUM]])
                self.assertEqual(self.bodies, ["Started by itself. Look closely at this before merging: database."])

    def test_only_an_explicit_true_in_the_projects_own_file_counts(self):
        for line, shared in (("", ""), ("MAKES_OWN_TABLES=false", ""), ("MAKES_OWN_TABLES=yes", ""),
                             ("MAKES_OWN_TABLES=1", ""), ("", "MAKES_OWN_TABLES=true")):
            with self.subTest(line=line, shared=shared):
                self.assertEqual(self.own_tables(line, answers(database=0.9), shared), [["1", *HIGH]])

    def test_own_tables_do_not_lift_any_other_reason_to_wait(self):
        line = "MAKES_OWN_TABLES=true"
        for other in triage.WAIT - {"database"}:
            with self.subTest(other=other):
                self.assertEqual(self.own_tables(line, answers(database=0.9, **{other: 0.9})), [["1", *HIGH]])
                self.assertIn("database", self.bodies[0])
        for still_open in triage.OPEN:
            with self.subTest(still_open=still_open):
                self.assertEqual(self.own_tables(line, answers(database=0.9, **{still_open: 0.9})), [["1", *HELD_MEDIUM]])
                self.assertIn("database", self.bodies[0])

    def test_own_tables_change_nothing_when_nobody_looks_before_the_merge(self):
        self.assertEqual(self.own_tables("MAKES_OWN_TABLES=true", answers(database=0.9), AUTO_MERGE="true"), [["1", *HIGH]])

    def test_only_work_outside_the_project_files_waits(self):
        code, edits, _, sent = self.triage([issue(1)], answers(work_outside_the_project=0.9))
        self.assertEqual((code, edits), (0, [["1", *HIGH]]))
        self.assertEqual(json.loads(sent[0].data)["questions"]["work_outside_the_project"]["instructions"],
                         "Does `request` need a change outside the project's own files, such as a domain, "
                         "a DNS record or a setting in a hosting account?")
        self.assertEqual(self.bodies, ["Not started by itself, because it may involve: work outside the project. "
                                       "Please read it. To approve it, add the `state:ready` label."])

    def test_starts_low_risk_and_holds_the_rest(self):
        code, edits, events, sent = self.triage([issue(1), issue(2), issue(3)], answers(), answers(database=0.9), answers(work_outside_the_project=0.3))
        self.assertEqual((code, events), (0, ["triage_complete"] * 3))
        self.assertEqual(edits, [["1", *LOW], ["2", *HIGH], ["3", *HIGH]])
        self.assertEqual(self.comments, ["2", "3"])
        body = json.loads(sent[0].data)
        self.assertEqual(body["state"], {"request": {"title": "Bug", "body": "It breaks."}})
        self.assertEqual(set(body["questions"]), set(triage.RISKS) | set(triage.OPEN))

    def test_only_people_who_work_on_the_repo_can_start_work(self):
        ignored = [issue(1, author="NONE"), issue(2, author="CONTRIBUTOR"), issue(3, pull_request={}), issue(4, "state:ready"),
                   issue(5, "state:needs-human"), issue(6, "risk:low"), issue(7, "state:needs-approval")]
        self.assertEqual(self.triage(ignored), (0, [], [], []))
        for waiting in (issue(1, "state:triage", author="NONE"), issue(1, "state:triage", "type:auto-detected")):
            self.assertEqual(self.triage([waiting], answers())[1], [["1", *HELD_LOW]])
        self.assertEqual(self.triage([issue(1, "enhancement", body=None)], answers())[1], [["1", *LOW]])

    def held_comment(self, why):
        return (f"Not started by itself, because {why}. Please read it. Write what is missing into the issue text. "
                "To approve it, add the `state:ready` label.")

    def test_clear_issue_starts_without_a_comment(self):
        self.assertEqual(self.triage([issue(1)], answers())[1], [["1", *LOW]])
        self.assertEqual(self.comments, [])

    def test_holds_what_the_owner_has_to_decide(self):
        for given, why in (({"unclear_result": 0.9}, UNCLEAR), ({"open_choice": 0.7}, CHOICE),
                           ({"unclear_result": 0.9, "open_choice": 0.9}, f"{UNCLEAR}, and {CHOICE}")):
            with self.subTest(given=given):
                self.assertEqual(self.triage([issue(1)], answers(**given))[1], [["1", *HELD_LOW]])
                self.assertEqual((self.comments, self.bodies), (["1"], [self.held_comment(why)]))

    def test_doubt_does_not_hold(self):
        for doubt in (0.3, 0.5, 0.69, float("nan")):
            with self.subTest(doubt=doubt):
                self.assertEqual(self.triage([issue(1)], answers(unclear_result=doubt, open_choice=doubt))[1], [["1", *LOW]])
                self.assertEqual(self.comments, [])

    def test_unclear_and_risky_gets_one_comment_and_keeps_its_risk_label(self):
        for risk, labels in (("sign_in", HELD_MEDIUM), ("database", HIGH)):
            with self.subTest(risk=risk):
                self.assertEqual(self.triage([issue(1)], answers(unclear_result=0.9, **{risk: 0.9}))[1], [["1", *labels]])
                self.assertEqual(self.bodies, [self.held_comment(f"{UNCLEAR}, and it may involve: {risk.replace('_', ' ')}")])

    def test_unclear_keeps_the_quiet_rules_for_strangers_and_the_scanner(self):
        for waiting in (issue(1, "state:triage", author="NONE"), issue(1, "state:triage", "type:auto-detected")):
            self.assertEqual(self.triage([waiting], answers(unclear_result=0.9))[1], [["1", *HELD_LOW]])
            self.assertEqual(self.comments, [])

    def test_approved_issue_is_not_held_again(self):
        for approved in (issue(1, "risk:low", "state:ready"), issue(1, "state:triage", "state:ready")):
            self.assertEqual(self.triage([approved]), (0, [], [], []))

    def test_no_answer_to_an_open_question_is_no_answer(self):
        partial = json.dumps({"answers": {name: {"noul": 0.02} for name in triage.RISKS}})
        code, edits, events, _ = self.triage([issue(1)], partial)
        self.assertEqual((code, edits, events), (1, [], ["triage_infra_failure"]))

    def test_failed_label_is_reported_without_a_comment(self):
        code, _, events, _ = self.triage([issue(1)], answers(database=1), edit_code=1)
        self.assertEqual((code, events, self.comments), (1, ["triage_infra_failure"], []))

    def test_no_answer_means_no_label_and_the_rest_carries_on(self):
        for bad in (OSError("offline"), "not json", "{}", '{"answers": {}}', '{"answers": null}', '{"answers": {"database": {"noul": null}}}'):
            with self.subTest(bad=bad):
                code, edits, events, _ = self.triage([issue(1), issue(2)], bad, answers())
                self.assertEqual((code, edits), (1, [["2", *LOW]]))
                self.assertEqual(events, ["triage_infra_failure", "triage_complete"])

    def test_not_a_number_is_not_a_clear_no(self):
        self.assertEqual(self.triage([issue(1)], answers(secrets=float("nan")))[1], [["1", *HIGH]])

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
