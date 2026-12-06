"""Small helpers shared by every module: time, files, processes."""
from __future__ import annotations

import datetime as _dt
import errno
import json
import os
import socket
import tempfile
import time


def now_ts() -> float:
    return time.time()


def iso(ts: float | None = None) -> str:
    """UTC timestamp in the form 2026-12-05T04:03:00Z."""
    if ts is None:
        ts = time.time()
    return _dt.datetime.fromtimestamp(int(ts), _dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_iso(s: str) -> float | None:
    try:
        d = _dt.datetime.strptime(s, "%Y-%m-%dT%H:%M:%SZ")
    except (TypeError, ValueError):
        return None
    return d.replace(tzinfo=_dt.timezone.utc).timestamp()


def node() -> str:
    """The physical machine this process runs on (may be a compute node)."""
    return socket.gethostname()


def pid_alive(pid: int) -> bool:
    if not isinstance(pid, int) or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except OSError as e:
        if e.errno != errno.EPERM:
            return False
    return not _zombie(pid)


def _zombie(pid: int) -> bool:
    """An exited process its parent has not reaped yet (seen: npm's codex launcher on Linux)."""
    try:
        with open("/proc/%d/stat" % pid, "rb") as f:
            return f.read().rsplit(b")", 1)[1].split()[0] == b"Z"
    except (OSError, IndexError):
        pass
    if os.path.isdir("/proc/self"):
        return False
    import subprocess
    try:
        out = subprocess.run(["ps", "-o", "stat=", "-p", str(pid)], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=0.5).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return out.startswith("Z")


def ensure_dir(path: str, mode: int = 0o700) -> str:
    os.makedirs(path, mode=mode, exist_ok=True)
    return path


def atomic_write(path: str, data, mode: int = 0o600) -> None:
    """Write via a temp file in the same directory, then rename."""
    if isinstance(data, str):
        data = data.encode("utf-8")
    d = os.path.dirname(path) or "."
    ensure_dir(d)
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=d)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def read_json(path: str, default=None):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def read_text(path: str) -> str:
    """The file's text; OSError if it cannot be read (callers decide)."""
    with open(path, "r", encoding="utf-8") as f:
        return f.read()


def write_json(path: str, obj) -> None:
    atomic_write(path, json.dumps(obj, indent=1, sort_keys=True) + "\n")


def touch(path: str) -> None:
    ensure_dir(os.path.dirname(path))
    with open(path, "a"):
        pass
    os.utime(path, None)


def mtime(path: str) -> float | None:
    try:
        return os.stat(path).st_mtime
    except OSError:
        return None


# Environment variables that show a process runs inside a coding-agent session.
# Claude Code: verified (its shell tool sets CLAUDECODE and CLAUDE_CODE_SESSION_ID).
# Codex: verified. OpenCode: the AgentHub plugin sets OPENCODE and OPENCODE_SESSION_ID in the agent's shell.
AGENT_ENV_MARKERS = (
    "CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "AGENTHUB_AGENT",
    "CODEX_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SANDBOX",  # verified (codex 0.162 shell tool)
    "OPENCODE", "OPENCODE_SESSION_ID",
)


def agent_session_marker() -> str:
    """Name of the first agent-session variable set in the environment, or ''."""
    for v in AGENT_ENV_MARKERS:
        if os.environ.get(v):
            return v
    return ""


class HumanOnly(Exception):
    pass


def require_human(command: str) -> None:
    """Human-only commands refuse to run from an agent's shell. A guardrail against an agent
    reinstalling or reconfiguring the tool on its own; not a security boundary."""
    m = agent_session_marker()
    if m:
        raise HumanOnly("`%s` is for the human: run it in your own terminal, not from an agent session "
                        "(detected %s in the environment)" % (command, m))
