"""Shared helpers imported by every harness script.

Design notes vs. the old bash version:
- All subprocess calls use argument lists (never shell=True), so there is
  no shell quoting/delimiter layer to get wrong.
- All structured data (state, log lines, package.json) goes through the
  json module instead of jq/bc, so there is no separate-process JSON
  parsing to keep in sync with shell escaping.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

# stdout/stderr default to the Windows console codepage (cp1252), which
# can't encode most of what an LLM prints (arrows, em dashes, checkmarks).
# Every script imports this module before printing anything, so fixing it
# here covers all of them.
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")


# Tests get a throwaway folder. Without this they open the files the settings name, or .harness/
# in the folder they run from, which in the factory's own clone is its real log.
if "unittest" in sys.modules:
    _scratch = tempfile.TemporaryDirectory(prefix="factory-tests-")  # removed when the tests end
    os.environ["HARNESS_DIR"] = _scratch.name  # also for the scripts a test starts
    os.environ.pop("HARNESS_SHARED", None)
    os.environ.pop("HARNESS_REPO_CONFIG", None)

# Resolved to an absolute path *now*, at import time -- before any later
# os.chdir() (verify.py changes cwd into an isolated worktree mid-run).
# A relative Path here would silently re-resolve against whatever the
# process's cwd happens to be at each file access.
HARNESS_DIR = Path(os.environ.get("HARNESS_DIR", ".harness")).resolve()
# With several repos, the stop button, daily limits and usage-limit pause are
# shared, and run.py points this at the folder it was started in.
SHARED_DIR = Path(os.environ.get("HARNESS_SHARED", HARNESS_DIR)).resolve()
REPO_CONFIG = os.environ.get("HARNESS_REPO_CONFIG", "")
REPO = Path(REPO_CONFIG).stem
CONFIG_FILE = Path(__file__).resolve().parent.parent / "config.env"
LOG_FILE = HARNESS_DIR / "log.jsonl"
STATE_FILE = SHARED_DIR / "state.json"
HALT_FILE = SHARED_DIR / "halt.lock"

HARNESS_DIR.mkdir(parents=True, exist_ok=True)
SHARED_DIR.mkdir(parents=True, exist_ok=True)
# Keeps logs and state out of the target repo's commits without editing its own .gitignore.
if not (HARNESS_DIR / ".gitignore").exists():
    (HARNESS_DIR / ".gitignore").write_text("*\n", encoding="utf-8")
if not STATE_FILE.exists():
    STATE_FILE.write_text(json.dumps({"daily_cycles": 0, "daily_claude_calls": 0, "date": ""}), encoding="utf-8")


def _kill_tree(proc: subprocess.Popen) -> None:
    """Kill proc and everything it started, so no agent keeps working after a stop."""
    if os.name == "nt":
        subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
    else:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


MAX_RUN_SECONDS = 1800  # for one agent or test run, so one that hangs can't block everything


def _run_until_halted(cmd: list[str], on_tick=None, **kwargs) -> subprocess.CompletedProcess:
    """Like subprocess.run, but ends within about a second of halt.lock appearing, or after MAX_RUN_SECONDS.
    on_tick is called about every second while it runs."""
    deadline = time.monotonic() + MAX_RUN_SECONDS
    # Agents and tests must not find the running factory's stop file and counters: on its own repo, tests use the same names.
    kwargs["env"] = {k: v for k, v in (kwargs.get("env") or os.environ).items() if not k.startswith("HARNESS_")}
    if kwargs.pop("capture_output", False):
        kwargs.update(stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    # Its own process group on POSIX, so _kill_tree reaches its children too.
    proc = subprocess.Popen(cmd, start_new_session=os.name != "nt", **kwargs)
    try:
        while True:
            try:
                out, err = proc.communicate(timeout=1)
                return subprocess.CompletedProcess(cmd, proc.returncode, out, err)
            except subprocess.TimeoutExpired:
                late = time.monotonic() > deadline
                if late or is_halted():
                    _kill_tree(proc)
                    out, err = proc.communicate()
                    if late:
                        err = f"{err or ''}\nstopped: took longer than {MAX_RUN_SECONDS // 60} minutes"
                    return subprocess.CompletedProcess(cmd, proc.returncode or 1, out, err)
                if on_tick:
                    on_tick()
    except BaseException:  # Ctrl+C must not leave the agent running either
        _kill_tree(proc)
        raise


def run(cmd: list[str], until_halted: bool = False, **kwargs) -> subprocess.CompletedProcess:
    """subprocess.run wrapper: list-based args, text mode, never raises by
    default. Resolves cmd[0] via shutil.which() first -- with shell=False,
    Windows won't find e.g. npm (actually npm.cmd) by bare name the way a
    POSIX exec/PATH search would. And a resolved .cmd/.bat still can't be
    launched directly by CreateProcess -- it needs cmd.exe /c as the actual
    launched program, which keeps this an argv list, not a shell string."""
    kwargs.setdefault("text", True)
    kwargs.setdefault("capture_output", True)
    # Force UTF-8 explicitly: text=True alone uses the platform locale
    # encoding (cp1252 on Windows), which chokes on non-ASCII bytes gh/git
    # output routinely contains (e.g. an em dash in an issue comment).
    kwargs.setdefault("encoding", "utf-8")
    kwargs.setdefault("errors", "replace")
    resolved = shutil.which(cmd[0])
    if resolved:
        cmd = [resolved, *cmd[1:]]
        if resolved.lower().endswith((".cmd", ".bat")):
            cmd = ["cmd.exe", "/c", *cmd]
    return (_run_until_halted if until_halted else subprocess.run)(cmd, **kwargs)


def sync_main() -> str:
    """Bring local main up to origin/main. Returns "" on success, else why not.
    Refuses on a dirty tree, so it never touches someone's uncommitted work."""
    if run(["git", "status", "--porcelain"]).stdout.strip():
        return "working copy has uncommitted changes"
    for cmd in (["git", "fetch", "origin", "main"], ["git", "checkout", "main"],
                ["git", "merge", "--ff-only", "origin/main"]):
        result = run(cmd)
        if result.returncode != 0:
            return f"{' '.join(cmd)}: {(result.stderr or result.stdout or '').strip()}"
    return ""


CANT_START = 3  # exit code: an issue waits for another one, or main could not be updated


def npm_scripts() -> dict:
    """The "scripts" of the package.json in the current folder, or none."""
    try:
        return json.loads(Path("package.json").read_text(encoding="utf-8")).get("scripts", {})
    except (OSError, json.JSONDecodeError):
        return {}


# --- claude calls and usage limits ---

_USAGE_LIMIT_RE = re.compile(r"hit your .{0,40}limit|(usage|session) limit", re.IGNORECASE)
# shortcut: fixed wait instead of parsing the reset time from the message; parse it if the extra tries matter
USAGE_LIMIT_PAUSE_SECONDS = 1800


def usage_limited(result) -> bool:
    return result.returncode != 0 and bool(_USAGE_LIMIT_RE.search((result.stdout or "") + (result.stderr or "")))


def _log_claude_call(result, stage: str, issue: str, asked: str = "") -> None:
    """Log what the call cost, then leave only the agent's own text in result.stdout."""
    try:
        data = json.loads(result.stdout or "")
    except json.JSONDecodeError:
        return  # killed or failed before printing its JSON: no cost to read
    if not isinstance(data, dict):
        return
    usage = data.get("usage") or {}
    log_event("claude_call", issue, {
        "stage": stage,
        "model": ",".join(data.get("modelUsage") or {}),  # can name small helper models too
        "asked": asked,  # the --model it was started with
        "session_id": data.get("session_id", ""),
        "cost_usd": data.get("total_cost_usd", 0),
        "turns": data.get("num_turns", 0),
        "input_tokens": usage.get("input_tokens", 0),
        "cache_write_tokens": usage.get("cache_creation_input_tokens", 0),
        "cache_read_tokens": usage.get("cache_read_input_tokens", 0),
        "output_tokens": usage.get("output_tokens", 0),
    })
    if isinstance(data.get("result"), str):
        result.stdout = data["result"]


# Without these, agents load the signed-in person's own plugins and claude.ai
# connectors (Gmail, Drive...) and any .mcp.json in the target repo.
ISOLATION_FLAGS = ["--setting-sources", "project", "--strict-mcp-config"]

# One entry of a tools list; its rule in parentheses can hold spaces and commas.
_TOOL_RE = re.compile(r"(?:[^\s,()]|\((?:[^()]|\([^()]*\))*\))+")
_EDIT_TOOLS = ("Edit", "Write", "MultiEdit", "NotebookEdit")


def tool_flags(tools: str) -> list[str]:
    """The tool options for claude. A file tool without a path only works inside the folder
    the agent runs in, and never in .harness/ there. Claude Code checks only Edit(path) rules,
    which cover every tool that changes files."""
    entries = _TOOL_RE.findall(tools)
    if not any(entry.split("(")[0] in _EDIT_TOOLS for entry in entries):
        return ["--allowedTools", tools]
    limited = dict.fromkeys("Edit(./**)" if entry in _EDIT_TOOLS else entry for entry in entries)
    return ["--allowedTools", ",".join(limited), "--disallowedTools", "Edit(./.harness/**)"]


def run_claude(prompt: str, tools: str, stage: str, issue: str = "-", resume: str = "",
               env: dict[str, str] | None = None, model: str = "", on_tick=None) -> subprocess.CompletedProcess:
    if is_halted():
        return subprocess.CompletedProcess(["claude"], 1, "", "stopped by halt.lock")
    cmd = ["claude", "-p", prompt, *tool_flags(tools), "--output-format", "json", *ISOLATION_FLAGS]
    if not tools:  # --allowedTools only skips asking, and reading its own folder never asks
        cmd += ["--tools", ""]
    model = model or (load_config(CONFIG_FILE).get("CLAUDE_MODEL") if CONFIG_FILE.exists() else "")
    if model:
        cmd += ["--model", model]
    ticking = {"on_tick": on_tick} if on_tick else {}
    result = run([*cmd, "--resume", resume] if resume else cmd, until_halted=True, env=env, **ticking)
    if resume and result.returncode != 0 and "No conversation found" in (result.stdout or "") + (result.stderr or ""):
        # Claude Code deletes old sessions, and they only exist on the machine that ran them.
        result = run(cmd, until_halted=True, env=env, **ticking)
    return account_call(result, stage, issue, model or "")


def account_call(result, stage: str, issue: str, asked: str = "") -> subprocess.CompletedProcess:
    _log_claude_call(result, stage, issue, asked)
    bump_counter("daily_claude_calls")
    if usage_limited(result):
        state = _read_state()
        state["paused_until"] = time.time() + USAGE_LIMIT_PAUSE_SECONDS
        _write_state(state)
        log_event("usage_limit_pause", "-", {"seconds": str(USAGE_LIMIT_PAUSE_SECONDS)})
    return result


def is_paused() -> bool:
    return time.time() < _read_state().get("paused_until", 0)


# --- event log / state ---

def _fingerprint() -> str:
    """Of the factory's own scripts and prompts, to compare numbers between versions."""
    root, digest = Path(__file__).resolve().parent.parent, hashlib.sha256()
    for file in sorted([*root.glob("scripts/*.py"), *root.glob("prompts/*.md")]):
        digest.update(file.name.encode() + b"\0" + file.read_bytes().replace(b"\r\n", b"\n"))
    return digest.hexdigest()[:8]


VERSION = _fingerprint()  # at start, so an update during a run does not count for it


def log_event(event: str, issue: str, extra: dict | None = None) -> None:
    entry = {
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "event": event,
        "issue": str(issue),
        "version": VERSION,
    }
    entry.update(extra or {})
    with LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def issue_events(issue=None, file: Path | None = None) -> list[dict]:
    """Everything logged about this issue, or about all of them, oldest first."""
    file = file or LOG_FILE
    entries = []
    for line in file.read_text(encoding="utf-8").splitlines() if file.exists() else []:
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if issue is None or entry.get("issue") == str(issue):
            entries.append(entry)
    return entries


def last_build_session(issue) -> str:
    """Session id of the latest Builder call for this issue, or "" if there is none."""
    builds = [e for e in issue_events(issue) if e.get("event") == "claude_call" and e.get("stage") == "build"]
    return builds[-1].get("session_id", "") if builds else ""


def tell_person(text: str) -> None:
    """Send a Discord message, if DISCORD_WEBHOOK is set. A failure never gets in the way of the work."""
    try:
        url = load_config(CONFIG_FILE).get("DISCORD_WEBHOOK", "")
        if not url:
            return
        # Discord refuses Python's own User-Agent. No mentions: issue titles can hold "@everyone".
        body = json.dumps({"content": text[:1900], "allowed_mentions": {"parse": []}}).encode()
        urllib.request.urlopen(urllib.request.Request(url, body, {
            "Content-Type": "application/json", "User-Agent": "stream-factory"}), timeout=10).close()
    except (OSError, ValueError) as error:  # only its kind: the text can hold the secret address
        print(f"no Discord message sent: {type(error).__name__}")


def tell_about(issue, what: str) -> None:
    """The same, with the issue's title and link."""
    seen = run(["gh", "issue", "view", str(issue), "--json", "title,url", "-q", '.title + "\n" + .url']).stdout
    tell_person(f"{what}\n{seen}")


def ask_person(issue, what: str, detail: str) -> None:
    """Hand the issue to a person, and say on it what happened and what they can do."""
    keep_mark(issue, None)  # their next go-ahead approves the text as it is then
    set_state_label(issue, "needs-human")
    fence = "`" * 8  # longer than any the detail is likely to contain
    shown = f"\n\n{fence}\n{detail.strip()[-1500:]}\n{fence}" if detail.strip() else ""
    run(["gh", "issue", "comment", str(issue), "--body",
         f"{STOP_NOTE} {what}{shown}\n\nNothing was merged. To try again, comment with what to "
         "change (if anything) and add the `state:ready` label."])
    tell_about(issue, f"✋ **Needs you.** {what}")


def marks() -> dict:
    """Per issue, a fingerprint of its `## Try it` part as it was approved (tryit.py)."""
    try:
        return json.loads((HARNESS_DIR / "approved_try.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}


def keep_mark(issue, mark: str | None) -> None:
    kept = marks()
    if kept.pop(str(issue), None) is None and mark is None:
        return
    if mark is not None:
        kept[str(issue)] = mark
    (HARNESS_DIR / "approved_try.json").write_text(json.dumps(kept), encoding="utf-8")


def is_halted() -> bool:
    return HALT_FILE.exists()


def halt_daemon(reason: str) -> None:
    reason = f"{REPO}: {reason}" if REPO else reason
    HALT_FILE.write_text(reason, encoding="utf-8")
    log_event("halt", "-", {"reason": reason})


_DEFAULT_STATE = {"daily_cycles": 0, "daily_claude_calls": 0, "date": ""}


def _read_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        # A prior write could have been interrupted (crash/OOM/Ctrl-C)
        # leaving a truncated/partial file. Fall back to the documented
        # default rather than crashing the daemon loop on every tick.
        return dict(_DEFAULT_STATE)


def _write_state(state: dict) -> None:
    # Write to a temp file in the same directory and os.replace() it over
    # STATE_FILE, which is atomic on both POSIX and Windows -- unlike
    # write_text(), which truncates the file before writing and can leave
    # invalid partial JSON behind if the process dies mid-write.
    tmp = STATE_FILE.with_suffix(f"{STATE_FILE.suffix}.tmp{os.getpid()}")
    tmp.write_text(json.dumps(state), encoding="utf-8")
    os.replace(tmp, STATE_FILE)


def reset_daily_counters_if_new_day() -> None:
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state = _read_state()
    if state.get("date") != today:
        state["date"] = today
        state["daily_cycles"] = 0
        state["daily_claude_calls"] = 0
        _write_state(state)


def daily_limit_reached(config: dict) -> bool:
    """True until the count starts again at midnight UTC."""
    return get_counter("daily_claude_calls") >= cfg_int(config, "MAX_DAILY_CLAUDE_CALLS")


def tell_daily_limit(config: dict) -> None:
    """Say it once a day."""
    state = _read_state()
    if state.get("limit_told") == state.get("date"):
        return
    state["limit_told"] = state.get("date")
    _write_state(state)
    midnight = (int(time.time()) // 86400 + 1) * 86400  # Discord shows <t:...> in the reader's own time
    tell_person(f"⏸️ **Daily limit reached** ({config['MAX_DAILY_CLAUDE_CALLS']} Claude calls). It carries on by itself at <t:{midnight}:t>.")


def bump_counter(key: str) -> None:
    state = _read_state()
    state[key] = state.get(key, 0) + 1
    _write_state(state)


def get_counter(key: str) -> int:
    return _read_state().get(key, 0)


# --- per-stage cadence (independent intervals, survives restarts) ---

def get_last_run(stage: str) -> float:
    return _read_state().get(f"last_{REPO}{stage}_ts", 0.0)


def set_last_run(stage: str) -> None:
    state = _read_state()
    state[f"last_{REPO}{stage}_ts"] = time.time()
    _write_state(state)


# --- GitHub issue state machine ---

_RETRY_RE = re.compile(r"^retry:(\d+)$")


def get_retry_count(issue) -> int:
    result = run(["gh", "issue", "view", str(issue), "--json", "labels", "-q", ".labels[].name"])
    for line in result.stdout.splitlines():
        m = _RETRY_RE.match(line.strip())
        if m:
            return int(m.group(1))
    return 0


def set_retry_count(issue, n: int) -> None:
    old = get_retry_count(issue)
    run(["gh", "issue", "edit", str(issue), "--remove-label", f"retry:{old}"])
    run(["gh", "issue", "edit", str(issue), "--add-label", f"retry:{n}"])


# How verify.py hands work to a person. build.py reads what they wrote after it.
READY_NOTE = "Ready for you to merge"
STOP_NOTE = "**Stopped: this needs a person.**"
FIRST = "queue:first"  # label: before the older ones in its repo
# How lessons.py starts its comment. build.py must not take it for a person's words.
LESSON_HEADING = "### What the factory could learn"
NUMBERS_HEADING = "### What the factory's numbers say"  # stats.py, after every ten jobs
PLAN_HEADING = "### The Builder's plan"  # plan.py, while the Builder works; also not a person's words
LIVE_HEADING = "### The live site after merging"  # live.py; nor this
# In a rejection by verify.py: build.py then combines the branch with main before the Builder starts.
TOGETHER = "together with the newest main"
_STATES = ["triage","needs-approval", "ready", "in-progress", "in-review", "awaiting-merge", "needs-human"]


def set_state_label(issue, new_state: str) -> None:
    for s in _STATES:
        run(["gh", "issue", "edit", str(issue), "--remove-label", f"state:{s}"])
    run(["gh", "issue", "edit", str(issue), "--add-label", f"state:{new_state}"])


# --- test-file detection ---

# Anchored to filename/path conventions actually used by target repos
# (test_foo.py, tests/foo.py, foo_test.go, foo.spec.js, spec/foo_spec.rb,
# ...) rather than a bare "test|spec" substring search, which also matches
# non-test files like src/latest.py, contest_winners.py, or specification.md
# (issue #7).
TEST_FILE_RE = re.compile(
    r"(^|/)(tests?|specs?)(/|$)"
    r"|(^|/)(test|spec)_"
    r"|[._-](test|spec)[._-]",
    re.IGNORECASE,
)


def is_test_file(path: str) -> bool:
    return bool(TEST_FILE_RE.search(path))


# --- config.env loader ---

# Quotes only count when the value starts with one: an apostrophe inside an
# unquoted value must not swallow the comment behind it.
QUOTED_VALUE_RE = re.compile(r"""[^=#]*=\s*(?:"[^"]*"|'[^']*')""")
COMMENT_RE = re.compile(r"(?<!\S)#")  # at the start of a line or after a space


def load_config(path, own_on_top: bool = True) -> dict[str, str]:
    """Parses the existing KEY=VALUE config.env format (kept as-is so the
    file stays human-editable and compatible with the bash-era docs).
    While working on one of several repos, its own settings go on top."""
    config: dict[str, str] = {}
    lines = Path(path).read_text(encoding="utf-8").splitlines()
    if REPO_CONFIG and own_on_top:
        lines +=Path(REPO_CONFIG).read_text(encoding="utf-8").splitlines()
    for raw_line in lines:
        quoted = QUOTED_VALUE_RE.match(raw_line)
        comment = COMMENT_RE.search(raw_line, quoted.end() if quoted else 0)
        line = raw_line[:comment.start() if comment else None].strip()
        if not line or "=" not in line:
            continue
        key, _, value = line.partition("=")
        config[key.strip()] = value.strip().strip('"').strip("'")
    return config


def cfg_int(config: dict, key: str) -> int:
    return int(config[key])


def auto_merge(config: dict) -> bool:
    """Only an explicit true merges without a person."""
    return config.get("AUTO_MERGE", "").strip().lower() == "true"


def cfg_bool(config: dict, key: str) -> bool:
    return config[key].strip().lower() == "true"
