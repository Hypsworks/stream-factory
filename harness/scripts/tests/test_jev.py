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
        self.assertEqual(jev.requirements(ISSUE), ["It is blue", "It is round"])
        self.assertEqual(jev.requirements("Bug\n\nIt breaks.\n"), ["Bug\n\nIt breaks."])

    def test_only_a_likely_yes_is_no_doubt(self):
        for likely, doubts in ((0.5, []), (0.49, ["It is round"]), (float("nan"), ["It is round"])):
            with mock.patch.object(jev, "ask", return_value={"0": 0.9, "1": likely}):
                self.assertEqual(list(jev.unmet(ISSUE, "diff", "k")), doubts)


if __name__ == "__main__":
    unittest.main()
