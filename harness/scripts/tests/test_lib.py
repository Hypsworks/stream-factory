#!/usr/bin/env python3
"""Tests for lib.py: run() and load_config() (issue #73), is_test_file
(issue #7), retry-count/state-label bookkeeping, and daily counter helpers
(issue #9).

lib.run() is the sole subprocess entrypoint every script routes through and
contains Windows-specific branching: it resolves cmd[0] via shutil.which(),
then rewraps the command through cmd.exe /c if the resolved path is a
.cmd/.bat shim (CreateProcess can't launch those directly). These tests
mock shutil.which and subprocess.run to assert the rewrap happens only for
.cmd/.bat, that a plain resolved path passes through unwrapped, and that an
unresolvable cmd[0] leaves the original argv untouched instead of crashing.

lib.load_config() hand-parses the KEY=VALUE config.env format (comment
stripping, blank-line skipping, quote stripping) with no prior test
coverage; these tests exercise comments, blank lines, quoted/unquoted
values, and values containing "=" against a real temp file.

lib.is_test_file() replaces the old unanchored re.compile(r"test|spec",
re.IGNORECASE).search() that both gate.py and verify.py used to detect
test files -- a substring match that also fired on ordinary files like
src/latest.py, contest_winners.py, attestation.py (contain "test") or
docs/specification.md, respected.js (contain "spec"). That let gate.py's
"no test file changed" check be spuriously satisfied by non-test changes,
and made verify.py dispatch non-test files through the pre-fix test runner
(e.g. via npx jest) as if they were real tests.

get_retry_count/set_retry_count and set_state_label drive the issue state
machine (retry:N and state:X labels via `gh issue edit`) and had no test
coverage. These mock lib.run to assert the exact gh label add/remove calls,
the same way test_build.py mocks lib.run for git/gh calls.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).parent.parent))

import build  # noqa: E402
import lib  # noqa: E402


class RunTest(unittest.TestCase):
    """lib.run() resolves cmd[0] via shutil.which() and, if the resolved
    path is a .cmd/.bat shim, rewraps the whole command through cmd.exe /c
    -- CreateProcess can't launch those directly. Mocks shutil.which and
    subprocess.run so no real process is spawned."""

    def test_resolved_cmd_shim_is_rewrapped_with_cmd_exe(self):
        with mock.patch.object(lib.shutil, "which", return_value=r"C:\npm.cmd"), \
             mock.patch.object(lib.subprocess, "run") as mock_run:
            lib.run(["npm", "install"])

        actual_cmd = mock_run.call_args.args[0]
        self.assertEqual(actual_cmd, ["cmd.exe", "/c", r"C:\npm.cmd", "install"])

    def test_resolved_bat_shim_is_rewrapped_with_cmd_exe(self):
        with mock.patch.object(lib.shutil, "which", return_value=r"C:\tool.bat"), \
             mock.patch.object(lib.subprocess, "run") as mock_run:
            lib.run(["tool", "--flag"])

        actual_cmd = mock_run.call_args.args[0]
        self.assertEqual(actual_cmd, ["cmd.exe", "/c", r"C:\tool.bat", "--flag"])

    def test_resolved_plain_exe_is_passed_through_unwrapped(self):
        with mock.patch.object(lib.shutil, "which", return_value=r"C:\git.exe"), \
             mock.patch.object(lib.subprocess, "run") as mock_run:
            lib.run(["git", "status"])

        actual_cmd = mock_run.call_args.args[0]
        self.assertEqual(actual_cmd, [r"C:\git.exe", "status"])

    def test_unresolvable_cmd_leaves_original_argv_untouched(self):
        with mock.patch.object(lib.shutil, "which", return_value=None), \
             mock.patch.object(lib.subprocess, "run") as mock_run:
            lib.run(["ghost-binary", "arg"])

        actual_cmd = mock_run.call_args.args[0]
        self.assertEqual(actual_cmd, ["ghost-binary", "arg"])

    def test_defaults_are_set_for_text_capture_and_utf8(self):
        with mock.patch.object(lib.shutil, "which", return_value=None), \
             mock.patch.object(lib.subprocess, "run") as mock_run:
            lib.run(["ghost-binary"])

        kwargs = mock_run.call_args.kwargs
        self.assertTrue(kwargs["text"])
        self.assertTrue(kwargs["capture_output"])
        self.assertEqual(kwargs["encoding"], "utf-8")
        self.assertEqual(kwargs["errors"], "replace")


class LoadConfigTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))

    def _write_and_load(self, contents: str) -> dict:
        path = self.tmpdir / "config.env"
        path.write_text(contents, encoding="utf-8")
        return lib.load_config(path)

    def test_parses_unquoted_and_quoted_values(self):
        config = self._write_and_load(
            'PLAIN=value\n'
            'DOUBLE_QUOTED="quoted value"\n'
            "SINGLE_QUOTED='also quoted'\n"
        )
        self.assertEqual(config["PLAIN"], "value")
        self.assertEqual(config["DOUBLE_QUOTED"], "quoted value")
        self.assertEqual(config["SINGLE_QUOTED"], "also quoted")

    def test_skips_blank_lines_and_full_line_comments(self):
        config = self._write_and_load(
            "\n"
            "# a full-line comment\n"
            "KEY=value\n"
            "   \n"
        )
        self.assertEqual(config, {"KEY": "value"})

    def test_strips_trailing_comment_after_value(self):
        config = self._write_and_load("KEY=value  # trailing comment\n")
        self.assertEqual(config["KEY"], "value")

    def test_keeps_hash_inside_quotes(self):
        config = self._write_and_load(
            'REGEX="migrations/|secrets/|#internal/"\n'
            "SINGLE='a # b'\n"
            'SPACED =  "# not a comment"\n'
        )
        self.assertEqual(config["REGEX"], "migrations/|secrets/|#internal/")
        self.assertEqual(config["SINGLE"], "a # b")
        self.assertEqual(config["SPACED"], "# not a comment")

    def test_keeps_hash_with_no_space_before_it(self):
        config = self._write_and_load("URL=https://example.com/#top\nCOLOR=#fff\n")
        self.assertEqual(config, {"URL": "https://example.com/#top", "COLOR": "#fff"})

    def test_strips_comment_behind_quoted_value(self):
        config = self._write_and_load(
            'DOUBLE="a # b"  # say "why"\n'
            "SINGLE='#x'\t# it's a comment\n"
        )
        self.assertEqual(config, {"DOUBLE": "a # b", "SINGLE": "#x"})

    def test_apostrophe_or_unclosed_quote_does_not_hide_a_comment(self):
        config = self._write_and_load(
            "NAME=Jev's  # the owner's\n"
            'OPEN="abc  # comment\n'
        )
        self.assertEqual(config, {"NAME": "Jev's", "OPEN": "abc"})

    def test_indented_or_commented_out_setting_is_skipped(self):
        config = self._write_and_load('  # KEY="a # b"\n#OTHER=1\nEMPTY= # nothing\n')
        self.assertEqual(config, {"EMPTY": ""})

    def test_example_config_values_are_the_same_as_before(self):
        example = Path(__file__).parent.parent.parent / "config.env.example"
        before = {}
        for line in example.read_text(encoding="utf-8").splitlines():
            key, sep, value = line.split("#", 1)[0].strip().partition("=")
            if sep:
                before[key.strip()] = value.strip().strip('"').strip("'")
        self.assertTrue(before)
        self.assertEqual(lib.load_config(example, own_on_top=False), before)

    def test_value_containing_equals_sign_is_preserved(self):
        config = self._write_and_load("URL=https://example.com/?a=1&b=2\n")
        self.assertEqual(config["URL"], "https://example.com/?a=1&b=2")

    def test_keys_and_values_are_trimmed_of_surrounding_whitespace(self):
        config = self._write_and_load("  KEY  =  value  \n")
        self.assertEqual(config, {"KEY": "value"})


class IsTestFileFalsePositivesTest(unittest.TestCase):
    """Files that merely contain "test" or "spec" as a substring must not
    be treated as test files."""

    def test_rejects_files_containing_test_substring(self):
        for path in ["src/latest.py", "src/contest_winners.py", "attestation.py"]:
            with self.subTest(path=path):
                self.assertFalse(lib.is_test_file(path))

    def test_rejects_files_containing_spec_substring(self):
        for path in ["docs/specification.md", "respected.js"]:
            with self.subTest(path=path):
                self.assertFalse(lib.is_test_file(path))


class IsTestFileTruePositivesTest(unittest.TestCase):
    """Real test files, named per common conventions, must still match."""

    def test_accepts_conventional_test_file_names(self):
        paths = [
            "scripts/tests/test_gate.py",
            "test_verify.py",
            "src/tests/foo.py",
            "test/foo.py",
            "foo_test.go",
            "foo.test.js",
            "foo.spec.ts",
            "spec/foo_spec.rb",
        ]
        for path in paths:
            with self.subTest(path=path):
                self.assertTrue(lib.is_test_file(path))


class GetRetryCountTest(unittest.TestCase):
    def _fake_run(self, labels: str):
        def fake(cmd, **kwargs):
            return SimpleNamespace(returncode=0, stdout=labels, stderr="")
        return fake

    def test_no_retry_label_returns_zero(self):
        with mock.patch.object(lib, "run", side_effect=self._fake_run("state:ready\nbug\n")):
            self.assertEqual(lib.get_retry_count("1"), 0)

    def test_parses_retry_label(self):
        with mock.patch.object(lib, "run", side_effect=self._fake_run("state:ready\nretry:2\nbug\n")):
            self.assertEqual(lib.get_retry_count("1"), 2)


class SetRetryCountTest(unittest.TestCase):
    def test_removes_old_label_and_adds_new(self):
        calls = []

        def fake(cmd, **kwargs):
            calls.append(cmd)
            if cmd[:4] == ["gh", "issue", "view", "1"]:
                return SimpleNamespace(returncode=0, stdout="retry:1\n", stderr="")
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(lib, "run", side_effect=fake):
            lib.set_retry_count("1", 2)

        self.assertIn(["gh", "issue", "edit", "1", "--remove-label", "retry:1"], calls)
        self.assertIn(["gh", "issue", "edit", "1", "--add-label", "retry:2"], calls)


class SetStateLabelTest(unittest.TestCase):
    def test_removes_all_known_states_and_adds_new_one(self):
        calls = []

        def fake(cmd, **kwargs):
            calls.append(cmd)
            return SimpleNamespace(returncode=0, stdout="", stderr="")

        with mock.patch.object(lib, "run", side_effect=fake):
            lib.set_state_label("1", "in-review")

        for state in ("triage", "needs-approval", "ready", "in-progress", "in-review", "needs-human"):
            self.assertIn(["gh", "issue", "edit", "1", "--remove-label", f"state:{state}"], calls)
        self.assertIn(["gh", "issue", "edit", "1", "--add-label", "state:in-review"], calls)
        # The add must come after all the removes, else a stale label could
        # win a race against `gh`'s own label state.
        add_index = calls.index(["gh", "issue", "edit", "1", "--add-label", "state:in-review"])
        remove_indices = [
            i for i, c in enumerate(calls) if len(c) > 4 and c[4] == "--remove-label"
        ]
        self.assertTrue(all(i < add_index for i in remove_indices))


class CfgHelpersTest(unittest.TestCase):
    def test_cfg_int_parses_digits(self):
        self.assertEqual(lib.cfg_int({"MAX_DIFF_LINES": "400"}, "MAX_DIFF_LINES"), 400)

    def test_cfg_bool_true_variants(self):
        for value in ("true", "True", " TRUE "):
            self.assertTrue(lib.cfg_bool({"K": value}, "K"), value)

    def test_cfg_bool_false_variants(self):
        for value in ("false", "0", "", "yes"):
            self.assertFalse(lib.cfg_bool({"K": value}, "K"), value)


class CounterStateTest(unittest.TestCase):
    def setUp(self):
        self.tmpdir = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmpdir, ignore_errors=True))
        self.state_file = self.tmpdir / "state.json"
        self.state_file.write_text('{"daily_cycles": 0, "daily_claude_calls": 0, "date": ""}', encoding="utf-8")
        self._patcher = mock.patch.object(lib, "STATE_FILE", self.state_file)
        self._patcher.start()
        self.addCleanup(self._patcher.stop)

    def test_bump_counter_increments_and_get_counter_reads_it_back(self):
        lib.bump_counter("daily_cycles")
        lib.bump_counter("daily_cycles")
        self.assertEqual(lib.get_counter("daily_cycles"), 2)

    def test_reset_daily_counters_resets_on_new_day(self):
        import json
        self.state_file.write_text(
            json.dumps({"daily_cycles": 5, "daily_claude_calls": 9, "date": "2000-01-01"}),
            encoding="utf-8",
        )

        lib.reset_daily_counters_if_new_day()

        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["daily_cycles"], 0)
        self.assertEqual(state["daily_claude_calls"], 0)
        self.assertNotEqual(state["date"], "2000-01-01")

    def test_reset_daily_counters_is_noop_on_same_day(self):
        import json
        from datetime import datetime, timezone
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        self.state_file.write_text(
            json.dumps({"daily_cycles": 5, "daily_claude_calls": 9, "date": today}),
            encoding="utf-8",
        )

        lib.reset_daily_counters_if_new_day()

        state = json.loads(self.state_file.read_text(encoding="utf-8"))
        self.assertEqual(state["daily_cycles"], 5)
        self.assertEqual(state["daily_claude_calls"], 9)

    def test_read_state_falls_back_to_default_on_corrupt_json(self):
        # Simulates a process killed mid-write leaving a truncated file
        # (issue #50): the old code did json.loads() with no try/except,
        # so any caller (bump_counter, get_counter, get_last_run, ...)
        # would raise JSONDecodeError and crash the daemon loop forever.
        self.state_file.write_text('{"daily_cycles": 3, "date": "2020', encoding="utf-8")

        state = lib._read_state()

        self.assertEqual(state, lib._DEFAULT_STATE)

    def test_bump_counter_recovers_after_corrupt_state_file(self):
        self.state_file.write_text('{"daily_cycles": 3, truncated', encoding="utf-8")

        lib.bump_counter("daily_cycles")

        self.assertEqual(lib.get_counter("daily_cycles"), 1)

    def test_write_state_uses_replace_not_truncating_write(self):
        # Regression guard for the truncate-then-write race: _write_state
        # must never leave STATE_FILE in a state where reading it can see
        # a truncated/partial write. We assert this by checking the write
        # goes through a temp file + os.replace() rather than
        # Path.write_text() directly on STATE_FILE.
        original_replace = os.replace
        replace_calls = []

        def spy_replace(src, dst):
            replace_calls.append((Path(src), Path(dst)))
            # At the moment of replace, the temp file must already hold
            # the full new content (i.e. no truncate-in-place on the
            # real state file).
            self.assertNotEqual(Path(src), self.state_file)
            return original_replace(src, dst)

        with mock.patch("lib.os.replace", side_effect=spy_replace):
            lib.bump_counter("daily_cycles")

        self.assertEqual(len(replace_calls), 1)
        _, dst = replace_calls[0]
        self.assertEqual(dst, self.state_file)
        # No leftover temp file after a successful write.
        leftovers = [p for p in self.tmpdir.iterdir() if p != self.state_file]
        self.assertEqual(leftovers, [])


class SyncMainTest(unittest.TestCase):
    """Uses a real origin: old copies of main caused issues #59 and #92."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.origin, self.local = Path(tmp.name, "origin"), Path(tmp.name, "local")
        self.origin.mkdir()
        self.git(self.origin, "init", "-q", "-b", "main")
        self.commit("one")
        self.git(Path(tmp.name), "clone", "-q", str(self.origin), str(self.local))
        self.commit("two")
        old_cwd = os.getcwd()
        os.chdir(self.local)
        self.addCleanup(os.chdir, old_cwd)

    def git(self, cwd, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", *args],
                       cwd=cwd, check=True, capture_output=True)

    def commit(self, name):
        (self.origin / name).write_text(name, encoding="utf-8")
        self.git(self.origin, "add", ".")
        self.git(self.origin, "commit", "-q", "-m", name)

    def test_picks_up_new_commits(self):
        self.assertEqual(lib.sync_main(), "")
        self.assertTrue(Path("two").exists())

    def test_refuses_to_touch_uncommitted_work(self):
        Path("one").write_text("my edit", encoding="utf-8")
        self.assertIn("uncommitted", lib.sync_main())
        self.assertEqual(Path("one").read_text(encoding="utf-8"), "my edit")


class HaltStopsRunningAgentTest(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, self.dir, ignore_errors=True)
        patcher = mock.patch.object(lib, "HALT_FILE", self.dir / "halt.lock")
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_kills_the_agent_and_what_it_started(self):
        ticks = self.dir / "ticks"
        child = f"import time\nwhile True:\n    open({str(ticks)!r}, 'a').write('x')\n    time.sleep(0.1)"
        parent = f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {child!r}])"

        def stop_once_running():
            while not ticks.exists():
                time.sleep(0.05)
            lib.HALT_FILE.touch()

        threading.Thread(target=stop_once_running, daemon=True).start()
        result = lib.run([sys.executable, "-c", parent], until_halted=True)

        self.assertNotEqual(result.returncode, 0)
        size = ticks.stat().st_size
        time.sleep(0.5)
        self.assertEqual(ticks.stat().st_size, size, "the agent's child is still running")

    def test_a_run_that_hangs_is_ended(self):
        with mock.patch.object(lib, "MAX_RUN_SECONDS", 0):
            result = lib.run([sys.executable, "-c", "import time; time.sleep(60)"], until_halted=True)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("took longer", result.stderr)

    def test_output_is_unchanged_without_a_stop(self):
        result = lib.run([sys.executable, "-c", "print('done')"], until_halted=True)
        self.assertEqual((result.returncode, result.stdout.strip()), (0, "done"))

    def test_no_agent_starts_after_a_stop(self):
        lib.HALT_FILE.touch()
        with mock.patch.object(lib, "run") as run:
            self.assertNotEqual(lib.run_claude("prompt", "Read", "scan").returncode, 0)
        run.assert_not_called()


class RepoSettingsTest(unittest.TestCase):
    def test_a_repos_settings_go_on_top_of_the_shared_ones(self):
        with tempfile.TemporaryDirectory() as tmp:
            shared, repo = Path(tmp, "config.env"), Path(tmp, "site.env")
            shared.write_text("MAX_RETRIES=3\nAUTO_MERGE=true\n", encoding="utf-8")
            repo.write_text("AUTO_MERGE=false\n", encoding="utf-8")
            self.assertTrue(lib.auto_merge(lib.load_config(shared)))
            with mock.patch.object(lib, "REPO_CONFIG", str(repo)):
                config = lib.load_config(shared)
        self.assertEqual(config, {"MAX_RETRIES": "3", "AUTO_MERGE": "false"})
        self.assertFalse(lib.auto_merge(config))


class RunClaudeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        for name, value in (("LOG_FILE", Path(tmp.name, "log.jsonl")), ("HALT_FILE", Path(tmp.name, "halt.lock")),
                            ("CONFIG_FILE", Path(tmp.name, "config.env")),
                            ("bump_counter", mock.Mock()), ("_write_state", mock.Mock())):
            patcher = mock.patch.object(lib, name, value)
            patcher.start()
            self.addCleanup(patcher.stop)

    def call(self, *results, tools="Read", **kwargs):
        replies = [subprocess.CompletedProcess(["claude"], code, out, err) for code, out, err in results]
        with mock.patch.object(lib, "run", side_effect=replies) as run:
            result = lib.run_claude("prompt", tools, **kwargs)
        return result, [c.args[0] for c in run.call_args_list]

    def reply(self, text, session="s1"):
        return json.dumps({"result": text, "session_id": session, "total_cost_usd": 0.25, "num_turns": 3,
                           "modelUsage": {"claude-x": {}},
                           "usage": {"input_tokens": 1, "cache_creation_input_tokens": 2,
                                     "cache_read_input_tokens": 3, "output_tokens": 4}})

    def test_logs_the_cost_and_returns_only_the_text(self):
        result, _ = self.call((0, self.reply("VERDICT: APPROVE"), ""), stage="verify", issue="7")

        self.assertEqual(result.stdout, "VERDICT: APPROVE")
        entry = json.loads(lib.LOG_FILE.read_text(encoding="utf-8"))
        self.assertEqual((entry["event"], entry["stage"], entry["issue"]), ("claude_call", "verify", "7"))
        self.assertEqual(entry["model"], "claude-x")
        self.assertEqual((entry["cost_usd"], entry["cache_read_tokens"], entry["output_tokens"]), (0.25, 3, 4))

    def test_usage_limit_inside_the_json_is_still_noticed(self):
        result, _ = self.call((1, self.reply("You've hit your session limit"), ""), stage="build", issue="7")
        self.assertTrue(lib.usage_limited(result))
        self.assertIn("paused_until", lib._write_state.call_args.args[0])

    def test_agents_never_get_personal_plugins_or_connectors(self):
        for resume in ("", "old"):
            _, cmds = self.call((0, self.reply("ok"), ""), stage="build", resume=resume)
            self.assertIn("--setting-sources project --strict-mcp-config", " ".join(cmds[0]))

    def test_no_tools_means_none_at_all(self):
        _, cmds = self.call((0, self.reply("ok"), ""), tools="", stage="lesson")
        self.assertEqual(cmds[0][cmds[0].index("--tools") + 1], "")

    def test_calls_that_name_tools_are_not_limited_further(self):
        _, cmds = self.call((0, self.reply("ok"), ""), stage="build")
        self.assertNotIn("--tools", cmds[0])

    def limits(self, tools, **kwargs):
        """The allowed and refused tools on the command line that is built."""
        _, cmds = self.call((0, self.reply("ok"), ""), tools=tools, stage="build", **kwargs)
        cmd = cmds[0]
        refused = cmd[cmd.index("--disallowedTools") + 1] if "--disallowedTools" in cmd else None
        return cmd[cmd.index("--allowedTools") + 1], refused

    def test_default_tools_change_files_only_in_the_project(self):
        allowed, refused = self.limits(build.DEFAULT_TOOLS)
        entries = allowed.split(",")
        self.assertEqual(entries.count("Edit(./**)"), 1)
        self.assertNotIn("Write", entries)
        self.assertNotIn("Edit", entries)
        self.assertEqual(refused, "Edit(./.harness/**)")
        for kept in ("Read", "Grep", "Glob", "Bash(git add:*)", "Bash(python -m unittest:*)"):
            self.assertIn(kept, entries)

    def test_plain_write_and_edit_from_a_settings_file_are_limited(self):
        for tools in ("Read,Write,Edit,Bash(make a,b:*)", "Read Write Edit Bash(make a,b:*)",
                      "Read, Edit, NotebookEdit, Bash(make a,b:*)"):
            self.assertEqual(self.limits(tools), ("Read,Edit(./**),Bash(make a,b:*)", "Edit(./.harness/**)"), tools)

    def test_an_entry_with_a_path_stays_as_it_is(self):
        self.assertEqual(self.limits("Read,Edit(src/**),Write(docs/**)"),
                         ("Read,Edit(src/**),Write(docs/**)", "Edit(./.harness/**)"))

    def test_a_resumed_session_gets_the_same_limits(self):
        self.assertEqual(self.limits("Read,Write", resume="old"), ("Read,Edit(./**)", "Edit(./.harness/**)"))
        _, cmds = self.call((1, "", "No conversation found"), (0, self.reply("ok"), ""),
                            tools="Read,Write", stage="build", resume="old")
        self.assertEqual(cmds[0][:-2], cmds[1])
        self.assertIn("Edit(./**)", cmds[1][cmds[1].index("--allowedTools") + 1])

    def test_an_agent_without_tools_gets_none(self):
        self.assertEqual(self.limits(""), ("", None))

    def test_uses_the_model_from_the_settings(self):
        _, cmds = self.call((0, self.reply("ok"), ""), stage="build")
        self.assertNotIn("--model", cmds[0])
        lib.CONFIG_FILE.write_text("CLAUDE_MODEL=claude-x  # note\n", encoding="utf-8")
        _, cmds = self.call((0, self.reply("ok"), ""), stage="build", resume="old")
        self.assertEqual(cmds[0][-4:], ["--model", "claude-x", "--resume", "old"])

    def test_expired_session_starts_a_new_one(self):
        result, cmds = self.call((1, "", "No conversation found with session ID: old"),
                                 (0, self.reply("done", "new"), ""), stage="build", issue="7", resume="old")
        self.assertEqual(result.returncode, 0)
        self.assertEqual(cmds[0][-2:], ["--resume", "old"])
        self.assertNotIn("--resume", cmds[1])
        self.assertEqual(lib.last_build_session("7"), "new")

    def test_other_failures_are_not_run_twice(self):
        _, cmds = self.call((1, "", "network error"), stage="build", issue="7", resume="old")
        self.assertEqual(len(cmds), 1)

    def test_last_build_session_ignores_other_stages_and_issues(self):
        self.assertEqual(lib.last_build_session("7"), "")
        for stage, issue, session in (("build", "7", "a"), ("build", "7", "b"), ("verify", "7", "c"), ("build", "8", "d")):
            self.call((0, self.reply("ok", session), ""), stage=stage, issue=issue)
        self.assertEqual(lib.last_build_session("7"), "b")


if __name__ == "__main__":
    unittest.main()
