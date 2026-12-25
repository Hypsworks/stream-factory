"""Runs the commands under an issue's `## Try it` heading in Linux namespaces, walled off."""
import argparse
import hashlib
import http.server
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

import build
import lib

SECONDS = 120  # for one command
MAX_CALLS = 3  # to Claude, in one run
CALL_SECONDS = 90  # for one of them; less than a command's time, which it is part of
READ_TOOLS = ("Read", "Glob", "Grep")
FILE_TOOLS = (*READ_TOOLS, "Edit", "Write")  # Claude Code keeps only these inside its folder, not a shell or the web
MAX_COMMANDS = 10
STARTED = "factory: protected"  # printed only once every protection is in place
SENT = "factory: would have been sent"
# WSL and virtual machines can reach their host over a channel (vsock) that a network namespace doesn't cut, so a
# seccomp filter, inherited by every program started later, is set before the sandbox and then runs it. It refuses
# vsock sockets and io_uring (which can open sockets unseen by the filter), and kills programs that use the other
# system call numbers of the machine (32-bit, x32). If it can't be set, this fails and nothing runs.
GUARD = r"""
import ctypes, os, platform, signal, struct, sys
arch, socket, socketpair = {"x86_64": (0xC000003E, 41, 53), "aarch64": (0xC00000B7, 198, 199)}[platform.machine()]
LOAD, IS, AT_LEAST, RETURN = 0x20, 0x15, 0x35, 0x06
ALLOW, REFUSE, KILL = 0x7FFF0000, 0x00050000, 0x80000000
rules = [(LOAD, 0, 0, 4), (IS, 1, 0, arch), (RETURN, 0, 0, KILL),
         (LOAD, 0, 0, 0), (AT_LEAST, 0, 1, 0x40000000), (RETURN, 0, 0, KILL),
         (IS, 0, 1, 425), (RETURN, 0, 0, REFUSE | 38),  # io_uring_setup: "not there"
         (IS, 2, 0, socket), (IS, 1, 0, socketpair), (RETURN, 0, 0, ALLOW),
         (LOAD, 0, 0, 16), (IS, 0, 1, 40), (RETURN, 0, 0, REFUSE | 1), (RETURN, 0, 0, ALLOW)]  # 40 is AF_VSOCK
code = ctypes.create_string_buffer(b"".join(struct.pack("HBBI", *rule) for rule in rules))
class Program(ctypes.Structure):
    _fields_ = [("length", ctypes.c_ushort), ("rules", ctypes.c_void_p)]
program = Program(len(rules), ctypes.addressof(code))
libc = ctypes.CDLL(None, use_errno=True)
zero, one = ctypes.c_ulong(0), ctypes.c_ulong(1)
# 38: no new privileges, which an ordinary user needs before 22: set a seccomp filter (mode 2)
if libc.prctl(38, one, zero, zero, zero) or libc.prctl(22, ctypes.c_ulong(2), ctypes.byref(program), zero, zero):
    sys.exit("the seccomp filter could not be set: " + os.strerror(ctypes.get_errno()))
for name in (signal.SIGPIPE, signal.SIGXFSZ):
    signal.signal(name, signal.SIG_DFL)  # Python ignores them, and programs would inherit that
os.execvp(sys.argv[1], sys.argv[1:])
"""
STANDINS = {
    "gh": r"""#!/bin/sh
all="$*"
while :; do case $1 in -R|--repo) shift 2 ;; -R*|--repo=*) shift ;; *) break ;; esac; done
case "$1 $2" in
  "api "*) case " $* " in *" -f"*|*" -F"*|*" --field"*|*" --raw-field"*|*" --input"*) ;;
    *" -X GET "*|*" --method GET "*) read=1 ;; *" -X"*|*" --method"*) ;; *) read=1 ;; esac ;;
  *" view"|*" list"|*" status"|*" diff"|*" checks"|"search "*|"status "*) read=1 ;;
esac
if [ "$read" ]; then echo "gh: reading from GitHub is not possible while trying a change out" >&2; exit 1; fi
echo "gh $all" >>/tmp/.sent
for a; do case $a in -|*=-|*=@-) cat >>/tmp/.sent ;; esac; done
""",
    "git": r"""#!/bin/sh
skip=
for a; do
  if [ "$skip" ]; then skip=; continue; fi
  case $a in -C|-c) skip=1 ;; -*) ;; push) echo "git $*" >>/tmp/.sent; exit 0 ;; *) break ;; esac
done
exec /usr/bin/git "$@"
""",
    "claude": r"""#!/bin/sh
id=$(mktemp /factory-calls/XXXXXX) || exit 1
printf '%s\0' "$(pwd -P)" "$@" >"$id.args"; cat >"$id.stdin"; : >"$id.ready"
until [ -s "$id.done" ]; do sleep 0.2; done
cat "$id.out"; exit "$(cat "$id.done")"
"""}
# Any step that fails ends the script (set -e), so a command never runs half protected.
SANDBOX = r"""set -e
root=$1 copy=$2 tools=$3 modules=$4 limit=$5
mount -t tmpfs tmpfs "$root"
cd "$root"
mkdir usr proc dev tmp etc work factory-bin factory-calls old
for d in /bin /sbin /lib /lib32 /lib64; do
  if [ -L $d ]; then ln -s "$(readlink $d)" ".$d"; elif [ -d $d ]; then mkdir ".$d"; mount --rbind $d ".$d"; fi
done
mount --rbind /usr usr
# Of /opt only the browsers: the factory and its keys can be there. Browsers and workerd ask how many processors there are,
# and workerd doesn't start without the public certificates.
for f in /etc/alternatives /etc/ld.so.cache /etc/passwd /etc/group /etc/hosts /etc/nsswitch.conf /etc/localtime /etc/fonts /etc/ssl/certs \
         /opt/chrome-headless-shell /opt/google /sys/devices/system/cpu; do
  if [ -d $f ]; then mkdir -p ".$f"; mount --rbind $f ".$f"; elif [ -f $f ]; then touch ".$f"; mount --bind $f ".$f"; fi
done
mount --rbind "$tools" factory-bin
for m in $(awk -v r="$root/" 'index($5, r) == 1 {print $5}' /proc/self/mountinfo); do mount -o remount,bind,ro "$m"; done
mount -t tmpfs -o size=512m,mode=1777 tmpfs tmp
mount -t tmpfs -o mode=755 tmpfs dev
for n in null zero random urandom; do touch dev/$n; mount --bind /dev/$n dev/$n; done
ln -s /proc/self/fd dev/fd
for n in 0:stdin 1:stdout 2:stderr; do ln -s fd/${n%:*} dev/${n#*:}; done
mkdir dev/shm; mount -t tmpfs -o size=512m,mode=1777 tmpfs dev/shm  # browsers need it
mount -t proc -o "$([ "$7" ] && echo rw || echo ro)" proc proc  # rw to map a user, see below
mount --rbind "$copy" work
side=$(dirname "$root")
if [ -d "$side/calls" ]; then mount --rbind "$side/calls" factory-calls; fi
if [ -n "$modules" ]; then mkdir -p ".$modules"; mount --rbind "$modules" ".$modules"; mount -o remount,bind,ro ".$modules"; fi
if [ "$8" ]; then  # tools write caches in node_modules: those land in a folder beside the copy, never in the original
  mount -t overlay -o "userxattr,lowerdir=$8,upperdir=$side/changes,workdir=$side/overlay" overlay work/node_modules
fi
pivot_root . old
cd /work
umount -l /old
rmdir /old
mount -o remount,bind,ro /
ip link set lo up 2>/dev/null || true
if [ "$7" ]; then  # a browser's own sandbox refuses root, so the command gets another user; making it needs setfcap
  as="setpriv --no-new-privs --inh-caps=-all --bounding-set=-all,+setfcap"
  user="unshare --user --map-user=$7 --map-group=$7"
  # A fresh repository of what is committed, made in here because git reads files of the change.
  $as $user sh -ec 'mkdir "$HOME"; git init -q -b main; git update-index -z --add --stdin </factory-bin/.tracked
    git -c user.name=factory -c user.email=factory@localhost commit -q --allow-empty -m "The version being checked"'
fi
echo '""" + STARTED + r"""'
code=0
if [ "$7" ]; then  # output as it comes, so none is lost when the run is stopped
  $as timeout -s KILL "$limit" $user bash -c "$6" || code=$?
  exit $code
fi
setpriv --no-new-privs --inh-caps=-all --bounding-set=-all timeout -s KILL "$limit" bash -c "$6" >/tmp/.out 2>&1 || code=$?
tail -c 100000 /tmp/.out
printf '\n%s\n' '""" + SENT + r"""'
tail -c 20000 /tmp/.sent 2>/dev/null || true
exit $code
"""
SECRET_RE = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|\Z)"
    r"|\b(?:sk-|gh[pousr]_|github_pat_|xox[abprs]-|AKIA|AIza)[\w-]{10,}"
    r"|\beyJ[\w-]{10,}\.[\w-]+\.[\w-]+"
    r"|https://[\w.]*discord(?:app)?\.com/api/webhooks/\S+"
    r"|(?<=://)[^/\s:@]*:[^/\s@]+(?=@)"
    r"|(?i:bearer\s+|authorization[\"']?\s*[=:]\s*[\"']?(?:[a-z]+\s+)?"
    r"|(?:api[_-]?key|[_-]key|token|secret|passw(?:or)?d)[\w-]*[\"']?\s*[=:]\s*[\"']?)[^\s\"',;]{8,}", re.DOTALL)


class Unprotected(Exception):
    """This machine can't wall a run off, so nothing was run."""


ran_open = False  # set once something ran without protection, for the report


def _wall(root: Path, work: Path, tools: Path, packages: str, seconds: int, command: str, user: str = "") -> list[str]:
    """Runs a shell command without network. With a user id: as that user, in a git repository, its output as it comes."""
    return ["unshare", "--user", "--map-root-user", "--mount", "--net", "--ipc", "--pid", "--fork",
            "--kill-child", sys.executable, "-I", "-c", GUARD, "sh", "-c", SANDBOX, "sh", str(root), str(work), str(tools),
            "", str(seconds), command, user, packages]


def _project() -> tuple[list[str], str]:
    """The committed files of the current folder, and the folder of its installed packages, or ""."""
    listed = lib.run(["git", "ls-files", "-z"], errors="surrogateescape").stdout.split("\0")
    files = [f for f in listed if f and (os.path.islink(f) or os.path.isfile(f))]
    committed = any(f.split("/")[0] == "node_modules" for f in files)  # a link the branch committed could point anywhere
    return files, str(Path("node_modules").resolve()) if Path("node_modules").is_dir() and not committed else ""


def _duplicate(work: Path, files: list[str] | None, packages: str) -> None:
    """Copy the current folder to work, or make it empty without files, with a place for the packages."""
    if files is None:
        work.mkdir()
    else:
        tracked = {part for f in files for part in (Path(f), *Path(f).parents)}  # these are copied whatever their name
        shutil.copytree(".", work, symlinks=True, ignore=lambda folder, names: [
            n for n in names if n == ".git" or n in ("node_modules", ".harness", "config.env") and Path(folder, n) not in tracked])
    for folder in (work / "node_modules", work.parent / "changes", work.parent / "overlay") if packages else ():
        folder.mkdir()


def fresh_folder(folder: Path) -> Path:
    """Make this folder if needed. The branch can have committed a link or a file there."""
    if folder.is_symlink() or folder.is_file():
        folder.unlink()
    folder.mkdir(exist_ok=True)
    return folder


def _pictures(folder: Path) -> dict[str, bytes]:  # the project's code made these: a link must not be followed
    return {f.name: f.read_bytes() for f in sorted(folder.glob("*.png")) if not folder.is_symlink() and f.is_file() and not f.is_symlink()}


_MERGED = {"capture_output": False, "stdout": subprocess.PIPE, "stderr": subprocess.STDOUT}


def open_run(cmd: list[str], shots: str = "", merge: bool = False) -> tuple[subprocess.CompletedProcess, dict[str, bytes]]:
    """project_run without the protection, right in the current folder."""
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_CONFIG_")}  # verify.without_hooks is not for tests
    if shots:
        env["SCREENSHOTS"] = str(fresh_folder(Path(shots)).resolve())
    result = lib.run(cmd, until_halted=True, env=env, **(_MERGED if merge else {}))
    return result, _pictures(Path(shots)) if shots else {}


def _closed_run(cmd: list[str], files: list[str] | None, packages: str, shots: str = "", merge: bool = False):
    """(result, pictures, "") of a closed-off run on a duplicate, or (None, {}, why it did not start)."""
    with tempfile.TemporaryDirectory(prefix="factory-run-") as scratch:
        work, root, tools = Path(scratch, "work"), Path(scratch, "root"), Path(scratch, "bin")
        try:
            _duplicate(work, files, packages)
            root.mkdir()
            tools.mkdir()
            (tools / ".tracked").write_bytes(os.fsencode("\0".join(files or [])))
            (tools / "python").symlink_to("/usr/bin/python3")  # last on the PATH, for machines with only python3
            env = {"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:/factory-bin", "HOME": "/tmp/home", "LANG": "C.UTF-8"}
            if shots:
                fresh_folder(work / shots)
                env["SCREENSHOTS"] = f"/work/{shots}"
            wall = _wall(root, work, tools, packages, lib.MAX_RUN_SECONDS + 60, shlex.join(cmd), str(os.getuid()))
            result = lib.run(wall, until_halted=True, env=env, stdin=subprocess.DEVNULL, **(_MERGED if merge else {}))
            _, started, output = (result.stdout or "").partition(STARTED + "\n")
            if started or lib.is_halted():
                result.stdout = output
                return result, _pictures(work / shots) if shots else {}, ""
            return None, {}, (result.stderr or result.stdout or "").strip()[-300:] or "it did not start"
        except OSError as error:
            return None, {}, str(error)


def project_run(cmd: list[str], shots: str = "", merge: bool = False) -> tuple[subprocess.CompletedProcess, dict[str, bytes]]:
    """The one way the factory runs a project's tests, check and prove: on a throwaway duplicate of the
    current folder, with no network, logins or keys. shots names the folder in it for $SCREENSHOTS, whose
    PNGs are returned. merge puts both outputs in stdout. Raises Unprotected unless OPEN_TESTS=true."""
    global ran_open
    problem = "It needs Linux with `unshare` and `setpriv`, and a user other than root."
    if shutil.which("unshare") and shutil.which("setpriv") and os.getuid():
        files, packages = _project()
        problem = _closed_run(["true"], None, packages)[2]  # with nothing of the change, so a failure is the machine's
        if not problem:
            result, pictures, problem = _closed_run(cmd, files, packages, shots, merge)
            if problem:  # the change can cause this itself, so it must never lead to a run without protection
                result = subprocess.CompletedProcess(cmd, 1, "", f"The project's files could not be prepared for a closed-off run: {problem}")
            return result, pictures
    config = lib.load_config(lib.CONFIG_FILE) if lib.CONFIG_FILE.exists() else {}
    if config.get("OPEN_TESTS", "").strip().lower() != "true":
        raise Unprotected(problem)
    ran_open = True
    lib.log_event("open_run", "-", {"problem": problem})
    return open_run(cmd, shots, merge)


def redact(text: str, config: dict) -> str:
    for name, value in config.items():
        if value and re.search("KEY|TOKEN|SECRET|PASSWORD|WEBHOOK", name):
            text = text.replace(value, "[key removed]")
    return SECRET_RE.sub("[key removed]", text)


def section(text: str) -> str:
    found, fence, inside = [], "", False
    for line in text.replace("\r\n", "\n").split("\n"):
        if not fence and re.match(r"#{1,2}\s", line):
            inside = bool(re.match(r"##\s+try it\s*$", line, re.IGNORECASE))
        marker = re.match(r"\s*(```|~~~)", line)
        if marker and fence in ("", marker[1]):
            fence = "" if fence else marker[1]
        if inside:
            found.append(line)
    return "\n".join(found).strip()


def commands(part: str) -> list[str]:
    """Every line of its code blocks is one command; a trailing backslash joins lines."""
    blocks = re.findall(r"^[ \t]*(```|~~~)[^\n]*\n(.*?)^[ \t]*\1", part + "\n", re.MULTILINE | re.DOTALL)
    lines = "\n".join(body for _, body in blocks).replace("\\\n", " ").split("\n")
    return [line.strip() for line in lines if line.strip() and not line.strip().startswith("#")]


def _mark(text: str) -> str:
    return hashlib.sha256(section(text).encode()).hexdigest()


def approve(issue, body: str) -> None:
    if str(issue) not in lib.marks():
        lib.keep_mark(issue, _mark(body))


def changed(issue, text: str) -> bool:
    mark = lib.marks().get(str(issue))
    return bool(section(text)) if mark is None else mark != _mark(text)


class _Options(argparse.ArgumentParser):
    def error(self, message):
        raise ValueError(message)


OPTIONS = _Options(add_help=False, allow_abbrev=False)  # what a call may use; any other option is refused
OPTIONS.add_argument("-p", "--print", action="store_true")
OPTIONS.add_argument("--strict-mcp-config", action="store_true")
for _name in ("--output-format", "--model", "--setting-sources", "--system-prompt", "--append-system-prompt"):
    OPTIONS.add_argument(_name)
for _names in (["--tools"], ["--allowedTools", "--allowed-tools"], ["--disallowedTools", "--disallowed-tools"]):
    OPTIONS.add_argument(*_names, nargs="*", action="extend")
OPTIONS.add_argument("prompt", nargs="*")


def _tools(asked: argparse.Namespace, builder: str) -> tuple[list[str], list[str]]:
    """(The real claude's tools that the Builder has too, the change's deny rules). Asking for more by name refuses."""
    def entries(values) -> list[str]:  # "Read(./**)" is the same as "Read": every tool stays inside the folder
        return [entry.removesuffix("(./**)") for entry in lib._TOOL_RE.findall(" ".join(values or []))]

    has = set(entries([builder]))
    if has & {"Edit", "Write"}:
        has |= {"Edit", "Write"}
    named = entries(asked.tools) + entries(asked.allowedTools)
    more = [entry for entry in named if entry not in has or entry not in FILE_TOOLS]
    if more:
        raise ValueError(f"it asks for {', '.join(more)}. A call gets at most the Builder's {', '.join(FILE_TOOLS)}")
    given = entries(asked.tools) if asked.tools is not None else [*READ_TOOLS, *named]  # no --tools: it can still read
    denied = lib._TOOL_RE.findall(text := " ".join(asked.disallowedTools or []))
    # Claude Code checks a path only in Read and Edit rules. Edit covers every tool that changes files.
    rules = [re.sub(r"^(Write|MultiEdit|NotebookEdit)\(", "Edit(", rule) for rule in denied]
    if re.sub(r"[\s,]", "", lib._TOOL_RE.sub("", text)) or any(r.startswith(("Glob(", "Grep(")) for r in rules):
        raise ValueError(f"--disallowedTools {text} can't be enforced")
    return [tool for tool in dict.fromkeys(given) if tool in has and tool not in denied], rules


def _read(path: Path) -> str:  # the commands write these files: a link or a pipe put there must not be followed
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as file:
        if not stat.S_ISREG(os.fstat(file.fileno()).st_mode):
            raise OSError(f"{path.name} is not a file")
        return file.read(100_000).decode("utf-8", "replace")


def _login() -> tuple[str, str]:  # (variable claude takes it from, what the factory signs in with); never to renew
    for name in ("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY", "CLAUDE_CODE_OAUTH_TOKEN"):
        if value := os.environ.get(name):
            return name, value
    file = Path(os.environ.get("CLAUDE_CONFIG_DIR") or Path.home() / ".claude") / ".credentials.json"
    try:
        saved = json.loads(file.read_text(encoding="utf-8"))["claudeAiOauth"]
        token, left = str(saved["accessToken"]), saved["expiresAt"] / 1000 - time.time()
    except (OSError, ValueError, KeyError, TypeError):
        raise ValueError("the factory's saved login can't be read") from None
    if left < 300:
        raise ValueError("the factory's login expires within 5 minutes; its next own call renews it")
    return "CLAUDE_CODE_OAUTH_TOKEN", token


class _Relay(http.server.BaseHTTPRequestHandler):  # adds the real login outside Claude's walls, so it is never inside
    def do_POST(self):
        header, expected, real = self.server.login
        if self.headers.get(header) != expected or not self.path.startswith("/"):
            return self.send_error(401)
        body = self.rfile.read(int(self.headers.get("content-length") or 0))
        sent = {n: v for n, v in self.headers.items() if n.lower() not in ("host", "content-length", "connection", "accept-encoding", "authorization", "x-api-key")}
        request = urllib.request.Request(self.server.upstream + self.path, body, {**sent, header: real})
        try:
            reply = urllib.request.urlopen(request, timeout=CALL_SECONDS)
        except urllib.error.HTTPError as error:
            reply = error
        with reply:
            self.send_response(reply.status)
            self.send_header("content-type", reply.headers.get("content-type", ""))
            self.end_headers()
            while chunk := reply.read1(65536):
                self.wfile.write(chunk)

    log_message = lambda self, *args: None


class _Calls:
    def __init__(self, issue, config: dict, scratch: Path):
        self.issue, self.config, self.scratch, self.records, self.hidden = issue, config, scratch, [], {}
        (scratch / "calls").mkdir()

    def serve(self, stop: threading.Event) -> None:
        while not stop.wait(0.2):
            for ready in (self.scratch / "calls").glob("*.ready"):
                try:
                    ready.unlink()
                    folder, *args = _read(ready.with_suffix(".args")).split("\0")[:-1] or [""]
                    code, text = self.answer(args, _read(ready.with_suffix(".stdin")), folder)
                    for suffix, content in ((".out", text), (".done", code)):
                        with open(ready.with_suffix(suffix), "x", encoding="utf-8") as file:  # "x": never through a link
                            file.write(f"{content}\n")
                except OSError as error:
                    lib.log_event("try_it_call", self.issue, {"outcome": f"failed: {type(error).__name__}"})

    def answer(self, argv: list[str], stdin: str, folder: str = "/work") -> tuple[int, str]:
        record = {"asked": " ".join(argv), "tools": "none given", "outcome": "refused", "answer": ""}
        self.records.append(record)
        asked = None
        try:
            if len(self.records) > MAX_CALLS:
                raise ValueError(f"only {MAX_CALLS} calls to Claude are allowed in one run")
            asked = OPTIONS.parse_intermixed_args(argv)
            if folder != "/work":  # Claude runs there, so elsewhere its folder and relative rules would differ
                raise ValueError("it must be made from the top of the copy")
            prompt = "\n\n".join([*asked.prompt, stdin.replace("\0", "")]).strip()
            system = [f"--{name.replace('_', '-')}={value}" for name in ("system_prompt", "append_system_prompt") if (value := getattr(asked, name)) is not None]
            record["asked"] = "\n".join([*system, prompt])
            tools, denied = _tools(asked, self.config.get("BUILDER_TOOLS", build.DEFAULT_TOOLS))
            record["tools"] = ", ".join(tools) or "none"
            if not prompt:
                raise ValueError("it has no prompt")
            code, text, record["outcome"] = self.call(prompt, tools, system, denied)
        except (ValueError, OSError) as error:
            code, text = 1, f"factory: call to Claude refused: {error}"
        record["answer"] = text
        lib.log_event("try_it_call", self.issue, {"tools": record["tools"], "outcome": record["outcome"]})
        if asked and asked.output_format == "json":
            text = json.dumps({"type": "result", "is_error": code != 0, "result": text})
        return code, text

    def call(self, prompt: str, tools: list[str], system: list[str], denied: list[str]) -> tuple[int, str, str]:
        lib.reset_daily_counters_if_new_day()
        if lib.is_halted() or lib.is_paused():
            raise ValueError("the factory is stopped or pausing after a usage limit")
        if lib.daily_limit_reached(self.config):
            raise ValueError("the daily limit of Claude calls is reached, it starts again at midnight UTC")
        name, real = _login()
        self.hidden["LOGIN_TOKEN"] = real  # the second safeguard: redact() takes it out of all that is shown
        claude = Path(shutil.which("claude") or "/usr/bin/claude").resolve()
        folder = self.scratch / "claude"  # its own root, and nothing in its calls and tools folders
        for part in ("root", "calls", "tools"):
            (folder / part).mkdir(parents=True, exist_ok=True)
        rules = [r for r, of in (("Read(./**)", READ_TOOLS), ("Edit(./**)", ("Edit", "Write"))) if set(of) & set(tools)]
        command = shlex.join([  # walled like a command, but with the network; a prompt must not be read as an option
            str(claude), "-p", " " + prompt if prompt.startswith("-") else prompt, "--tools", ",".join(tools),
            *(["--allowedTools", ",".join(rules)] if rules else []), "--disallowedTools", ",".join(["Read(//proc/**)", *denied]),
            "--setting-sources", "user", "--strict-mcp-config", *system, "--output-format", "json",
            *(["--model", self.config["CLAUDE_MODEL"]] if self.config.get("CLAUDE_MODEL") else [])])
        wall = ["unshare", "--user", "--map-root-user", "--mount", "--ipc", "--pid", "--fork", "--kill-child", sys.executable, "-I", "-c", GUARD,
                "sh", "-c", SANDBOX, "sh", str(folder / "root"), str(self.scratch / "work"), str(folder / "tools"),
                "" if str(claude).startswith("/usr/") else str(claude.parent), str(CALL_SECONDS), command]
        stand_in = secrets.token_hex(16)  # all Claude ever has, and only the relay of this call takes it
        header, kind = ("x-api-key", "") if name == "ANTHROPIC_API_KEY" else ("authorization", "Bearer ")
        relay = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Relay)
        relay.login, relay.upstream = (header, kind + stand_in, kind + real), os.environ.get("ANTHROPIC_BASE_URL") or "https://api.anthropic.com"
        threading.Thread(target=relay.serve_forever, daemon=True).start()
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/tmp", "LANG": "C.UTF-8", name: stand_in,
               "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{relay.server_port}", "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1"}
        started = time.monotonic()
        try:
            result = lib.run(wall, until_halted=True, env=env, stdin=subprocess.DEVNULL)
        finally:
            relay.shutdown()
            relay.server_close()
        marker, _, output = (result.stdout or "").partition("\n")
        if marker != STARTED:
            raise ValueError(f"this machine can't keep Claude inside the copy. {(result.stderr or '').strip()[-300:]}")
        output = output.rpartition(f"\n{SENT}\n")[0]
        result.stdout = next((line for line in reversed(output.splitlines()) if line.startswith("{")), output)
        lib.account_call(result, "try_it", self.issue)
        outcome = f"stopped: took longer than {CALL_SECONDS} seconds" if time.monotonic() - started >= CALL_SECONDS else "failed"
        text = (result.stdout or result.stderr or outcome).replace(real, "[key removed]").strip()
        return (0, text, "answered") if result.returncode == 0 else (1, text[-2000:], outcome)


def _execute(todo: list[str], scratch: Path) -> tuple[list[tuple[str, str, str]], str, str]:
    """(command, result, output) for each, what would have been sent, and why they could not run, or ""."""
    done, sent = [], ""
    if not shutil.which("unshare") or not shutil.which("setpriv"):
        return done, sent, "It needs Linux with `unshare` and `setpriv`."
    work, root, tools = scratch / "work", scratch / "root", scratch / "bin"
    files, packages = _project()
    _duplicate(work, files, packages)
    root.mkdir()
    tools.mkdir()
    for name, script in STANDINS.items():
        (tools / name).write_text(script, encoding="utf-8")
        (tools / name).chmod(0o755)
    env = {"PATH": "/factory-bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/tmp", "LANG": "C.UTF-8"}
    for command in todo:
        started = time.monotonic()
        result = lib.run(_wall(root, work, tools, packages, SECONDS, command), until_halted=True, env=env,
                         stdin=subprocess.DEVNULL)
        marker, _, output = (result.stdout or "").partition("\n")
        if marker != STARTED:
            return done, sent, (result.stderr or "").strip()[-300:] or "the protection could not be set up"
        output, _, would = output.rpartition(f"\n{SENT}\n")
        sent += would
        if result.returncode != 0 and time.monotonic() - started >= SECONDS:
            outcome = f"stopped: took longer than {SECONDS} seconds"
        else:
            outcome = "passed" if result.returncode == 0 else f"failed with exit code {result.returncode}"
        done.append((command, outcome, output.strip()))
    return done, sent, ""


def run(issue, issue_text: str, config: dict) -> tuple[str, str]:
    todo = commands(section(issue_text))
    if not todo:
        return "", "The `## Try it` part has no command in a code block." if section(issue_text) else "The issue had no `## Try it`."
    with tempfile.TemporaryDirectory(prefix="factory-try-") as scratch:
        calls, stop = _Calls(issue, config, Path(scratch)), threading.Event()
        server = threading.Thread(target=calls.serve, args=(stop,), daemon=True)
        server.start()
        try:
            done, sent, problem = _execute(todo[:MAX_COMMANDS], Path(scratch))
        except OSError as error:
            done, sent, problem = [], "", str(error)
        finally:
            stop.set()
            server.join()  # a call still being answered ends by its own time limit

    def clean(text: str, keep: int) -> str:
        return redact(text, {**config, **calls.hidden})[-keep:].replace("`" * 8, "'")  # cut after, so no key is cut in half

    def shown(keep: int) -> str:
        parts = [f"$ {clean(command, 500)}\n[{outcome}]\n{clean(output, keep)}" for command, outcome, output in done]
        if problem:
            parts.append(clean(f"Not run: this machine can't keep the commands protected. {problem}", 600))
        if len(todo) > MAX_COMMANDS:
            parts.append(f"Only the first {MAX_COMMANDS} commands are run.")
        for number, call in enumerate(calls.records[:MAX_CALLS + 1], 1):  # one refusal for too many is enough
            parts.append(f"Call {number} to Claude, tools: {call['tools']} [{call['outcome']}]\n"
                         f"Asked: {clean(call['asked'], keep)}\nAnswer: {clean(call['answer'], keep)}")
        parts.append("Would have been sent:\n" + (clean(sent.strip(), keep) or "nothing"))
        return "\n\n".join(parts)

    lib.log_event("try_it", issue, {"results": [outcome for _, outcome, _ in done], "problem": redact(problem, config)})
    return shown(3000), "{0}\n{1}\n{0}".format("`" * 8, shown(600))
