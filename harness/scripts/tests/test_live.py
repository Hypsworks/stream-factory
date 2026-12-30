"""Tests for live.py: looking at the live site after a merge (issue #175). No internet."""
from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import build  # noqa: E402
import lib  # noqa: E402
import live  # noqa: E402
import page  # noqa: E402
import run  # noqa: E402

SITE, OLD = "https://site.example/", "https://site.example/old?a=1"
START = 1_700_000_000.0


class LiveTest(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        folder = Path(temporary.name)
        (folder / ".harness").mkdir()
        self.folder, self.settings = folder, folder / "site.env"
        self.settings.write_text(f"LIVE_URLS={SITE}=200 {OLD}=303\n", encoding="utf-8")
        self.now, self.asked, self.comments = START, [], []
        self.answers = {SITE: ["200"], OLD: ["303"]}  # one per try, the last one stays
        self.runs = [{"name": "deploy", "status": "completed", "conclusion": "success"}]
        self.pulls = [self.pull(8, 7, START + 1)]
        for where, name, value in (
                (lib, "REPO_CONFIG", str(self.settings)), (lib, "LOG_FILE", folder / ".harness" / "log.jsonl"),
                (live, "STATE", folder / ".harness" / "live.json"), (lib, "run", self.gh), (live, "answer", self.answer),
                (live.time, "time", lambda: self.now), (live.time, "sleep", mock.Mock()), (lib, "tell_about", mock.Mock())):
            patcher = mock.patch.object(where, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def pull(self, number, issue, merged, fork=False):
        return {"number": number, "headRefName": f"auto/issue-{issue}", "isCrossRepository": fork,
                "mergedAt": live.datetime.fromtimestamp(merged).astimezone().isoformat(), "mergeCommit": {"oid": "abc"}}

    def gh(self, cmd, **kwargs):
        if cmd[1:3] == ["issue", "comment"]:
            self.comments.append((cmd[3], cmd[5]))
            return SimpleNamespace(returncode=0, stdout="")
        said = (self.pulls if cmd[1] == "pr" else {"check_runs": self.runs} if "check-runs" in cmd[2] else {"statuses": []})
        return SimpleNamespace(returncode=0, stdout=json.dumps(said))

    def answer(self, url):
        self.asked.append(url)
        return self.answers[url].pop(0) if len(self.answers[url]) > 1 else self.answers[url][0]

    def rounds(self, *seconds):
        """A round at the start, so merges count from then, and one at each of these seconds after it."""
        for after in (0, *seconds):
            self.now = START + after
            live.check()
        return live.read(live.STATE)

    def test_right_is_only_logged_after_the_checks_had_time_to_show(self):
        self.rounds(60)
        self.assertEqual(self.asked, [])
        state = self.rounds(200, 300)
        self.assertEqual((self.asked, self.comments, state["last"]["ok"]), ([SITE, OLD], [], True))
        self.assertEqual(lib.issue_events("7")[-1]["event"], "live_ok")
        lib.tell_about.assert_not_called()

    def test_wrong_and_then_right_again_does_not_count(self):
        self.answers[SITE] = ["502", "200"]
        self.rounds(200, 230)
        self.assertEqual(len(self.asked), 2)  # not again before a minute has passed
        self.assertTrue(self.rounds(261)["last"]["ok"])
        self.assertEqual((self.asked, self.comments), ([SITE, OLD, SITE], []))

    def test_wrong_three_times_tells_once(self):
        self.answers[SITE] = ["500"]
        state = self.rounds(200, 261, 322, 400)
        self.assertEqual((self.asked.count(SITE), state["pending"], state["last"]["ok"]), (3, {}, False))
        (issue, text), = self.comments
        self.assertEqual(issue, "7")
        self.assertIn(f"{SITE} : expected 200, got 500", text)
        self.assertNotIn(OLD, text)
        self.assertNotIn("already wrong", text)
        self.assertIn("Undo this change", text)
        lib.tell_about.assert_called_once()

    def test_no_answer_counts_and_so_does_wrong_before(self):
        self.answers[SITE] = ["no answer (TimeoutError)"]
        live.before_review("7")
        self.assertEqual(self.asked.count(SITE), 3)
        self.rounds(200, 261, 322)
        self.assertIn("got no answer (TimeoutError) (already wrong before the review: no answer", self.comments[0][1])

    def test_failed_or_unfinished_checks_tell_even_with_right_answers(self):
        self.runs[0]["conclusion"] = "failure"
        self.rounds(200)
        self.assertIn("failed: deploy", self.comments[0][1])
        self.assertIn("expected 303, got 303", self.comments[0][1])
        self.pulls, self.runs = [self.pull(9, 6, START + 1)], [{"name": "slow", "status": "queued", "conclusion": None}]
        self.rounds(600)
        self.assertEqual(len(self.comments), 1)
        self.rounds(902)
        self.assertIn("did not finish in 15 minutes: slow", self.comments[1][1])

    def test_a_restart_while_waiting_loses_nothing(self):
        self.runs[0]["status"] = "in_progress"
        self.assertIn("8", self.rounds(200)["pending"])
        self.pulls, self.runs[0]["status"] = [], "completed"  # all that is left is what was written down
        self.assertTrue(self.rounds(300)["last"]["ok"])

    def test_without_the_setting_nothing_happens(self):
        self.settings.write_text("AUTO_MERGE=true\n", encoding="utf-8")
        with mock.patch.object(lib, "run") as gh:
            live.before_review("7")
            self.rounds(200)
        gh.assert_not_called()
        self.assertEqual((self.asked, live.STATE.exists(), lib.issue_events()), ([], False, []))

    def test_old_merges_and_forks_are_left_alone(self):
        self.pulls = [self.pull(3, 2, START - 100), self.pull(4, 2, START + 1, fork=True)]
        self.assertEqual(self.rounds(200)["pending"], {})

    def test_only_https_addresses_without_a_login(self):
        self.settings.write_text('LIVE_URLS="http://a.example/=200, https://u:p@a.example/=200 https://a.example/=303"', encoding="utf-8")
        good, bad = live.addresses()
        self.assertEqual((good, len(bad)), ({"https://a.example/": 303}, 2))

    def test_page_shows_the_last_check_and_the_note_is_not_a_persons_words(self):
        repos = {"site": {"cwd": self.folder, "env": {"HARNESS_REPO_CONFIG": str(self.settings)}}}
        self.assertIn("Not checked yet", page.live_part(repos))
        self.rounds(200)
        self.assertIn("All right", page.live_part(repos))
        comments = [{"viewerDidAuthor": True, "body": body} for body in (lib.STOP_NOTE, f"{lib.LIVE_HEADING}\n\nx")]
        with mock.patch.object(lib, "run", return_value=SimpleNamespace(stdout=json.dumps({"comments": comments}))):
            self.assertEqual(build.get_sent_back_feedback("7"), "")

    def test_a_round_looks_even_at_the_daily_limit(self):
        with mock.patch.object(run, "run_stage", return_value=SimpleNamespace(returncode=0)), \
             mock.patch.object(lib, "is_halted", return_value=False), mock.patch.object(lib, "is_paused", return_value=False), \
             mock.patch.object(lib, "daily_limit_reached", return_value=True), mock.patch.object(live, "check") as check:
            run.one_round({})
        check.assert_called_once()


class AnswerTest(unittest.TestCase):
    def test_a_redirect_is_not_followed_and_nothing_secret_is_sent(self):
        seen = []

        class Site(BaseHTTPRequestHandler):
            def do_GET(self):
                seen.append((self.path, self.headers.get("Authorization"), self.headers.get("Cookie")))
                self.send_response(303)
                self.send_header("Location", "/next")
                self.end_headers()

            log_message = lambda *args: None  # noqa: E731

        server = ThreadingHTTPServer(("127.0.0.1", 0), Site)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        with mock.patch.dict(os.environ, {"no_proxy": "*"}):
            self.assertEqual(live.answer(f"http://127.0.0.1:{server.server_port}/"), "303")
        self.assertEqual(seen, [("/", None, None)])


if __name__ == "__main__":
    unittest.main()
