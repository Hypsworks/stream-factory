#!/usr/bin/env python3
"""TAKEOVER.md (#164) is read when something is wrong, so what it names must exist in the code."""
from __future__ import annotations

import re
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import lib
import run

HARNESS = Path(__file__).resolve().parents[2]


def read(name: str) -> str:
    return (HARNESS / name).read_text(encoding="utf-8")


class TakeoverTest(unittest.TestCase):
    def setUp(self):
        self.page = read("TAKEOVER.md")

    def test_readme_links_to_it_near_the_top_and_does_not_repeat_it(self):
        readme = read("README.md")
        self.assertIn("](TAKEOVER.md)", "\n".join(readme.splitlines()[:12]))
        self.assertNotIn("## Stopping it", readme)

    def test_it_starts_with_stopping_and_checking_that_it_stopped(self):
        first = self.page.split("\n## ")[1]
        for part in ("factory off", "systemctl stop stream-factory-page", "factory status", "ps -u factory"):
            self.assertIn(part, first)

    def test_factory_commands_services_and_paths_exist(self):
        command = read("service/factory")
        known = re.search(r"usage: factory ([a-z|]+)", command)[1].split("|")
        used = re.findall(r"(?:^|`)factory (\w+)", self.page, re.MULTILINE)
        self.assertTrue(used)
        self.assertEqual(set(used) - set(known), set())
        for service in re.findall(r"systemctl \w+ (stream-factory[\w-]*)", self.page):
            self.assertTrue((HARNESS / "service" / f"{service}.service").is_file(), service)
        for script in re.findall(r"/opt/test-harness/harness/(service/[\w.-]+)", self.page):
            self.assertTrue((HARNESS / script).is_file(), script)
        self.assertIn("WorkingDirectory=/home/factory/factory", read("service/stream-factory.service"))
        self.assertIn("LOCK=/home/factory/factory/.harness/halt.lock", command)

    def test_what_it_says_you_will_see_is_what_the_code_says(self):
        command, build, page = read("service/factory"), read("scripts/build.py"), read("scripts/page.py")
        for text, code in (("turned off by hand", command), ("The factory is stopping.", command),
                           ("The factory is OFF", command), ("The factory is ON.", command),
                           ("It was off, so this version has not been started yet.", command),
                           ("harness: leftovers from issue ", build), ("=== work: issue #", read("scripts/run.py")),
                           ("work_started", read("scripts/run.py")), ("factory-review-", read("scripts/verify.py")),
                           ("Latest events", page), ("Waiting for you", page),
                           ("Undo this change", page), ("The pull request that undoes this change", page),
                           ("Prepare a pull request that takes this change back out", page), ("8791", page)):
            self.assertIn(text, " ".join(self.page.split()))
            self.assertIn(text, code)

    def test_labels_and_settings_exist(self):
        with mock.patch.object(lib, "run") as called:
            run.create_labels()
        created = {call.args[0][3] for call in called.call_args_list}
        given = re.findall(r"--(?:add-|remove-)?label[ =]\"?([\w:,-]+)", self.page)
        self.assertGreaterEqual(len(given), 3)
        used = {label for labels in given for label in labels.split(",")} | set(re.findall(r"state:[a-z-]+", self.page))
        self.assertEqual(used - created, set())  # gh refuses a label the repo doesn't have
        example = read("config.env.example")
        for name in ("AUTO_MERGE", "TYPESAFE_API_KEY", "DISCORD_WEBHOOK", "PAGE_HOST"):
            self.assertIn(name, self.page)
            self.assertIn(name, example)

    def test_each_task_says_what_you_should_see(self):
        tasks = re.findall(r"^## \d\. .*?(?=^## )", self.page, re.MULTILINE | re.DOTALL)
        self.assertEqual(len(tasks), 6)
        for task in tasks:
            self.assertIn("**You should see**", " ".join(task.split()), task.splitlines()[0])

    def test_undoing_starts_the_page_first_and_says_how_to_merge(self):
        undo = self.page.split("\n## 5. ")[1].split("\n## ")[0]
        start = undo.index("systemctl start stream-factory-page")  # section 1 stopped it
        self.assertLess(start, undo.index("http://localhost:8791/issue/"))
        self.assertIn("gh pr merge U", undo)

    def part(self, heading: str) -> str:
        return self.page.split(f"\n## {heading}")[1].split("\n## ")[0]

    def test_a_branch_held_by_a_cut_off_review_is_freed_before_finishing_or_dropping(self):
        text = self.part("4. ")
        self.assertLess(text.index("git worktree remove --force"), text.index("**Finish it.**"))
        self.assertLess(text.index("**Finish it.**"), text.index("**Or drop it.**"))

    def test_starting_again_has_every_command_also_for_a_factory_started_by_hand(self):
        text = self.part("6. ")
        for command in ("git stash push -u", "gh issue edit N --add-label state:ready --remove-label state:in-progress",
                        "factory on", "systemctl start stream-factory-page", "rm .harness/halt.lock"):
            self.assertIn(command, text)
        started = re.search(r"python3 (/\S+/run\.py)", text)[1]
        self.assertIn(f"ExecStart=/usr/bin/python3 {started}\n", read("service/stream-factory.service"))
        self.assertIn('print("OK")', read("scripts/overseer.py"))

    def test_each_login_says_where_to_withdraw_it(self):
        text = self.part("If a login may have leaked")
        for place in ("github.com/settings/applications", "github.com/settings/keys", "claude.ai/settings/",
                      "console.typesafe.ai", "Webhooks"):
            self.assertIn(place, text)

    def test_it_fits_on_two_printed_pages(self):
        text = []
        for n, part in enumerate(self.page.split("```")):  # every second part is code, which keeps its lines
            text += (part if n % 2 else re.sub(r"\n(?!\n|#|- |\d+\. |$)\s*", " ", part)).splitlines()
        printed = sum(len(textwrap.wrap(line, 90)) or 1 for line in text)
        self.assertLessEqual(printed, 125)  # some 60 lines of 90 characters on a page

    def test_it_holds_no_secrets_and_ends_with_a_practice_run(self):
        self.assertNotRegex(self.page, r"[\w.+-]+@[\w-]+\.\w+|api/webhooks/\d|gh[pousr]_\w{10}|sk-\w{10}")
        last = self.page.split("\n## ")[-1]
        self.assertTrue(last.startswith("Practice run"))
        steps = [int(n) for n in re.findall(r"^(\d+)\. ", last, re.MULTILINE)]
        self.assertEqual(steps, list(range(1, len(steps) + 1)))
        self.assertLessEqual(len(steps), 10)
        self.assertIn("Date: __", last)
        self.assertIn("What was unclear", last)


if __name__ == "__main__":
    unittest.main()
