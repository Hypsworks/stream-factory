#!/usr/bin/env python3
"""Tests for jev.py: which requirements are asked about, and what counts as a doubt."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import jev  # noqa: E402

ISSUE = """Show hours

It's done when:

- It is blue
- [ ] It is round
- Tests cover both.

**Leave alone:**
- login
"""


class JevTest(unittest.TestCase):
    def test_requirements(self):
        self.assertEqual(list(jev.requirements(ISSUE)), ["It is blue", "It is round"])
        self.assertEqual(list(jev.requirements("Bug\n\nIt breaks.\n")), ["Bug\n\nIt breaks."])

    def asked(self, line):
        return list(jev.requirements(f"T\n\n- {line}\n").values())

    def test_one_sentence_at_a_time_without_those_about_tests(self):
        self.assertEqual(self.asked("It works on a phone. Tests cover both. It is blue."),
                         ["It works on a phone.", "It is blue."])
        for about_tests in ("A test checks that it is blue.", "Tests cover each of these.", "Unit tests for it.",
                            "Add a test for that.", "Each of these has a test.", "This is covered by tests.",
                            "The existing tests still pass.", "Test that it opens.", "Each case has a test.",
                            "Each requirement has its own test.", "A regression test covers it.",
                            "The new behaviour is tested.", "With a test for that."):
            with self.subTest(about_tests):
                self.assertEqual(self.asked(f"It is blue. {about_tests}"), ["It is blue."])
                self.assertEqual(self.asked(f"{about_tests} It is blue."), ["It is blue."])

    def test_only_the_part_about_the_test_is_left_out(self):
        for line, rest in (("It is blue, with a test for that.", "It is blue."),
                           ("It is blue with tests", "It is blue"),
                           ("It is blue, with a regression test.", "It is blue."),
                           ("It is blue, and a test checks it.", "It is blue."),
                           ("It is blue; tests cover it.", "It is blue."),
                           ("It is blue (with a test) on phones.", "It is blue on phones."),
                           ("It is blue and is tested.", "It is blue."),
                           ("It is blue, with a test that fails on the old, broken code.", "It is blue."),
                           ("It is blue, with a test for that, and it is round.", "It is blue, and it is round.")):
            with self.subTest(line):
                self.assertEqual(self.asked(line), [rest])

    def test_the_word_alone_leaves_nothing_out(self):
        for line in ("Test builds have it empty", "The test server gets it.", "It works with a test server.",
                     "It lists builds and tests.", "A test message is shown.", "The token is tested against the list."):
            with self.subTest(line):
                self.assertEqual(self.asked(line), [line])

    def test_a_test_that_is_part_of_the_requirement_stays(self):
        for line in ("A pull request with a test that fails is not merged.",
                     "The gate blocks a change with tests that fail.",
                     "A change with tests for the gate is high risk.",
                     "A change that has tests is high risk.",
                     "A line covered by a test is skipped.",
                     "A change with code and a test that fails is merged.",
                     "A pull request, with a test that fails, is not merged.",
                     "Each row, with a test for each, shows the name.",
                     "Each row — with a test for each — shows the name.",
                     "When it starts, a test is sent to the overlay.",
                     "Every change that has a test is merged.",
                     "The button that is tested.",
                     "Each page has a test button.",
                     "The button label is Test.",
                     "If it fails, tests are run again."):
            with self.subTest(line):
                self.assertEqual(self.asked(line), [line])

    def test_dots_that_end_no_sentence(self):
        for line in ("Use a colour, e.g. Blue, i.e. Not red.", "It reads config.env and README.md on version 1.16.0 or newer.",
                     "It is faster vs. The old one, approx. 2 times.", "It shows No. 5 first.",
                     "Show max. 5 rows.", "Wait min. 2 seconds on ver. 3 or v. 4.", "It resets at 5 p.m. UTC.",
                     "It opens at 9 a.m. Monday.", "Prices are in U.S. Dollars."):
            with self.subTest(line):
                self.assertEqual(self.asked(line), [line])

    def test_an_abbreviation_can_still_end_a_sentence(self):
        self.assertEqual(self.asked("It resets at 5 p.m. Tests cover it. It names OBS etc. The rest is hidden."),
                         ["It resets at 5 p.m.", "It names OBS etc.", "The rest is hidden."])

    def test_a_doubt_names_the_line_a_sentence_is_from(self):
        line = "The page opens. It also works there."
        with mock.patch.object(jev, "ask", return_value={"0": 0.9, "1": 0.1}) as ask:
            doubts = jev.unmet(f"T\n\n- {line}\n", "diff", "k")
        self.assertEqual(list(doubts), [f'It also works there. (from: "{line}")'])
        self.assertEqual(ask.call_args.args[1]["1"],
                         "After `change`, does the code meet this requirement: It also works there.")

    def test_jev_is_not_asked_when_only_tests_are_listed(self):
        with mock.patch.object(jev, "ask") as ask:
            self.assertEqual(jev.unmet("T\n\n- Tests cover it.\n- A test checks it.\n", "diff", "k"), {})
        ask.assert_not_called()

    def test_only_a_likely_yes_is_no_doubt(self):
        for likely, doubts in ((0.5, []), (0.49, ["It is round"]), (float("nan"), ["It is round"])):
            with mock.patch.object(jev, "ask", return_value={"0": 0.9, "1": likely}):
                self.assertEqual(list(jev.unmet(ISSUE, "diff", "k")), doubts)


if __name__ == "__main__":
    unittest.main()
