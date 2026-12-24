#!/usr/bin/env python3
"""Tests for the Discord messages: every kind of stop is explained, and a message that fails stays harmless and secret."""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import lib  # noqa: E402
import stopped  # noqa: E402

HOOK = "https://discord.com/api/webhooks/1/secret"


class TellTest(unittest.TestCase):
    def tell(self, text, hook=HOOK, **urlopen):
        out = io.StringIO()
        with mock.patch.object(lib, "load_config", return_value={"DISCORD_WEBHOOK": hook} if hook else {}), \
             mock.patch.object(lib.urllib.request, "urlopen", **urlopen) as sent, contextlib.redirect_stdout(out):
            lib.tell_person(text)
        return sent, out.getvalue()

    def test_sends_without_mentions_and_within_the_limit(self):
        sent, _ = self.tell("@everyone " * 500)
        request = sent.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual((request.full_url, body["allowed_mentions"], len(body["content"])), (HOOK, {"parse": []}, 1900))

    def test_nothing_without_an_address(self):
        self.tell("hi", hook="")[0].assert_not_called()

    def test_a_failure_is_harmless_and_does_not_show_the_address(self):
        for error in (OSError(HOOK), ValueError(HOOK)):
            self.assertNotIn("secret", self.tell("hi", side_effect=error)[1])
        with mock.patch.object(lib, "CONFIG_FILE", Path("missing")), contextlib.redirect_stdout(io.StringIO()):
            lib.tell_person("hi")

    def test_agents_and_tests_do_not_see_the_running_factory(self):
        show = [sys.executable, "-c", "import os; print([k for k in os.environ if k.startswith('HARNESS_')], os.environ['OTHER'])"]
        with mock.patch.dict(os.environ, {"HARNESS_SHARED": "live", "OTHER": "kept"}):
            for extra in ({}, {"env": dict(os.environ)}):
                self.assertEqual(lib.run(show, until_halted=True, **extra).stdout.strip(), "[] kept")

    def test_every_stop_is_explained(self):
        with tempfile.TemporaryDirectory() as folder, mock.patch.object(lib, "HALT_FILE", Path(folder) / "halt.lock"):
            for env, said in (({"SERVICE_RESULT": "success"}, "shut down"),
                              ({"SERVICE_RESULT": "exit-code", "EXIT_STATUS": "1"}, "settings"),
                              ({"SERVICE_RESULT": "signal", "EXIT_STATUS": "KILL"}, "crashed")):
                with mock.patch.dict(os.environ, env):
                    self.assertIn(said, stopped.reason())
            lib.HALT_FILE.write_text("daily limit", encoding="utf-8")
            self.assertIn("daily limit", stopped.reason())


if __name__ == "__main__":
    unittest.main()
