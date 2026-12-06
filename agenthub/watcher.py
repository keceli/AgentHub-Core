"""Turn watcher: one detached process per agent while it is ``active`` or ``waiting``.

Claude Code sends no hook event for three things (seen on v2.1.337):
  * Esc while the model writes text or runs a tool: no Stop, no PostToolUseFailure, no idle_prompt;
  * Esc at a permission prompt (deny): nothing;
  * approval of a permission prompt: nothing until the tool has finished.
The watcher covers them by polling, every few seconds:
  * the session transcript: a user entry "[Request interrupted by user..." written after the
    current state began means the turn is over -> idle. Any other new entry while waiting means
    the prompt was answered -> active;
  * the harness's child processes while waiting: a new one (the approved command) -> active;
  * the harness process itself: gone -> sweep the session to stopped.
Both signals rely on undocumented behaviour (transcript format, process tree). If they change,
the watcher simply sees nothing and the state behaves as without it.
It exits as soon as the state is neither active nor waiting. From step 3 it will also run the
30-minute stuck check.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

from . import config, core, publish, sessions, util

INTERVAL = float(os.environ.get("AGENTHUB_WATCH_INTERVAL", "5"))
STUCK_AFTER = float(os.environ.get("AGENTHUB_STUCK_AFTER", str(30 * 60)))
MAX_LIFETIME = 48 * 3600
# Harnesses whose hooks run under a shared server that outlives the terminal window: the session's
# process is the terminal client (found by terminal and folder), and its sessions are watched until it exits.
SERVER_HARNESSES = ("codex", "opencode")
TAIL_BYTES = 256 * 1024
INTERRUPT_PREFIX = "[Request interrupted by user"


# ---------------------------------------------------------------- signals

def _entry_time(e: dict) -> float:
    """Transcript timestamps look like 2026-12-05T07:55:11.123Z; keep the fraction."""
    ts = e.get("timestamp", "")
    if not isinstance(ts, str) or len(ts) < 19:
        return 0.0
    base = util.parse_iso(ts[:19] + "Z") or 0.0
    frac = ts[19:].rstrip("Z")
    if base and frac.startswith("."):
        try:
            base += float("0" + frac)
        except ValueError:
            pass
    return base


def _texts(e: dict) -> list:
    c = (e.get("message") or {}).get("content")
    if isinstance(c, str):
        return [c]
    out = []
    if isinstance(c, list):
        for x in c:
            if isinstance(x, dict) and isinstance(x.get("text"), str):
                out.append(x["text"])
    return out


CODEX_INTERRUPT = ("turn_aborted",)  # event_msg payload type; UNVERIFIED (the Interrupt hook is primary)


def _is_entry(e: dict) -> bool:
    """A conversation entry: Claude Code user/assistant lines, or any timestamped Codex rollout line
    other than bookkeeping (token counts)."""
    t = e.get("type")
    if t in ("user", "assistant"):
        return True
    if "payload" in e and e.get("timestamp"):
        p = e.get("payload")
        return not (t == "event_msg" and isinstance(p, dict) and p.get("type") == "token_count") \
            and t not in ("token_usage_record",)
    return False


def last_entry(path: str) -> dict | None:
    """The last conversation entry of a JSONL transcript, reading only its tail."""
    try:
        with open(path, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            f.seek(max(0, size - TAIL_BYTES))
            data = f.read()
    except OSError:
        return None
    for line in reversed(data.splitlines()):
        try:
            e = json.loads(line)
        except ValueError:
            continue
        if isinstance(e, dict) and _is_entry(e):
            return e
    return None


def transcript_signal(path: str, since: float) -> str:
    """'interrupt', 'moved' (some entry newer than ``since``) or ''."""
    if not path:
        return ""
    e = last_entry(path)
    if not e:
        return ""
    if _entry_time(e) <= since:
        return ""
    if e.get("type") == "user" and any(s.startswith(INTERRUPT_PREFIX) for s in _texts(e)):
        return "interrupt"
    p = e.get("payload")
    if e.get("type") == "event_msg" and isinstance(p, dict) and p.get("type") in CODEX_INTERRUPT:
        return "interrupt"
    return "moved"


def children(pid: int) -> dict:
    """{child pid: command} of a process, without AgentHub's own hook processes."""
    try:
        out = subprocess.run(["ps", "-A", "-o", "pid=,ppid=,command="], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=2).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return {}
    kids = {}
    for line in out.splitlines():
        parts = line.split(None, 2)
        if len(parts) >= 2 and parts[1] == str(pid) and parts[0].isdigit():
            cmd = parts[2] if len(parts) > 2 else ""
            if " hook " in cmd and "agenthub" in cmd:
                continue
            kids[int(parts[0])] = cmd
    return kids


# ---------------------------------------------------------------- one step

def _stuck_path(host: str, sid: str) -> str:
    return sessions.beat_path(host, sid)[: -len(".beat")] + ".stuck"


def stuck_issue(host: str, sid: str) -> int:
    try:
        with open(_stuck_path(host, sid)) as f:
            return int(f.read().strip())
    except (OSError, ValueError):
        return 0


def _stuck(cfg: dict, host: str, sid: str, rec: dict) -> str:
    """Open the stuck issue after 30 minutes of waiting at a prompt; close it once the agent moves on."""
    from . import issues  # network code: only loaded when needed
    num = stuck_issue(host, sid)
    state = rec.get("state") if rec and not rec.get("ended") else "stopped"
    if num and state != "waiting":
        try:
            issues.close_stuck(cfg, host, rec["agent"], num, state)
        except Exception as e:
            publish.log(host, "watcher %s: could not close stuck #%d: %s" % (sid[:8], num, e))
            return "retry"
        os.unlink(_stuck_path(host, sid))
        publish.log(host, "watcher %s: closed stuck issue #%d" % (sid[:8], num))
        return "closed"
    if (not num and state == "waiting" and rec.get("waiting_for") != "ask"
            and time.time() - rec.get("since", time.time()) >= STUCK_AFTER):
        try:
            num = issues.open_stuck(cfg, host, rec["agent"], int(STUCK_AFTER // 60))
        except Exception as e:
            publish.log(host, "watcher %s: could not open stuck issue: %s" % (sid[:8], e))
            return "retry"
        util.atomic_write(_stuck_path(host, sid), str(num))
        publish.log(host, "watcher %s: opened stuck issue #%d" % (sid[:8], num))
        return "opened"
    return ""


def step(cfg: dict, host: str, sid: str) -> str:
    """Look once. Returns what was done: 'exit', 'idle', 'active', 'stopped', 'stuck' or ''."""
    rec = sessions.load_record(host, sid)
    if rec:
        st = _stuck(cfg, host, sid, rec)
        if st == "retry" and stuck_issue(host, sid):
            return ""  # keep running until the stuck issue is closed
        if st == "opened":
            return "stuck"
    if not rec or rec.get("ended"):
        return "exit"
    state = rec.get("state")
    pid = rec.get("pid", -1)
    server_mode = rec.get("harness") in SERVER_HARNESSES
    if server_mode and not (isinstance(pid, int) and pid > 0) and rec.get("node") == util.node():
        # Behind the harness's shared server: keep looking for the terminal process.
        from . import hooks
        found = hooks.terminal_pid(rec["harness"], rec.get("cwd", ""), host, sid)
        if found:
            rec["pid"] = pid = found
            sessions.save_record(host, rec)
            publish.log(host, "watcher %s: %s terminal process is %d" % (sid[:8], rec["harness"], found))
    gone = rec.get("node") == util.node() and isinstance(pid, int) and pid > 0 and not util.pid_alive(pid)
    if state not in ("active", "waiting"):
        # Codex does not always send SessionEnd (seen: /exit after an interrupted command) and OpenCode
        # sends none when its window closes, so their sessions are watched until the process exits.
        # Claude Code's SessionEnd is reliable.
        if not server_mode:
            return "exit"
        if gone:
            core.sweep_dead(cfg, host)
            return "stopped"
        return ""
    if gone:
        core.sweep_dead(cfg, host)
        return "stopped"
    since = rec.get("since", 0)
    sig = transcript_signal(rec.get("transcript", ""), since)
    if sig == "interrupt":
        core.set_state(cfg, sid, "idle", keep_done=True)
        publish.log(host, "watcher %s: interrupt in transcript -> idle" % sid[:8])
        return "idle"
    if state == "waiting":
        if sig == "moved":
            core.set_state(cfg, sid, "active", only_from=("waiting",))
            publish.log(host, "watcher %s: transcript moved on -> active" % sid[:8])
            return "active"
        before = set(rec.get("children_at_wait") or [])
        new = [p for p in children(pid) if p not in before] if isinstance(pid, int) and pid > 0 else []
        if new:
            core.set_state(cfg, sid, "active", only_from=("waiting",))
            publish.log(host, "watcher %s: new child process %s -> active" % (sid[:8], new[0]))
            return "active"
    return ""


# ---------------------------------------------------------------- process

def _pidfile(host: str, sid: str) -> str:
    return os.path.join(config.state_dir(host), "watchers", sid + ".pid")


def running(host: str, sid: str) -> bool:
    try:
        with open(_pidfile(host, sid)) as f:
            pid = int(f.read().strip())
    except (OSError, ValueError):
        return False
    return util.pid_alive(pid)


def ensure(host: str, sid: str) -> None:
    """Start the watcher for this session unless one runs. Called from hooks: must be fast."""
    if os.environ.get("AGENTHUB_NO_SPAWN") or running(host, sid):
        return
    util.ensure_dir(os.path.join(config.state_dir(host), "watchers"))
    env = dict(os.environ, AGENTHUB_HOST=host)
    try:
        logf = publish.open_log(host)
        p = subprocess.Popen([sys.executable, "-I", publish.ENTRY, "watch", sid], stdin=subprocess.DEVNULL,
                             stdout=logf, stderr=logf, env=env, start_new_session=True, close_fds=True, cwd="/")
        logf.close()
        util.atomic_write(_pidfile(host, sid), str(p.pid))
    except OSError as e:
        publish.log(host, "could not start watcher: %s" % e)


def run(sid: str) -> int:
    cfg = config.load()
    host = config.host_name(cfg)
    pf = _pidfile(host, sid)
    util.atomic_write(pf, str(os.getpid()))
    start = time.time()
    try:
        while time.time() - start < MAX_LIFETIME:
            try:
                r = step(cfg, host, sid)
            except Exception as e:  # never die noisily; try again next round
                publish.log(host, "watcher %s error: %s" % (sid[:8], e))
                r = ""
            if r == "exit":
                break
            time.sleep(INTERVAL)
    finally:
        try:
            with open(pf) as f:
                if f.read().strip() == str(os.getpid()):
                    os.unlink(pf)
        except OSError:
            pass
    return 0
