#!/usr/bin/env python3
"""Tests for `factory update` and `factory back`, run on a throwaway folder with stand-ins for systemctl, curl, pgrep and sleep."""
from __future__ import annotations

import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

SERVICE = Path(__file__).resolve().parents[2] / "service"

# The service is "on" while the file `active` exists. It stops when the stop file appears.
# A version whose run.py says "broken" never gets going.
STANDINS = {
    "systemctl": """case "$1" in
  is-active) [ ! -e "$T/halt.lock" ] || rm -f "$T/active"; [ -e "$T/active" ] ;;
  start) echo start >> "$T/calls"; grep -q broken "$T/home/harness/scripts/run.py" || touch "$T/active" ;;
  stop) rm -f "$T/active" ;;
esac""",
    "curl": '[ -e "$T/main.tar.gz" ] && cp "$T/main.tar.gz" "${@: -1}"',
    # A job is running for the first two looks, and the factory must not be stopped meanwhile.
    "pgrep": """[ ! -e "$T/halt.lock" ] || echo "stopped too early" >> "$T/calls"
n=$(cat "$T/jobs"); [ "$n" -gt 0 ] && echo $((n - 1)) > "$T/jobs"
""",
    "sleep": ":",
}


@unittest.skipIf(os.name == "nt", "the command only runs on Linux")
class FactoryUpdateTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.t = Path(tmp.name)
        for folder in ("bin", "sbin", "units", "home/harness/scripts", "home/harness/repos", "home/harness/service"):
            (self.t / folder).mkdir(parents=True)
        for name, body in STANDINS.items():
            (self.t / "bin" / name).write_text(f"#!/bin/bash\n{body}\n", encoding="utf-8")
            (self.t / "bin" / name).chmod(0o755)
        script = (SERVICE / "factory").read_text(encoding="utf-8")
        for real, fake in (("/home/factory/factory/.harness/halt.lock", "halt.lock"), ("/opt/test-harness", "home"),
                           ("/usr/local/bin", "sbin"), ("/etc/systemd/system", "units")):
            self.assertIn(real, script)
            script = script.replace(real, str(self.t / fake))
        self.script = script
        self.harness = self.t / "home" / "harness"
        (self.harness / "config.env").write_text("MINE=1", encoding="utf-8")
        (self.harness / "repos" / "site.env").write_text("REPO_DIR=x", encoding="utf-8")
        (self.harness / "scripts" / "run.py").write_text("old", encoding="utf-8")
        (self.harness / "scripts" / "removed.py").write_text("old", encoding="utf-8")
        (self.harness / "service" / "factory").write_text(script, encoding="utf-8")
        (self.harness / "service" / "stream-factory.service").write_text("old unit", encoding="utf-8")
        (self.t / "sbin" / "factory").write_text(script, encoding="utf-8")
        (self.t / "jobs").write_text("2", encoding="utf-8")
        (self.t / "active").touch()

    def update(self, new="new"):
        if new:
            source = self.t / "stream-factory-main" / "harness"
            for name, text in (("scripts/run.py", new), ("service/factory", self.script),
                               ("service/stream-factory.service", "new unit"),
                               ("service/stream-factory-page.service", "page unit"), ("config.env.example", "")):
                (source / name).parent.mkdir(parents=True, exist_ok=True)
                (source / name).write_text(text, encoding="utf-8")
            with tarfile.open(self.t / "main.tar.gz", "w:gz") as tar:
                tar.add(source.parent, "stream-factory-main")
        return self.run_command("update")

    def run_command(self, name):
        env = {**os.environ, "T": str(self.t), "PATH": f"{self.t / 'bin'}:{os.environ['PATH']}"}
        return subprocess.run(["bash", str(self.t / "sbin" / "factory"), name], env=env, capture_output=True,
                              text=True, timeout=60)

    def version(self):
        return (self.harness / "scripts" / "run.py").read_text(encoding="utf-8")

    def assert_settings_kept(self):
        self.assertEqual((self.harness / "config.env").read_text(encoding="utf-8"), "MINE=1")
        self.assertTrue((self.harness / "repos" / "site.env").exists())
        self.assertEqual(list((self.t / "home").glob("new.*")), [])

    def test_installs_after_the_running_job_and_keeps_settings_and_the_old_version(self):
        done = self.update()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("Waiting for the running job", done.stdout)
        self.assertIn("The factory is ON", done.stdout)
        self.assertEqual((self.t / "calls").read_text(encoding="utf-8"), "start\n")  # not stopped during the job
        self.assertEqual(self.version(), "new")
        self.assertFalse((self.harness / "scripts" / "removed.py").exists())
        self.assertEqual((self.t / "units" / "stream-factory.service").read_text(encoding="utf-8"), "new unit")
        self.assertEqual((self.t / "units" / "stream-factory-page.service").read_text(encoding="utf-8"), "page unit")
        self.assertEqual((self.t / "home" / "previous" / "scripts" / "run.py").read_text(encoding="utf-8"), "old")
        self.assert_settings_kept()

    def test_back_returns_to_the_version_before_with_todays_settings_and_again_undoes_it(self):
        self.update()
        (self.harness / "config.env").write_text("MINE=2", encoding="utf-8")
        (self.harness / "repos" / "site.env").rename(self.harness / "repos" / "other.env")
        (self.t / "jobs").write_text("2", encoding="utf-8")
        for expected in ("old", "new"):
            done = self.run_command("back")
            self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
            self.assertIn("Went back.", done.stdout)
            self.assertIn("The factory is ON", done.stdout)
            self.assertEqual(self.version(), expected)
            self.assertEqual((self.harness / "config.env").read_text(encoding="utf-8"), "MINE=2")
            self.assertEqual([file.name for file in (self.harness / "repos").iterdir()], ["other.env"])
        self.assertNotIn("stopped too early", (self.t / "calls").read_text(encoding="utf-8"))

    def test_back_to_a_version_that_does_not_start_keeps_this_one(self):
        self.update()
        (self.t / "home" / "previous" / "scripts" / "run.py").write_text("broken", encoding="utf-8")
        done = self.run_command("back")
        self.assertEqual(done.returncode, 1)
        self.assertIn("did not start", done.stdout)
        self.assertEqual(self.version(), "new")

    def test_back_without_an_earlier_version_changes_nothing(self):
        done = self.run_command("back")
        self.assertEqual(done.returncode, 1)
        self.assertIn("no earlier version", done.stdout)
        self.assertEqual(self.version(), "old")
        self.assertFalse((self.t / "calls").exists())
        self.assert_settings_kept()

    def test_a_version_that_does_not_start_is_replaced_by_the_previous_one(self):
        done = self.update("broken")
        self.assertEqual(done.returncode, 1)
        self.assertIn("did not start", done.stdout)
        self.assertIn("The factory is ON", done.stdout)
        self.assertEqual(self.version(), "old")
        self.assertEqual((self.t / "units" / "stream-factory.service").read_text(encoding="utf-8"), "old unit")
        self.assert_settings_kept()

    def test_a_failed_download_changes_nothing_and_does_not_stop_it(self):
        done = self.update(new="")
        self.assertEqual(done.returncode, 1)
        self.assertIn("Nothing was changed", done.stdout)
        self.assertEqual(self.version(), "old")
        self.assertFalse((self.t / "calls").exists())
        self.assert_settings_kept()

    def test_it_stays_off_when_it_was_off_or_being_turned_off(self):
        (self.t / "halt.lock").write_text("turned off by hand", encoding="utf-8")
        (self.t / "jobs").write_text("0", encoding="utf-8")
        done = self.update()
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)
        self.assertIn("The factory is OFF: turned off by hand", done.stdout)
        self.assertEqual(self.version(), "new")
        self.assertNotIn("start", (self.t / "calls").read_text(encoding="utf-8").split())


if __name__ == "__main__":
    unittest.main()
