#!/usr/bin/env python3
"""The factory's own tests must not write into its real log, counters or settings (issue #146)."""
from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TESTS = Path(__file__).resolve().parent
FILES = {"log.jsonl": '{"event": "real"}\n', "state.json": '{"daily_cycles": 3}'}


def contents(folder: Path) -> dict[str, str]:
    return {f.name: f.read_text(encoding="utf-8") for f in folder.iterdir()}


class IsolationTest(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.project = Path(folder.name).resolve()
        self.real = self.project / ".harness"
        self.real.mkdir()
        for name, text in FILES.items():
            (self.real / name).write_text(text, encoding="utf-8")
        (self.project / "site.env").write_text("AUTO_MERGE=true", encoding="utf-8")

    def python(self, *args: str, settings: bool) -> str:
        env = {k: v for k, v in os.environ.items() if not k.startswith("HARNESS_")}
        env["PYTHONPATH"] = os.pathsep.join([str(TESTS), str(TESTS.parent)])
        if settings:
            env.update(HARNESS_DIR=str(self.real), HARNESS_SHARED=str(self.real),
                       HARNESS_REPO_CONFIG=str(self.project / "site.env"))
        done = subprocess.run([sys.executable, *args], cwd=self.project, env=env, capture_output=True, text=True)
        self.assertEqual(done.returncode, 0, done.stderr)
        return done.stdout.strip()

    def test_tests_leave_the_real_files_alone(self):
        # These tests of run.py are where the false work_started lines came from.
        for settings in (True, False):  # named by the settings, or just .harness/ where the tests run
            with self.subTest(settings=settings):
                self.python("-m", "unittest", "test_run.RunBuildStageTest", settings=settings)
                self.assertEqual(contents(self.real), FILES)

    def test_scripts_a_test_starts_are_kept_away_too(self):
        start = ("import subprocess, sys, unittest, lib\n"
                 "subprocess.run([sys.executable, '-c', 'import lib; lib.log_event(\"child\", 1)'], check=True)\n"
                 "print(lib.REPO_CONFIG == '', lib.issue_events()[-1]['event'])")
        self.assertEqual(self.python("-c", start, settings=True), "True child")
        self.assertEqual((self.real / "log.jsonl").read_text(encoding="utf-8"), FILES["log.jsonl"])

    def test_the_factorys_own_scripts_still_get_the_settings(self):
        show = "import lib; print(lib.HARNESS_DIR, lib.SHARED_DIR, lib.REPO, sep='|')"
        self.assertEqual(self.python("-c", show, settings=True), f"{self.real}|{self.real}|site")


if __name__ == "__main__":
    unittest.main()
