"""Runs the commands under an issue's `## Try it` heading in Linux namespaces, walled off."""
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

import lib

SECONDS = 120  # for one command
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
"""}
# Any step that fails ends the script (set -e), so a command never runs half protected.
SANDBOX = r"""set -e
root=$1 copy=$2 tools=$3 modules=$4 limit=$5
mount -t tmpfs tmpfs "$root"
cd "$root"
mkdir usr proc dev tmp etc work factory-bin old
for d in /bin /sbin /lib /lib32 /lib64; do
  if [ -L $d ]; then ln -s "$(readlink $d)" ".$d"; elif [ -d $d ]; then mkdir ".$d"; mount --rbind $d ".$d"; fi
done
mount --rbind /usr usr
for f in /etc/alternatives /etc/ld.so.cache /etc/passwd /etc/group; do
  if [ -d $f ]; then mkdir ".$f"; mount --rbind $f ".$f"; elif [ -f $f ]; then touch ".$f"; mount --bind $f ".$f"; fi
done
mount --rbind "$tools" factory-bin
for m in $(awk -v r="$root/" 'index($5, r) == 1 {print $5}' /proc/self/mountinfo); do mount -o remount,bind,ro "$m"; done
mount -t tmpfs -o size=512m,mode=1777 tmpfs tmp
mount -t tmpfs -o mode=755 tmpfs dev
for n in null zero random urandom; do touch dev/$n; mount --bind /dev/$n dev/$n; done
ln -s /proc/self/fd dev/fd
mount -t proc -o ro proc proc
mount --rbind "$copy" work
if [ -n "$modules" ]; then mkdir -p ".$modules"; mount --rbind "$modules" ".$modules"; mount -o remount,bind,ro ".$modules"; fi
pivot_root . old
cd /work
umount -l /old
rmdir /old
mount -o remount,bind,ro /
ip link set lo up 2>/dev/null || true
echo '""" + STARTED + r"""'
code=0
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


def _execute(todo: list[str], scratch: Path) -> tuple[list[tuple[str, str, str]], str, str]:
    """(command, result, output) for each, what would have been sent, and why they could not run, or ""."""
    done, sent = [], ""
    if not shutil.which("unshare") or not shutil.which("setpriv"):
        return done, sent, "It needs Linux with `unshare` and `setpriv`."
    work, root, tools = scratch / "work", scratch / "root", scratch / "bin"
    shutil.copytree(".", work, symlinks=True,
                    ignore=shutil.ignore_patterns(".git", "node_modules", ".harness", "config.env"))
    modules = ""
    if Path("node_modules").is_dir():
        modules = str(Path("node_modules").resolve())
        (work / "node_modules").symlink_to(modules)
    root.mkdir()
    tools.mkdir()
    for name, script in STANDINS.items():
        (tools / name).write_text(script, encoding="utf-8")
        (tools / name).chmod(0o755)
    env = {"PATH": "/factory-bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin", "HOME": "/tmp", "LANG": "C.UTF-8"}
    for command in todo:
        started = time.monotonic()
        result = lib.run(["unshare", "--user", "--map-root-user", "--mount", "--net", "--ipc", "--pid", "--fork",
                          "--kill-child", sys.executable, "-I", "-c", GUARD,
                          "sh", "-c", SANDBOX, "sh", str(root), str(work), str(tools),
                          modules, str(SECONDS), command], until_halted=True, env=env, stdin=subprocess.DEVNULL)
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
        try:
            done, sent, problem = _execute(todo[:MAX_COMMANDS], Path(scratch))
        except OSError as error:
            done, sent, problem = [], "", str(error)

    def clean(text: str, keep: int) -> str:
        return redact(text, config)[-keep:].replace("`" * 8, "'")  # cut after, so no key is cut in half

    def shown(keep: int) -> str:
        parts = [f"$ {clean(command, 500)}\n[{outcome}]\n{clean(output, keep)}" for command, outcome, output in done]
        if problem:
            parts.append(clean(f"Not run: this machine can't keep the commands protected. {problem}", 600))
        if len(todo) > MAX_COMMANDS:
            parts.append(f"Only the first {MAX_COMMANDS} commands are run.")
        parts.append("Left to do: calls to Claude from inside this run are not built yet.")
        parts.append("Would have been sent:\n" + (clean(sent.strip(), keep) or "nothing"))
        return "\n\n".join(parts)

    lib.log_event("try_it", issue, {"results": [outcome for _, outcome, _ in done], "problem": redact(problem, config)})
    return shown(3000), "{0}\n{1}\n{0}".format("`" * 8, shown(600))
