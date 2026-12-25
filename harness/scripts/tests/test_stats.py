#!/usr/bin/env python3
"""The numbers across jobs, and the question after every ten of them (issue #117)."""
from __future__ import annotations

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import build  # noqa: E402
import lib  # noqa: E402
import run  # noqa: E402
import stats  # noqa: E402

CONFIG = {"MAX_DAILY_CLAUDE_CALLS": "9", **{f"{k}_INTERVAL_SECONDS": "0" for k in ("SCAN", "TRIAGE", "BUILD", "TUNER")}}


def event(name: str, issue="1", minute=0, **extra) -> dict:
    return {"ts": f"2026-01-01T{minute // 60:02}:{minute % 60:02}:00Z", "event": name, "issue": str(issue), **extra}


class StatsTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        for target, name, value in ((lib, "STATE_FILE", self.folder / "state.json"), (lib, "HALT_FILE", self.folder / "halt.lock"),
                                    (lib, "LOG_FILE", self.folder / "log.jsonl"), (lib, "run", self.command),
                                    (lib, "REPO", ""), (run, "REPOS_DIR", self.folder / "repos")):
            patcher = mock.patch.object(target, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)
        lib.STATE_FILE.write_text("{}", encoding="utf-8")
        self.answer, self.fails, self.prompts, self.gh = "Run the linter.", False, [], []

    def command(self, cmd, **kwargs):
        if cmd[0] == "claude":
            self.prompts.append(cmd[2])
            return SimpleNamespace(returncode=int(self.fails), stdout=self.answer, stderr="")
        self.gh.append(cmd)
        return SimpleNamespace(returncode=0, stdout="[]", stderr="")

    def finish(self, count: int):
        for number in range(1, count + 1):
            lib.log_event("verify_awaiting_merge", number)

    def comments(self):
        return [c[-1] for c in self.gh if c[1:3] == ["issue", "comment"]]

    def test_numbers_of_a_job_sent_back(self):
        job = stats.measure([
            event("claude_call", stage="build", cost_usd=1.0), event("build_complete"),
            event("verify_reject_retry", reason="REASON: wrong"), event("build_complete"),
            event("verify_reject_retry", reason="REASON: the test suite fails on this branch:"), event("build_complete"),
            event("verify_awaiting_merge", minute=10), event("job_worked", minute=10, seconds=600),
            event("work_started", minute=130), event("claude_call", minute=150, stage="build", cost_usd=0.5),
            event("build_complete", minute=150), event("verify_awaiting_merge", minute=160),
            event("job_worked", minute=160, seconds=1800), event("closed_by_person", minute=220),
            event("claude_call", stage="numbers", cost_usd=9.0)])
        self.assertEqual(job, {"right": False, "reviewer": 1, "person": 1, "safety": 1, "cost": 1.5, "minutes": 40, "waited": 3.0})

    def test_a_gate_send_back_counts_as_a_safety_check_not_the_reviewer(self):
        reason = "REASON: gate check failed: no test file changed"
        job = stats.measure([event("verify_reject_retry", reason=reason), event("verify_reject_final", reason=reason)])
        self.assertEqual((job["reviewer"], job["safety"]), (0, 2))

    def test_old_lines_without_fingerprint_or_cost(self):
        old = [json.dumps(event("build_complete")), json.dumps(event("verify_approve")), "half a li", ""]
        lib.LOG_FILE.write_text("\n".join(old), encoding="utf-8")
        lib.log_event("claude_call", "2", {"stage": "build", "cost_usd": 2.0})
        lib.log_event("verify_reject_gate", "2")
        with redirect_stdout(io.StringIO()) as out:
            stats.main()
        said = out.getvalue().splitlines()
        self.assertIn("this repo: 2 finished, 1 right the first time", said[0])
        self.assertIn("1 by a safety check. Per job: cost $2.00, working minutes not logged", said[1])
        self.assertRegex(said[2], "version before: 1 finished.*cost not logged")
        self.assertIn(f"version {lib.VERSION}: 1 finished", said[3])
        self.assertRegex(lib.VERSION, "^[0-9a-f]{8}$")

    def test_a_job_that_only_started_is_not_counted(self):
        started = [event("work_started", n) for n in (7, 42, 42)]
        jobs = stats.finished_jobs({"": [*started, event("verify_approve", 1)]})
        self.assertEqual([job["issue"] for job in jobs], ["1"])

    def test_nine_jobs_ask_nothing_and_ten_ask_once_about_all_repos(self):
        for name, count in (("mine", 4), ("secret-site", 5)):
            (self.folder / name / ".git").mkdir(parents=True)
            (self.folder / name / ".harness").mkdir()
            (self.folder / "repos").mkdir(exist_ok=True)
            (self.folder / "repos" / f"{name}.env").write_text(f"REPO_DIR={self.folder / name}", encoding="utf-8")
            (self.folder / name / ".harness" / "log.jsonl").write_text(
                "".join(json.dumps(event("verify_approve", n)) + "\n" for n in range(1, count + 1)), encoding="utf-8")
        with mock.patch.object(lib, "LOG_FILE", self.folder / "mine" / ".harness" / "log.jsonl"), \
             mock.patch.object(lib, "REPO", "mine"), mock.patch.object(lib, "REPO_CONFIG", str(self.folder / "repos" / "mine.env")):
            stats.ask_after_ten("4", CONFIG)
            self.assertEqual(self.prompts, [])
            lib.log_event("verify_awaiting_merge", "10")
            stats.ask_after_ten("10", CONFIG)
            stats.ask_after_ten("10", CONFIG)
        self.assertEqual((len(self.prompts), lib.get_counter("daily_claude_calls")), (1, 1))
        [comment] = self.comments()
        self.assertTrue(comment.startswith(f"{lib.NUMBERS_HEADING}\n\nRun the linter."))
        self.assertIn("all together: 10 finished, 10 right", comment)
        self.assertIn("Too few jobs to tell", comment)
        self.assertNotIn("secret-site", comment + self.prompts[0])
        self.assertIn(["gh", "issue", "edit", "10", "--add-label", "factory:lesson"], self.gh)

    def test_nothing_gets_no_label_and_a_failing_call_is_only_logged(self):
        self.answer = "NOTHING."
        self.finish(10)
        stats.ask_after_ten("10", CONFIG)
        self.assertTrue(self.comments()[0].startswith(f"{lib.NUMBERS_HEADING}\n\nNothing."))
        self.assertFalse(any("--add-label" in c for c in self.gh))
        lib.LOG_FILE.unlink()
        self.fails, self.prompts, self.gh = True, [], []
        self.finish(10)
        stats.ask_after_ten("10", CONFIG)
        stats.ask_after_ten("10", CONFIG)
        self.assertEqual((len(self.prompts), self.comments(), lib.is_halted()), (1, [], False))
        self.assertEqual(lib.issue_events("10")[-1]["event"], "numbers_failed")

    def test_better_worse_or_too_few_to_tell(self):
        def ten(right, cost):
            return [{"right": n < right, "cost": cost, "minutes": None} for n in range(10)]
        self.assertEqual(stats.compare(ten(4, 1.0) + ten(8, 2.0)), [
            "- Right the first time: better (4 of 10, now 8).", "- Cost: worse.",
            "- Working minutes: too few jobs to tell."])
        self.assertIn("too few jobs to tell", stats.compare(ten(7, 1.0) + ten(8, 1.0))[0])

    def test_the_numbers_are_not_taken_for_a_persons_words(self):
        bodies = (f"{lib.READY_NOTE}: #5", "Make it blue", f"{lib.NUMBERS_HEADING}\n\nNothing.")
        reply = json.dumps({"comments": [{"body": body, "viewerDidAuthor": True} for body in bodies]})
        with mock.patch.object(lib, "run", return_value=SimpleNamespace(returncode=0, stdout=reply)):
            self.assertEqual(build.get_sent_back_feedback("7"), "Make it blue")

    def test_a_round_logs_its_time_and_asks(self):
        self.finish(9)
        with mock.patch.object(run, "run_stage", return_value=SimpleNamespace(returncode=0)), \
             mock.patch.object(run, "tidy_merged"), mock.patch.object(run, "next_issue", return_value="10"), \
             mock.patch.object(run, "resume_review", lambda issue: lib.log_event("verify_approve", issue) or True):
            run.one_round(CONFIG, "10")
        self.assertIn("job_worked", [e["event"] for e in lib.issue_events("10")])
        self.assertEqual(len(self.prompts), 1)


def review(issue, score=None, rejected=False, back=False) -> list[dict]:
    """The log lines of one review with Jev."""
    lines = [event("jev_review", issue, doubts={} if score is None else {"Secret requirement": score, "other": 0.49}),
             event("claude_call", issue, stage="verify", cost_usd=0.5),
             event("verify_reject_retry" if rejected else "verify_awaiting_merge", issue, reason="REASON: wrong")]
    return lines + ([event("work_started", issue), event("build_complete", issue)] if back else [])


def many(count: int, start=0, **how) -> list[dict]:
    return [line for n in range(start, start + count) for line in review(n, **how)]


class ReviewsTest(unittest.TestCase):
    def report(self, events):
        return stats.review_report({"secret-site": events})

    def test_each_cell_of_both_tables(self):
        kinds = [(1, {"score": 0.05, "rejected": True}), (2, {"rejected": True}), (1, {"score": 0.1, "back": True}),
                 (2, {"score": 0.3}), (2, {"back": True}), (2, {})]
        events, start = [], 0
        for count, how in kinds:
            events += many(count, start, **how)
            start += count
        said = self.report(events)
        for row in ("Reviews with Jev: 10", "| The reviewer rejected it | 3 | 1 | 2 |",
                    "| The reviewer approved it | 7 | 3 | 4 |", "| A person sent it back after an approval | 3 | 1 | 2 |",
                    "| below 0.1 | 1 | 0 | 0 |", "| 0.1 to 0.3 | 0 | 1 | 1 |", "| 0.3 to 0.5 | 0 | 2 | 0 |",
                    "Average cost of a review: $0.50"):
            self.assertIn(row, said)
        self.assertNotRegex(said, "(?i)secret")

    def test_too_few_until_thirty(self):
        self.assertIn("Too few to tune on: 29 reviews", self.report(many(29, score=0.2)))
        self.assertNotIn("Too few", self.report(many(30, score=0.2)))

    def test_each_of_the_sentences(self):
        for events, sentence in (
                (many(15, score=0.2, rejected=True) + many(15, 15, score=0.2), "Doubts help: 15 of 30"),
                (many(14, score=0.2, rejected=True) + many(16, 14, score=0.2), "Doubts are mostly noise: 14 of 30"),
                (many(6, back=True) + many(24, 6, score=0.2), "Approvals are often sent back: a person sent back 6 of 30."),
                (many(30), "Jev has doubted nothing")):
            self.assertIn(sentence, self.report(events))

    def test_no_answer_from_jev(self):
        failed = event("jev_infra_failure")
        lines = review(1)[1:]
        said = self.report([failed, *lines, failed, *review(2, score=0.2)])  # the second kept its answer
        self.assertIn("Reviews where Jev gave no answer: 1", said)
        self.assertIn("Reviews with Jev: 1\n", said)

    def test_what_is_not_a_review_or_not_sent_back(self):
        jev, call = review(1)[:2]
        said = self.report([
            jev, call, event("verify_error", reason="verifier did not run"),
            jev, call,  # stopped here, then reviewed again
            event("work_started"), event("verify_reject_retry", reason="REASON: the test suite fails"),
            event("build_complete")])
        self.assertIn("Reviews with Jev: 0", said)
        self.assertIn("Average cost of a review: not logged", said)

    def test_old_lines_and_approved_but_not_merged(self):
        old = [{"ts": "2026-01-01T00:00:00Z", "event": name, "issue": "1", **extra} for name, extra in (
            ("jev_review", {"doubts": {"It is blue": 0.2}}),
            ("verify_error", {"reason": "Jev and the reviewer disagree on whether it does what was asked, so it was not merged"}),
            ("claude_call", {"stage": "build"}), ("build_complete", {}))]
        with tempfile.TemporaryDirectory() as folder:
            log = Path(folder) / "log.jsonl"
            log.write_text("\n".join(map(json.dumps, old)) + "\nhalf a li", encoding="utf-8")
            with mock.patch.object(lib, "LOG_FILE", log), mock.patch.object(run, "REPOS_DIR", Path(folder) / "none"), \
                 mock.patch.object(sys, "argv", ["stats.py", "--reviews"]), redirect_stdout(io.StringIO()) as out:
                stats.main()
        self.assertIn("| A person sent it back after an approval | 1 | 1 | 0 |", out.getvalue())


if __name__ == "__main__":
    unittest.main()
