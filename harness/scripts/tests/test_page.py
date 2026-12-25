#!/usr/bin/env python3
"""The page with what the factory is doing and what it used."""
from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import lib  # noqa: E402
import page  # noqa: E402


def line(event: str, issue: str = "7", ts: str = "2026-12-24T10:00:00Z", **extra) -> dict:
    return {"ts": ts, "event": event, "issue": issue, **extra}


CALL = {"stage": "build", "cost_usd": 0.5, "input_tokens": 10, "cache_write_tokens": 1000, "cache_read_tokens": 2000, "output_tokens": 300}
LOG = [line("claude_call", **CALL), line("build_complete"), line("verify_reject_retry"),
       line("build_complete"), line("verify_awaiting_merge", pr="https://github.com/me/site/pull/8"),
       line("build_complete", "9"), line("verify_awaiting_merge", "9"), line("triage_complete", "11", label="risk:low,state:ready")]


def issue(number: int, state: str, title: str = "Title", body: str = "") -> dict:
    return {"number": number, "title": title, "body": body, "url": f"https://github.com/me/site/issues/{number}",
            "labels": [{"name": f"state:{state}"}, {"name": "risk:low"}]}


class PageTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)
        (self.folder / ".harness").mkdir()
        self.log = self.folder / ".harness" / "log.jsonl"
        self.log.write_text("\n".join(map(json.dumps, LOG)) + '\n{"ts": "half a li', encoding="utf-8")
        (self.folder / "config.env").write_text("MAX_DAILY_CLAUDE_CALLS=100\nPAGE_HOST=factory.example\nTYPESAFE_API_KEY=secret-key", encoding="utf-8")
        (self.folder / "state.json").write_text(json.dumps(
            {"daily_claude_calls": 42, "date": f"{datetime.now(timezone.utc):%Y-%m-%d}"}), encoding="utf-8")
        self.github = {"issues": [], "open": set(), "merged": {"7", "2"}}
        self.working = []
        target = {"cwd": self.folder, "env": {"HARNESS_REPO_CONFIG": "/x/site.env"}}
        for where, name, value in ((lib, "CONFIG_FILE", self.folder / "config.env"), (lib, "STATE_FILE", self.folder / "state.json"),
                                   (lib, "HALT_FILE", self.folder / "halt.lock"), (page.run, "repo_targets", lambda: [target]),
                                   (page, "github", lambda repos: {"site": self.github}), (page, "running_now", lambda: self.working),
                                   (page.subprocess, "run", mock.Mock(return_value=mock.Mock(returncode=0)))):
            patcher = mock.patch.object(where, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def part(self, title: str) -> str:
        return page.page().split(f"<h2>{title}</h2>")[1].split("<h2>")[0]

    def test_a_job_is_counted_once_with_its_tries(self):
        seven, nine = page.jobs("site", page.read_log(self.folder))
        self.assertEqual((seven["builds"], seven["rejected"], seven["by_person"], seven["all"], seven["cost"]), (2, 1, 0, 3310, 0.5))
        self.assertEqual((nine["builds"], nine["finished"], nine["last"]), (1, True, "Approved, waits for a person"))
        again = page.jobs("site", [*LOG, line("build_complete"), line("verify_awaiting_merge", pr="8")])[0]
        self.assertEqual(again["pr"], "https://github.com/me/site/pull/8")  # a later try logs only the number
        self.assertEqual(again["by_person"], 1)

    def test_results_and_usage(self):
        self.assertIn("<dt>of those right the first time</dt><dd>50%</dd>", self.part("Results"))
        self.assertIn("<dt>changes merged</dt><dd>1</dd>", self.part("Results"))  # 2 was before this log
        self.assertIn("<dd>42 of 100</dd>", self.part("Token usage"))
        self.assertIn("$0.50", self.part("Token usage"))

    def test_yesterdays_count_is_not_todays(self):
        lib.STATE_FILE.write_text('{"daily_claude_calls": 100, "date": "2020-01-01"}', encoding="utf-8")
        self.assertEqual((page.calls_today(), page.factory_state({"MAX_DAILY_CLAUDE_CALLS": "100"})), (0, (True, "On")))

    def test_what_it_does_what_waits_for_you_and_the_queue(self):
        self.github["issues"] = [issue(3, "ready", "Working on it"), issue(7, "awaiting-merge"), issue(8, "needs-approval"),
                                 issue(12, "ready", body="After: #8, #1"), issue(13, "ready", "Free")]
        self.github["open"] = {"3", "7", "8", "12", "13"}
        self.working.append(("site", "3", "Building", 130))
        self.assertIn("Working on it", self.part("Working on"))
        self.assertIn("for 2 min", self.part("Working on"))
        self.assertNotIn("The plan", self.part("Working on"))
        (self.folder / ".harness" / "plans.json").write_text(json.dumps({"3": {"text": "Newest plan", "ts": "2026-12-24T10:00:00Z"}}), encoding="utf-8")
        self.assertIn("Newest plan", self.part("Working on"))
        self.assertIn('<a href="https://github.com/me/site/pull/8">Ready to merge</a>', self.part("Waiting for you"))
        self.assertIn('<a href="/issue/site/8">8. Title</a>', self.part("Waiting for you"))
        self.assertIn("Needs your OK to start", self.part("Waiting for you"))
        queue = self.part("In the queue")
        self.assertIn("<td>After 8</td>", queue)  # 1 is closed
        self.assertIn("Next in line", queue)
        self.assertNotIn("Working on it", queue)

    def test_off_and_why(self):
        lib.HALT_FILE.write_text("site: <too many rejects>", encoding="utf-8")
        self.assertIn('<p class="off">Off: site: &lt;too many rejects&gt;</p>', page.page())

    def test_titles_are_text_and_only_github_is_linked(self):
        self.github["issues"] = [{**issue(5, "ready", "<script>x</script>"), "url": "javascript:x"}]
        shown = page.page()
        self.assertIn("&lt;script&gt;x", shown)
        self.assertNotIn("<script", shown)
        self.assertNotIn("javascript:", shown)
        self.assertNotIn("secret-key", shown)

    def test_github_down_is_said_and_the_rest_still_shows(self):
        self.github = None
        self.assertIn("Could not read GitHub for: site", page.page())
        self.assertIn("$0.50", page.page())

    def test_nothing_happened_yet(self):
        self.log.unlink()
        self.assertIn("Nothing yet.", page.page())

    def test_only_answers_to_its_own_names(self):
        server = page.ThreadingHTTPServer(("127.0.0.1", 0), page.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        for host, path, code in (("localhost:8791", "/", 200), ("127.0.0.1", "/", 200), ("factory.example", "/", 200), ("evil.example", "/", 403), ("", "/", 403), ("localhost", "/x", 404)):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            connection.request("GET", path, headers={"Host": host})
            self.assertEqual(connection.getresponse().status, code, (host, path))
            connection.close()



class ActionTest(unittest.TestCase):
    """What a person can do on the page of one issue. `gh` is a stand-in."""

    def setUp(self):
        self.issue = {**issue(7, "awaiting-merge", "<b>Title</b>", "Do <i>it</i>"), "state": "OPEN",
                      "comments": [{"author": {"login": "x"}, "body": "<script>1</script>", "createdAt": "2026-12-24T10:00:00Z"}]}
        self.pull = {"number": 8, "url": "https://github.com/me/site/pull/8", "state": "OPEN", "headRefOid": "abc", "mergeable": "MERGEABLE",
                     "statusCheckRollup": [{"conclusion": "SUCCESS"}], "additions": 1, "deletions": 2, "changedFiles": 3}
        self.done = []
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        config = Path(folder.name) / "config.env"
        config.write_text("PAGE_HOST=factory.example", encoding="utf-8")
        for where, name, value in ((page, "gh", self.gh), (lib, "CONFIG_FILE", config),
                                   (page.run, "repo_targets", lambda: [{"cwd": folder.name, "env": {"HARNESS_REPO_CONFIG": "/x/site.env"}}])):
            patcher = mock.patch.object(where, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def gh(self, target, *args, said=""):
        if args[1] == "view":
            return json.dumps(self.issue if args[0] == "issue" else self.pull)
        if args[1] == "diff":
            return "+<script>"
        if args[1] == "list":
            return "[]"  # nothing merged
        self.done.append((*args, said))
        return "https://github.com/me/site/issues/21\n"

    def act(self, action, state, **form):
        self.issue["labels"] = [{"name": f"state:{state}"}, {"name": "risk:low"}]
        page.act({}, "7", {"action": action, "seen": state, **form})
        return self.done

    def refused(self, action, state, **form):
        with self.assertRaises(page.Refused):
            self.act(action, state, **form)
        self.assertEqual(self.done, [])

    def test_approve_and_hold_change_only_the_state(self):
        self.act("start", "needs-approval")
        self.act("hold", "ready")
        self.assertEqual(self.done, [("issue", "edit", "7", "--remove-label=state:needs-approval", "--add-label=state:ready", ""),
                                     ("issue", "edit", "7", "--remove-label=state:ready", "--add-label=state:needs-approval", "")])

    def test_first_in_the_queue_and_back(self):
        self.act("first", "ready")
        self.assertEqual(self.done.pop(), ("issue", "edit", "7", "--add-label=queue:first", ""))
        self.issue["labels"].append({"name": "queue:first"})
        page.act({}, "7", {"action": "first", "seen": "ready"})
        self.assertEqual(self.done, [("issue", "edit", "7", "--remove-label=queue:first", "")])

    def test_sent_back_with_the_words_before_the_label(self):
        self.act("back", "awaiting-merge", text="-Make it blue")
        self.assertEqual(self.done[0], ("issue", "comment", "7", "--body-file", "-", "-Make it blue"))
        self.assertIn("--add-label=state:ready", self.done[1])

    def test_not_sent_back_without_a_word(self):
        self.refused("back", "awaiting-merge", text="  ")

    def test_merges_exactly_the_code_on_the_page(self):
        self.act("merge", "awaiting-merge", sure="yes", head="abc")
        self.assertEqual(self.done, [("pr", "merge", "8", "--squash", "--match-head-commit", "abc", "")])

    def test_no_merge_without_the_tick(self):
        self.refused("merge", "awaiting-merge", head="abc")

    def test_no_merge_with_a_bad_running_or_unknown_check_or_a_clash(self):
        for change in ({"statusCheckRollup": [{"conclusion": "FAILURE"}]}, {"statusCheckRollup": [{"conclusion": "", "status": "QUEUED"}]},
                       {"statusCheckRollup": [{"state": "ERROR"}]}, {"mergeable": "UNKNOWN"}, {"mergeable": "CONFLICTING"}, {"state": "MERGED"}):
            before, self.pull = self.pull, {**self.pull, **change}
            self.refused("merge", "awaiting-merge", sure="yes", head="abc")
            self.pull = before

    def test_nothing_while_the_factory_works_or_when_it_does_not_fit(self):
        for action, state in (("close", "in-progress"), ("back", "in-review"), ("merge", "ready"), ("start", "awaiting-merge"), ("", "ready")):
            self.refused(action, state, sure="yes", head="abc", text="x")

    def test_nothing_when_the_issue_changed_since(self):
        self.refused("hold", "ready", seen="needs-approval")
        self.issue["state"] = "CLOSED"
        self.refused("start", "needs-approval")

    def test_the_page_shows_text_as_text(self):
        shown = page.issue_page("site", "7", {})
        self.assertNotIn("<script", shown)
        self.assertNotIn("<i>it", shown)
        self.assertIn('name="head" value="abc"', shown)
        self.pull["statusCheckRollup"] = [{"conclusion": "FAILURE"}]
        shown = page.issue_page("site", "7", {})
        self.assertNotIn('value="merge"', shown)
        self.assertIn("test build", shown)

    def test_over_http(self):
        server = page.ThreadingHTTPServer(("127.0.0.1", 0), page.Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)

        def post(path, body, host="localhost:8791", origin="http://localhost:8791"):
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=10)
            connection.request("POST", path, body, {"Host": host, **({"Origin": origin} if origin else {})})
            answer = connection.getresponse()
            connection.close()
            return answer.status, answer.getheader("Location")

        self.issue["labels"] = [{"name": "state:ready"}]
        hold = "action=hold&seen=ready"
        for origin in ("https://evil.example", "null", None, "http://localhost:3000"):
            self.assertEqual(post("/issue/site/7", hold, origin=origin)[0], 403, origin)
        self.assertEqual(post("/issue/site/7", hold, host="evil.example", origin="http://evil.example")[0], 403)
        self.assertEqual((post("/issue/other/7", hold)[0], post("/", hold)[0]), (404, 404))
        self.assertEqual(post("/new", "repo=other&title=A&text=B")[0], 409)
        self.assertEqual(self.done, [])
        self.assertEqual(post("/issue/site/7", hold, "factory.example", "https://factory.example"), (303, "/issue/site/7"))
        self.assertEqual(post("/new", "repo=site&title=--web&text=One%0D%0ATwo"), (303, "/issue/site/21"))
        self.assertEqual(self.done[1], ("issue", "create", "--title=--web", "--body-file", "-", "One\nTwo"))


class UndoTest(unittest.TestCase):
    """The undo button, with real git and a stand-in for GitHub."""

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.origin, self.clone = Path(folder.name) / "origin.git", Path(folder.name) / "clone"
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.com", "GIT_COMMITTER_NAME": "t",
               "GIT_COMMITTER_EMAIL": "t@example.com", "GIT_CONFIG_GLOBAL": os.devnull, "HARNESS_REPO_CONFIG": "/x/site.env"}
        self.env = env
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True, env=env)
        subprocess.run(["git", "clone", "-q", str(self.origin), str(self.clone)], check=True, env=env, capture_output=True)
        self.git("checkout", "-q", "-b", "main")
        self.commit({"page.txt": "old\n"})
        self.git("push", "-q", "origin", "main")
        self.target = {"cwd": self.clone, "env": env}
        self.issue = {**issue(7, "x"), "state": "CLOSED", "labels": [], "comments": []}
        self.undos, self.merges, self.bodies = [], [self.listed(8, "MERGED")], []
        patcher = mock.patch.object(page, "gh", self.gh)
        patcher.start()
        self.addCleanup(patcher.stop)

    def git(self, *args) -> str:
        return subprocess.run(["git", *args], cwd=self.clone, env=self.env, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict[str, str]) -> str:
        for name, text in files.items():
            (self.clone / name).parent.mkdir(exist_ok=True)
            (self.clone / name).write_text(text, encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "work")
        return self.git("rev-parse", "HEAD")

    def merged(self, how: str, updated: bool = False) -> None:
        """Two commits, merged like GitHub does. Updated: with the newest main merged into the branch in between."""
        self.git("checkout", "-q", "-b", "auto/issue-7")
        self.env["GIT_AUTHOR_DATE"] = "2026-12-01T10:00:00Z"
        self.commit({"page.txt": "new\n"})
        if updated:
            self.git("checkout", "-q", "main")
            self.env["GIT_AUTHOR_DATE"] = "2026-12-02T10:00:00Z"
            self.commit({"later.txt": "first\n"})
            self.git("checkout", "-q", "auto/issue-7")
            self.env["GIT_AUTHOR_DATE"] = "2026-12-03T10:00:00Z"
            self.git("merge", "-q", "--no-edit", "main")
        self.env["GIT_AUTHOR_DATE"] = "2026-12-04T10:00:00Z"
        self.commit({"migrations/1.sql": "create\n"})
        del self.env["GIT_AUTHOR_DATE"]
        self.git("push", "-q", "origin", "HEAD:refs/pull/8/head")
        self.git("checkout", "-q", "main")
        self.env["GIT_COMMITTER_NAME"] = "GitHub"  # so a rebased commit is never the same one
        if how == "by hand":
            self.git("merge", "-q", "--ff-only", "auto/issue-7")
        elif how == "part of it":  # the rest was in main already
            self.git("cherry-pick", "auto/issue-7")
        elif how == "squash":
            self.git("merge", "-q", "--squash", "auto/issue-7")
            self.git("commit", "-q", "-m", "squashed")
        elif how == "merge":
            self.git("merge", "-q", "--no-ff", "--no-edit", "auto/issue-7")
        else:
            self.git("cherry-pick", *self.git("rev-list", "--reverse", "--no-merges", "main..auto/issue-7").split())
        self.pull = {"url": "https://github.com/me/site/pull/8", "title": "Change it",
                     "mergeCommit": {"oid": self.git("rev-parse", "HEAD")}}
        self.git("push", "-q", "origin", "main")

    def gh(self, target, *args, said=""):
        if args[:2] == ("issue", "view"):
            return json.dumps(self.issue)
        if args[:2] == ("pr", "view"):
            return json.dumps(self.pull)
        if args[:2] == ("pr", "list"):
            # Like the real one: by branch name only, newest first, 30 unless asked for more, only the fields asked for.
            option = dict(zip(args[2::2], args[3::2]))
            found = {"undo/pr-8": self.undos, "auto/issue-7": self.merges}[option["--head"]]
            return json.dumps([{key: pull[key] for key in option["--json"].split(",")} for pull in found[:int(option.get("--limit", 30))]])
        self.assertEqual(args[:6], ("pr", "create", "--head", "undo/pr-8", "--base", "main"))
        self.bodies.append(said)
        self.undos.insert(0, self.listed(9, "OPEN"))
        return ""

    def listed(self, number: int, state: str, fork: bool = False) -> dict:
        return {"number": number, "url": f"https://github.com/me/site/pull/{number}", "state": state, "isCrossRepository": fork}

    def press(self, **form):
        page.act(self.target, "7", {"action": "undo", "seen": "CLOSED ", "pull": "8", "sure": "yes", **form})

    def there(self, *args) -> str:
        return subprocess.run(["git", *args], cwd=self.origin, env=self.env, capture_output=True, text=True).stdout

    def check_undone(self, how: str, updated: bool = False):
        self.merged(how, updated)
        self.commit({"later.txt": "kept\n"})
        self.git("push", "-q", "origin", "main")
        self.git("checkout", "-q", "-b", "auto/issue-9")  # a job at work, with a file not yet committed
        (self.clone / "half.txt").write_text("x", encoding="utf-8")
        before = (self.there("rev-parse", "main"), self.git("rev-parse", "HEAD"), self.git("status", "--porcelain"))
        self.press()
        self.assertEqual((self.there("rev-parse", "main"), self.git("rev-parse", "HEAD"), self.git("status", "--porcelain")), before)
        self.assertEqual(self.there("ls-tree", "-r", "--name-only", "undo/pr-8").split(), ["later.txt", "page.txt"])
        self.assertEqual(self.there("show", "undo/pr-8:page.txt"), "old\n")
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)

    def test_a_squash_is_undone(self):
        self.check_undone("squash")
        for words in ("/pull/8", "/issues/7", "does not bring back data", "database changes, uploads or settings", "`migrations/1.sql`"):
            self.assertIn(words, self.bodies[0])
        self.assertNotIn("`page.txt`", self.bodies[0])

    def test_a_merge_commit_is_undone(self):
        self.check_undone("merge")

    def test_every_commit_of_a_rebase_is_undone(self):
        self.check_undone("rebase")

    def test_every_commit_of_a_rebase_is_undone_when_main_was_merged_into_the_branch(self):
        self.check_undone("rebase", updated=True)

    def test_a_squash_is_undone_when_main_was_merged_into_the_branch(self):
        self.check_undone("squash", updated=True)

    def test_a_merge_commit_is_undone_when_main_was_merged_into_the_branch(self):
        self.check_undone("merge", updated=True)

    def check_refused_as_uncertain(self, how: str):
        self.merged(how)
        with self.assertRaisesRegex(page.Refused, "not certain which commits"):
            self.press()
        self.assertEqual((self.there("branch", "--list", "undo/*"), self.bodies), ("", []))
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)

    def test_refused_when_only_some_commits_are_found_in_main(self):
        self.check_refused_as_uncertain("part of it")

    def test_refused_when_the_branch_was_put_on_main_by_hand(self):
        self.check_refused_as_uncertain("by hand")

    def test_a_clash_pushes_nothing_and_names_the_files(self):
        self.merged("squash")
        self.commit({"page.txt": "newer\n"})
        self.git("push", "-q", "origin", "main")
        with self.assertRaisesRegex(page.Refused, "These files clash: page.txt$"):
            self.press()
        self.assertEqual((self.there("branch", "--list", "undo/*"), self.bodies), ("", []))
        self.assertEqual(self.git("worktree", "list").count("\n"), 0)

    def test_pressing_twice_makes_one_and_the_page_links_to_it(self):
        self.merged("squash")
        shown = page.issue_page("site", "7", self.target)
        self.assertIn("Undo this change</button>", shown)
        self.assertIn('name="sure" value="yes" required', shown)
        self.press()
        self.press()
        self.assertEqual(len(self.bodies), 1)
        shown = page.issue_page("site", "7", self.target)
        self.assertIn('href="https://github.com/me/site/pull/9"', shown)
        self.assertNotIn("Undo this change</button>", shown)

    def test_a_fork_with_the_name_of_the_undo_branch_is_not_the_undo(self):
        self.merged("squash")
        self.undos = [self.listed(66, "OPEN", fork=True), self.listed(65, "MERGED", fork=True)]
        shown = page.issue_page("site", "7", self.target)
        self.assertIn("Undo this change</button>", shown)
        self.assertNotIn("/pull/66", shown)
        self.press()
        self.assertEqual(len(self.bodies), 1)
        self.undos = [*(self.listed(100 + n, "OPEN", fork=True) for n in range(40)), *self.undos]
        self.assertIn('href="https://github.com/me/site/pull/9"', page.issue_page("site", "7", self.target))
        self.press()
        self.assertEqual(len(self.bodies), 1)

    def test_a_merged_fork_with_the_name_of_the_issues_branch_is_not_its_change(self):
        self.merged("squash")
        self.merges.insert(0, self.listed(66, "MERGED", fork=True))
        self.assertIn('name="pull" value="8"', page.issue_page("site", "7", self.target))
        with self.assertRaises(page.Refused):
            self.press(pull="66")
        self.press()
        self.assertIn("/pull/8", self.bodies[0])
        self.merges.pop()
        self.undos = []
        self.assertNotIn("Undo this change", page.issue_page("site", "7", self.target))

    def test_an_undo_closed_without_merging_can_be_made_again(self):
        self.merged("squash")
        self.press()
        self.undos = [self.listed(9, "CLOSED")]
        self.commit({"later.txt": "kept\n"})
        self.git("push", "-q", "origin", "main")
        self.press()
        self.assertEqual(len(self.bodies), 2)
        self.assertEqual(self.there("ls-tree", "-r", "--name-only", "undo/pr-8").split(), ["later.txt", "page.txt"])

    def test_refused_without_the_tick_or_after_a_change(self):
        self.merged("squash")
        for form in ({"sure": ""}, {"seen": "OPEN "}, {"seen": "CLOSED ready"}, {"pull": "6"}):
            with self.assertRaises(page.Refused, msg=form):
                self.press(**form)
        self.assertEqual((self.there("branch", "--list", "undo/*"), self.bodies), ("", []))


if __name__ == "__main__":
    unittest.main()
