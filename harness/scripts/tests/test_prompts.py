#!/usr/bin/env python3
"""Tests for prompts/tuner.md (issue #60).

The harness was ported from bash to Python (commit b0d3aa2), but
prompts/tuner.md still referenced the old gate.sh filename when describing
forbidden-path rejections. Since prompts/tuner.md is fed directly into the
Tuner agent's prompt, a stale filename risks the agent citing a nonexistent
script when reasoning about log evidence. The check now lives in
scripts/gate.py's check_gate().
"""
from __future__ import annotations

import unittest
from pathlib import Path

PROMPTS_DIR = Path(__file__).parent.parent.parent / "prompts"


class TunerPromptTest(unittest.TestCase):
    def test_no_stale_gate_sh_reference(self):
        text = (PROMPTS_DIR / "tuner.md").read_text(encoding="utf-8")
        self.assertNotIn("gate.sh", text)
        self.assertIn("gate.py", text)


class VerifierPromptTest(unittest.TestCase):
    """One rejection names everything that is wrong (#154)."""

    def test_all_checks_are_done_before_deciding(self):
        text = " ".join((PROMPTS_DIR / "verifier.md").read_text(encoding="utf-8").split())
        self.assertNotIn("fail fast", text)
        self.assertNotIn("first one that doesn't hold", text)
        for part in ("Go through all the checks before you decide", "every requirement of the issue",
                     "also after you have found a problem", "numbered, the most serious first",
                     "where it is", "what would fix it", "style or taste", "(not confirmed)",
                     "One problem is enough to reject", "Approve only if every check holds"):
            self.assertIn(part, text)


if __name__ == "__main__":
    unittest.main()
