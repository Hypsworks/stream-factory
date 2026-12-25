"""Calls to Claude from a `## Try it` run, with a made-up login, a stand-in claude and a stand-in API."""
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path[:0] = [str(Path(__file__).parent), str(Path(__file__).parent.parent)]

import lib  # noqa: E402
import test_tryit  # noqa: E402
import tryit  # noqa: E402

FAKE_CLAUDE = r"""#!/usr/bin/python3
import json, os, socket, sys, urllib.request
def read(path):
    try:
        return socket.socket(40) if path == "vsock" else open(path, errors="replace").read()
    except OSError as error:
        return type(error).__name__
sent = {"Authorization": "Bearer " + os.environ["CLAUDE_CODE_OAUTH_TOKEN"]}
api = urllib.request.urlopen(urllib.request.Request(os.environ["ANTHROPIC_BASE_URL"] + "/v1", b"{}", sent))
seen = [read(path) for path in ("file.txt", "to-login", "to-environ", "LOGIN", "/proc/self/environ", "vsock")]
open("made.txt", "w").write("by-claude")
print(json.dumps({"result": " | ".join([" ".join(sys.argv[1:]), *seen, api.read().decode()]), "total_cost_usd": 0.5}))
"""


class CallTest(unittest.TestCase):
    def setUp(self):
        test_tryit.TryItTest.setUp(self)
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        fake, self.login = Path(folder.name, "bin", "claude"), Path(folder.name, ".credentials.json")
        fake.parent.mkdir()
        fake.write_text(FAKE_CLAUDE.replace("LOGIN", str(self.login)))
        fake.chmod(0o755)
        self.sign_in(3600)
        self.seen, self.count = [], 0
        mock.patch.dict(os.environ, {
            "PATH": f"{fake.parent}{os.pathsep}{os.environ['PATH']}", "CLAUDE_CONFIG_DIR": folder.name,
            "ANTHROPIC_AUTH_TOKEN": "", "ANTHROPIC_API_KEY": "", "CLAUDE_CODE_OAUTH_TOKEN": ""}).start()
        mock.patch.object(tryit.urllib.request, "urlopen", self.api).start()  # what the relay sends on
        mock.patch.multiple(lib, bump_counter=lambda key: setattr(self, "count", self.count + 1),
                            get_counter=lambda key: self.count, is_paused=lambda: False,
                            reset_daily_counters_if_new_day=mock.Mock()).start()

    def api(self, request, timeout):
        self.seen.append(request.get_header("Authorization"))
        reply = io.BytesIO(f"api got {self.seen[-1]}".encode())
        reply.status, reply.headers = 200, {}
        return reply

    def sign_in(self, seconds: int) -> None:
        saved = {"accessToken": "made-up-access", "refreshToken": "made-up", "expiresAt": (time.time() + seconds) * 1000}
        self.login.write_text(json.dumps({"claudeAiOauth": saved}))

    def tried(self, *lines: str, limit: int = 100, **config: str) -> str:
        material = tryit.run("152", test_tryit.issue(*lines), {"MAX_DAILY_CLAUDE_CALLS": str(limit), **config})[0]
        if "Not run:" in material or "can't keep Claude inside" in material:
            self.skipTest(material)
        return material

    def test_a_working_call_gets_nothing_of_the_login_and_the_filter_stays(self):
        before = self.login.read_bytes()
        out = self.tried(f"ln -s {self.login} to-login; claude -p 'say hi' --allowedTools Read,Edit & "
                         "ln -s /proc/self/environ to-environ; wait", "cat made.txt; python3 -c 'import socket as s; s.socket(40)'",
                         f"ln -s {self.login} /factory-calls/x.args; touch /factory-calls/x.{{stdin,ready}}; sleep 1")  # not followed
        for expected in ("tools: Read, Glob, Grep, Edit [answered]\nAsked: say hi",
                         " | branch\n | FileNotFoundError | ",  # the copy is read, the login through a link is not
                         " | PermissionError | api got Bearer [key removed]",  # Claude is filtered too
                         "[failed with exit code 1]",  # and so is a command in the same run
                         "ANTHROPIC_BASE_URL=http://127.0.0.1",  # its environment could be read
                         "]\nby-claude"):  # the run's copy, not the real one
            self.assertIn(expected, out)
        self.assertEqual(["made-up" in out, "Call 2" in out, Path("made.txt").exists()], [False, False, False])
        self.assertEqual((self.seen, self.login.read_bytes()), (["Bearer made-up-access"], before))  # the relay added it
        costs = [c.args[2]["cost_usd"] for c in lib.log_event.call_args_list if c.args[0] == "claude_call"]
        self.assertEqual((self.count, costs), (1, [0.5]))

    def test_without_tools_and_with_more_tools_than_allowed(self):
        out = self.tried("claude -p none --tools ''", "claude -p left-on --allowedTools ''")
        self.assertIn("tools: none [answered]", out)
        self.assertIn("-p none --tools  --disallowedTools", out)
        self.assertIn("tools: Read, Glob, Grep [answered]\nAsked: left-on", out)
        out = self.tried("claude -p a --allowedTools 'Bash(cat:*)'", "claude -p b --tools Write",
                         "claude -p c --dangerously-skip-permissions", BUILDER_TOOLS="Read,Bash(cat:*)")
        for why in ("it asks for Bash(cat:*)", "it asks for Write", "unrecognized arguments"):
            self.assertIn(why, out)
        out = self.tried("claude -p d --allowedTools Edit --disallowedTools 'Read(./secret.txt)' 'Write(./keep.txt)'",
                         "claude -p e --disallowedTools 'Grep(./secret.txt)'", "mkdir sub; cd sub; claude -p f")
        self.assertIn("--disallowedTools Read(//proc/**),Read(./secret.txt),Edit(./keep.txt) ", out)
        self.assertIn("refused: --disallowedTools Grep(./secret.txt) can't be enforced", out)
        self.assertIn("refused: it must be made from the top of the copy", out)
        self.assertEqual(self.count, 3)

    def test_refusals_the_daily_limit_and_a_fourth_call(self):
        self.sign_in(200)
        self.assertIn("expires within 5 minutes", self.tried("claude -p hi"))
        self.login.write_text("{}", encoding="utf-8")
        self.assertIn("saved login can't be read", self.tried("claude -p hi"))
        self.sign_in(3600)
        with mock.patch.object(tryit, "GUARD", "raise SystemExit('no seccomp here')"):
            calls = tryit._Calls("152", {"MAX_DAILY_CLAUDE_CALLS": "9"}, self.tmp)
            self.assertIn("can't keep Claude inside the copy. no seccomp here", calls.answer(["-p", "hi"], "")[1])
        self.assertEqual((self.count, self.seen), (0, []))
        self.assertIn("refused: the daily limit", self.tried("claude -p one", "claude -p two", limit=1))
        self.assertIn("only 3 calls", self.tried("for n in 1 2 3 4; do claude -p $n; done"))
        self.assertEqual(self.count, 4)
