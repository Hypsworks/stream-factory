#!/usr/bin/env python3
"""TAKEOVER.md (#164) is read when something is wrong, so what it names must exist in the code."""
from __future__ import annotations

import re
import unittest
from pathlib import Path

import lib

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
                           ("There is no earlier version here.", command),
                           ("It was off, so this version has not been started yet.", command),
                           ("harness: leftovers from issue ", build), ("=== work: issue #", read("scripts/run.py")),
                           ("work_started", read("scripts/run.py")), ("factory-review-", read("scripts/verify.py")),
                           ("Latest events", page), ("Waiting for you", page), ("Working on", page),
                           ("Undo this change", page), ("The pull request that undoes this change", page),
                           ("Prepare a pull request that takes this change back out", page), ("8791", page)):
            self.assertIn(text, self.page)
            self.assertIn(text, code)

    def test_labels_and_settings_exist(self):
        labels = set(re.findall(r"state:([a-z-]+)", self.page))
        self.assertEqual(labels - set(lib._STATES), set())
        example = read("config.env.example")
        for name in ("AUTO_MERGE", "TYPESAFE_API_KEY", "DISCORD_WEBHOOK", "PAGE_HOST"):
            self.assertIn(name, self.page)
            self.assertIn(name, example)

    def test_it_is_short_holds_no_secrets_and_ends_with_a_practice_run(self):
        self.assertLess(len(self.page.split()), 1400)  # commands included, about two to three printed pages
        self.assertNotRegex(self.page, r"[\w.+-]+@[\w-]+\.\w+|api/webhooks/\d|gh[pousr]_\w{10}|sk-\w{10}")
        last = self.page.split("\n## ")[-1]
        self.assertTrue(last.startswith("Practice run"))
        steps = [int(n) for n in re.findall(r"^(\d+)\. ", last, re.MULTILINE)]
        self.assertEqual(steps, list(range(1, len(steps) + 1)))
        self.assertLessEqual(len(steps), 10)
        self.assertIn("| Date |", last)
        self.assertIn("What was unclear", last)


if __name__ == "__main__":
    unittest.main()
