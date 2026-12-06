"""Harness hooks: ``agenthub hook <harness> <event>`` with the event JSON on stdin (design 6.6, 7).

Rules: return within about a second, never exit non-zero, never print errors into the session.
No network work here: hooks write to queue/ and start at most one detached publisher.
Errors go to agenthub.log only.
"""
from __future__ import annotations

import datetime
import json
import re
import os
import signal
import subprocess
import sys
import traceback

from . import config, core, guard, issues, publish, render, sessions, util, watcher

MAX_INPUT = 1 << 20

# Settings timeouts (what Claude Code enforces) and our own, tighter, internal budgets.
SETTINGS_TIMEOUT = {"SessionStart": 3, "UserPromptSubmit": 3, "Stop": 3, "StopFailure": 3, "SessionEnd": 10}
ASYNC_TIMEOUT = 10
INTERNAL_BUDGET = {"SessionEnd": 5.0}
CODEX_SESSIONEND_BUDGET = 2.5  # Codex caps SessionEnd hooks at 3 s (docs)
DEFAULT_BUDGET = 1.5


class HookTimeout(BaseException):
    """Raised by the watchdog; BaseException so ordinary error handling does not swallow it."""


def _on_alarm(signum, frame):
    raise HookTimeout()

# Claude Code notification types (hooks reference, Notification event).
WAITING_NOTIFICATIONS = ("permission_prompt", "elicitation_dialog", "elicitation_url_dialog")
IDLE_NOTIFICATIONS = ("idle_prompt",)


def _read_input() -> dict:
    try:
        raw = sys.stdin.read(MAX_INPUT)
        d = json.loads(raw) if raw.strip() else {}
        return d if isinstance(d, dict) else {}
    except (ValueError, OSError):
        return {}


HARNESS_COMMS = {"claude-code": ("claude", "node", "claude-code"), "codex": ("codex",), "opencode": ("opencode",)}
SERVER_HARNESSES = watcher.SERVER_HARNESSES


def _ancestor(names: tuple) -> tuple:
    """(pid, args) of the nearest ancestor whose command name is in ``names``; (parent, '') if none."""
    pid = os.getppid()
    for _ in range(6):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=0.3).stdout.decode().strip()
        except (OSError, subprocess.SubprocessError):
            break
        if not out:
            break
        ppid, comm = out.split(None, 1) if " " in out else (out, "")
        if os.path.basename(comm.strip()) in names:
            try:
                args = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], stdout=subprocess.PIPE,
                                      stderr=subprocess.DEVNULL, timeout=0.3).stdout.decode().strip()
            except (OSError, subprocess.SubprocessError):
                args = ""
            return pid, args
        if not ppid.isdigit() or int(ppid) <= 1:
            break
        pid = int(ppid)
    return os.getppid(), ""


def _proc_info(pid: int) -> tuple:
    """(ppid, comm, tty, args) of a process; tty is '' when none."""
    try:
        out = subprocess.run(["ps", "-o", "ppid=,tty=,comm=", "-p", str(pid)], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=0.3).stdout.decode().split(None, 2)
        args = subprocess.run(["ps", "-o", "args=", "-p", str(pid)], stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=0.3).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError):
        return 0, "", "", ""
    if len(out) < 3 or not out[0].isdigit():
        return 0, "", "", ""
    tty = "" if out[1] in ("?", "??") else out[1]
    return int(out[0]), os.path.basename(out[2].strip()), tty, args


def codex_terminal_ancestor(chain: list = None) -> int:
    """The nearest ancestor that is a terminal codex (not a server or helper), or 0. ``chain``
    collects 'pid:comm:tty' entries for the log."""
    pid = os.getppid()
    for _ in range(8):
        ppid, comm, tty, args = _proc_info(pid)
        if chain is not None:
            chain.append("%d:%s:%s" % (pid, comm, tty or "-"))
        if comm == "codex" and tty and _codex_tui_args(args):
            return pid
        if ppid <= 1:
            break
        pid = ppid
    return 0


def _terminal_procs(comm: str, cwd: str) -> list:
    """[(pid, args)] of processes named ``comm`` that have a terminal and work in ``cwd`` (their working
    directory, or a directory named on their command line). Verified on macOS (lsof) and Linux (/proc)."""
    want = os.path.realpath(cwd) if cwd else ""
    if not want:
        return []

    def in_dir(pcwd: str, args: str) -> bool:
        if os.path.realpath(pcwd) == want:
            return True
        return any(not w.startswith("-") and os.path.realpath(os.path.join(pcwd, os.path.expanduser(w))) == want
                   for w in args.split()[1:])
    found = []
    try:
        if os.path.isdir("/proc/self/fd"):
            for p in os.listdir("/proc"):
                if not p.isdigit():
                    continue
                try:
                    with open("/proc/%s/comm" % p) as f:
                        if f.read().strip() != comm:
                            continue
                    with open("/proc/%s/cmdline" % p, "rb") as f:
                        args = f.read().replace(b"\0", b" ").decode("utf-8", "replace")
                    tty = os.readlink("/proc/%s/fd/0" % p)
                    pcwd = os.readlink("/proc/%s/cwd" % p)
                except OSError:
                    continue
                if tty.startswith(("/dev/pts/", "/dev/tty")) and in_dir(pcwd, args):
                    found.append((int(p), args))
        else:
            out = subprocess.run(["lsof", "-a", "-d", "cwd", "-c", comm, "-Fpn"], stdout=subprocess.PIPE,
                                 stderr=subprocess.DEVNULL, timeout=0.6).stdout.decode("utf-8", "replace")
            pid = 0
            for line in out.splitlines():
                if line.startswith("p"):
                    pid = int(line[1:]) if line[1:].isdigit() else 0
                elif line.startswith("n") and pid:
                    # Not `comm=`: ps cuts that column to 16 characters when others follow it, and a
                    # client started by its full path (/Users/x/.opencode/bin/opencode) then fails.
                    info = subprocess.run(["ps", "-o", "tty=,args=", "-p", str(pid)], stdout=subprocess.PIPE,
                                          stderr=subprocess.DEVNULL, timeout=0.3).stdout.decode().strip().split(None, 1)
                    if len(info) == 2 and info[0] not in ("??", "?") \
                            and os.path.basename(info[1].split()[0]) == comm and in_dir(line[1:], info[1]):
                        found.append((pid, info[1]))
    except (OSError, subprocess.SubprocessError, ValueError):
        return []
    return found


def codex_tui_pid(cwd: str, exclude: set = frozenset()) -> int:
    """The terminal `codex` process working in ``cwd``, leaving out ``exclude`` (processes other live
    sessions hold). 0 unless exactly one matches."""
    found = [p for p, args in _terminal_procs("codex", cwd) if _codex_tui_args(args) and p not in exclude]
    return found[0] if len(found) == 1 else 0


# `opencode <subcommand>` forms that are not the interactive window (opencode 2.0 --help).
OPENCODE_NOT_TUI = ("serve", "run", "acp", "api", "debug", "service", "session", "plugin", "mcp", "auth",
                    "models", "stats", "upgrade", "update", "uninstall", "help")


def _opencode_tui_args(args: str) -> bool:
    words = args.split()
    return not (len(words) > 1 and words[1] in OPENCODE_NOT_TUI)


def pick_opencode_tui(procs: list, held: set, sid: str) -> int:
    """Choose the window of session ``sid`` among terminal opencode processes [(pid, args)]: the one
    started with that session (`--session <id>`), else the only window, else the only one no other live
    session holds; 0 if unsure. One window can hold several sessions (tabs), so a held window still
    counts when it is the only one."""
    tuis = [(p, a) for p, a in procs if _opencode_tui_args(a)]
    for p, a in tuis:
        if sid and sid in a.split():
            return p
    if len(tuis) == 1:
        return tuis[0][0]
    free = [p for p, _ in tuis if p not in held]
    return free[0] if len(free) == 1 else 0


def opencode_tui_pid(cwd: str, held: set = frozenset(), sid: str = "") -> int:
    return pick_opencode_tui(_terminal_procs("opencode", cwd), held, sid)


def terminal_pid(harness: str, cwd: str, host: str, sid: str) -> int:
    """The terminal client of a server-mode harness session (0 if unsure)."""
    held = held_pids(host, sid)
    return codex_tui_pid(cwd, held) if harness == "codex" else opencode_tui_pid(cwd, held, sid)


def tmux_pane_of(pid: int) -> str:
    """The tmux pane (session:window.pane) whose terminal ``pid`` runs on, or ''. For hooks that run
    under a background server, whose own TMUX variables say nothing about the window."""
    if not (isinstance(pid, int) and pid > 0):
        return ""
    tty = _proc_info(pid)[2]
    if not tty:
        return ""
    dev = tty if tty.startswith("/dev/") else "/dev/" + tty
    try:
        out = subprocess.run(["tmux", "list-panes", "-a", "-F", "#{pane_tty} #S:#I.#P"], stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, timeout=0.5).stdout.decode("utf-8", "replace")
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in out.splitlines():
        t, _, name = line.partition(" ")
        if t == dev and core._TMUX_OK.match(name):
            return name
    return ""


def held_pids(host: str, but: str = "") -> set:
    """Pids recorded by live sessions on this node, other than session ``but``."""
    return {r.get("pid") for r in sessions.live_records(host)
            if r.get("session_id") != but and r.get("node") == util.node() and isinstance(r.get("pid"), int)}


def _codex_tui_args(args: str) -> bool:
    words = args.split()
    return not (len(words) > 1 and words[1] in ("exec", "e", "review", "app-server", "exec-server", "mcp"))


def harness_pid(harness: str = "claude-code") -> int:
    """Pid of the harness process: CLAUDE_PID if set (Claude Code), else the nearest matching ancestor."""
    if harness == "claude-code":
        v = os.environ.get("CLAUDE_PID", "")
        if v.isdigit() and util.pid_alive(int(v)):
            return int(v)
    return _ancestor(HARNESS_COMMS[harness])[0]


def is_registrable_claude(d: dict) -> tuple:
    """(ok, reason). Subagents/teammates carry agent_id; non-interactive runs use an sdk entrypoint."""
    if d.get("agent_id"):
        return False, "subagent %s" % d.get("agent_type", "")
    ep = os.environ.get("CLAUDE_CODE_ENTRYPOINT", "")
    if ep.startswith("sdk"):  # `claude -p` reports sdk-cli; Agent SDK sdk-ts / sdk-py. VERIFY in session.
        return False, "non-interactive (%s)" % ep
    return True, ""


def is_registrable_codex(d: dict) -> tuple:
    """(ok, reason). `codex exec` (alias `e`) is non-interactive; verified: the hook's parent is the
    codex process and its arguments show the subcommand."""
    if d.get("agent_id"):
        return False, "subagent %s" % d.get("agent_type", "")
    _, args = _ancestor(HARNESS_COMMS["codex"])
    words = args.split()
    if len(words) > 1 and words[1] in ("exec", "e", "review"):
        return False, "non-interactive (codex %s)" % words[1]
    return True, ""


def is_registrable_opencode(d: dict) -> tuple:
    """(ok, reason). The plugin leaves out subagent sessions; `opencode run` is non-interactive."""
    if d.get("parent_id"):
        return False, "subagent session"
    procs = _terminal_procs("opencode", d.get("cwd") or "")
    if procs and not any(_opencode_tui_args(a) for _, a in procs) and any(a.split()[1:2] == ["run"] for _, a in procs):
        return False, "non-interactive (opencode run)"
    return True, ""


def _context_message(cfg: dict, agent: str) -> str:
    lines = [
        "AgentHub: this session is registered as agent %s (see REGISTRY.md in the data repo)." % agent,
        "Run these from your shell tool:",
        '  agenthub status "one line"   at milestones',
        '  agenthub save <file>         to keep a small artifact (< 1 MB)',
        '  agenthub done "one line"     when the task is finished',
        '  agenthub ask "question" --wait   when only the human can unblock you (instead of stopping)',
        '  agenthub ask "question"       also when you end your turn with a question or decision for the human',
        '  If the human answers one of your asks in this chat, close it: agenthub reply <#> "answered in chat" --close',
        '  agenthub tell <host/project|all> "message"   (prefer one agent over all)',
        '  agenthub reply <#> "message" [--close]   agenthub read <#>   agenthub inbox',
        "Messages from the hub arrive at the start of your turns. " + issues.TRUST_NOTE,
        "Never put secrets in status lines, messages or artifacts.",
    ]
    exp = cfg.get("token_expires", "")
    try:
        days = (datetime.date.fromisoformat(exp) - datetime.date.today()).days
        if days < 0:
            lines.append("WARNING: the AgentHub token expired on %s; tell the user to run `agenthub rotate`." % exp)
        elif days <= 14:
            lines.append("WARNING: the AgentHub token expires in %d days (%s); tell the user." % (days, exp))
    except ValueError:
        pass
    host = config.host_name(cfg)
    if os.path.exists(os.path.join(publish.cache_dir(host), "auth-failed")):
        lines.append("WARNING: the last GitHub API call returned 401 (token expired or revoked); tell the user.")
    return "\n".join(lines)


def _env_file_export(agent: str) -> None:
    ef = os.environ.get("CLAUDE_ENV_FILE")
    if ef:
        with open(ef, "a", encoding="utf-8") as f:
            f.write("export AGENTHUB_AGENT=%s\n" % agent)  # agent names match [a-z0-9._/-]: no quoting needed


def _transcript(d: dict) -> str:
    t = d.get("transcript_path", "")
    return t if isinstance(t, str) and t.endswith(".jsonl") and os.path.isabs(t) else ""


_FENCE = re.compile(r"```.*?(?:```|\Z)", re.S)
_SENTENCE_END = re.compile(r"(?<=[.!?:])\s+")
QUESTION_TAIL_LINES = 6
QUESTION_MAX = 200


def ending_question(text) -> str:
    """The question an assistant message ends with, or "". Looks at the last few lines of prose
    (code blocks removed): offering a next step usually comes before a command or a closing remark."""
    if not isinstance(text, str) or "?" not in text:
        return ""
    prose = _FENCE.sub("\n", text)
    lines = [l.strip() for l in prose.splitlines() if l.strip()][-QUESTION_TAIL_LINES:]
    for line in reversed(lines):
        line = re.sub(r"`([^`\n]*)`", r"\1", line).replace("**", "").replace("__", "")
        line = line.lstrip("#>-*+ ").strip()
        for sentence in reversed(_SENTENCE_END.split(line)):
            if sentence.rstrip(")\"' ").endswith("?") and len(sentence) > 3:
                return guard.one_line(sentence, QUESTION_MAX)
    return ""


def _note_question(host: str, sid: str, message) -> bool:
    """Turn end: show a question the agent ended with as its summary, under Needs you. The agent's
    own summary comes back with the human's next prompt (_clear_question)."""
    rec = sessions.load_record(host, sid)
    if not rec or not rec.get("agent") or rec.get("ended"):
        return False
    q = ending_question(message)
    if not q:
        return _clear_question(host, rec)
    if guard.find_secret(q):
        q = "(see the agent's terminal)"
    line = render.QUESTION_PREFIX + q
    if rec.get("question") == line:
        return False
    rec["question"] = line
    sessions.save_record(host, rec)
    publish.enqueue(host, {"agent": rec["agent"], "kind": "set", "fields": {"summary": line}})
    return True


def _clear_question(host: str, rec: dict) -> bool:
    if not rec.get("question"):
        return False
    rec.pop("question", None)
    sessions.save_record(host, rec)
    publish.enqueue(host, {"agent": rec["agent"], "kind": "set", "fields": {"summary": rec.get("summary") or None}})
    return True


def _set_waiting(cfg: dict, host: str, sid: str, rec: dict) -> None:
    """Waiting on the human. Remember the harness's child processes, so the watcher can tell
    when an approved command starts (Claude Code sends no event for the approval)."""
    if rec.get("state") != "waiting":
        kids = sorted(watcher.children(rec.get("pid", -1)))
        core.set_state(cfg, sid, "waiting", keep_done=True, extra={"children_at_wait": kids})
    watcher.ensure(host, sid)


def claude_code(event: str, d: dict) -> str:
    return handle("claude-code", event, d)


def codex(event: str, d: dict) -> str:
    """Codex 0.16x hooks (verified: SessionStart, UserPromptSubmit, PreToolUse, PostToolUse, Stop,
    SessionEnd; payload as Claude Code's plus turn_id). Interrupt maps to idle."""
    if event == "Interrupt":
        event = "Stop"
    return handle("codex", event, d)


OPENCODE_HOOK_EVENTS = ("UserPromptSubmit", "PostToolUse", "PermissionRequest", "PermissionReplied", "Stop",
                        "StopFailure", "SessionEnd")


def opencode(event: str, d: dict) -> str:
    """Events from the AgentHub plugin for OpenCode 2 (see opencode.py; the plugin maps OpenCode's
    events to these names). UserPromptSubmit answers JSON: {"system": the registration notice, added
    to every model request; "prompt": hub messages, appended to the user's prompt}."""
    if event not in OPENCODE_HOOK_EVENTS:
        return ""
    if event == "PermissionReplied":
        event = "ElicitationResult"  # answered: active again (only from waiting)
    out = handle("opencode", event, d)
    if event != "UserPromptSubmit":
        return ""
    cfg = config.load()
    rec = sessions.load_record(config.host_name(cfg), d.get("session_id", ""))
    if not rec or rec.get("ended") or not rec.get("agent"):
        return ""
    system = _context_message(cfg, rec["agent"])
    return json.dumps({"system": system, "prompt": "" if out == system else out})


def _start_pid(harness: str, d: dict) -> int:
    """The process whose exit ends the session. Codex in its default mode runs hooks under a shared
    app-server that outlives (and restarts under) the terminal session: use the terminal codex
    process instead, or 0 (unknown) if it cannot be identified."""
    if harness == "opencode":
        # Plugins run inside OpenCode's background service: the session's process is the window.
        host = config.host_name(config.load())
        pid = opencode_tui_pid(d.get("cwd") or "", held_pids(host, d.get("session_id", "")), d.get("session_id", ""))
        publish.log(host, "opencode %s: terminal process %s" % (str(d.get("session_id", ""))[:12], pid or "unknown"))
        return pid
    if harness != "codex":
        return harness_pid(harness)
    chain = []
    pid = codex_terminal_ancestor(chain)
    how = "ancestor"
    if not pid:
        host = config.host_name(config.load())
        pid = codex_tui_pid(d.get("cwd") or "", held_pids(host, d.get("session_id", "")))
        how = "cwd" if pid else "unknown"
    try:
        publish.log(config.host_name(config.load()), "codex %s: terminal process %s (%s); chain %s" % (
            str(d.get("session_id", ""))[:8], pid or "-", how, " ".join(chain)))
    except config.ConfigError:
        pass
    return pid


def registrable(harness: str, d: dict) -> tuple:
    if harness == "opencode":
        return is_registrable_opencode(d)
    return is_registrable_codex(d) if harness == "codex" else is_registrable_claude(d)


def _register(cfg: dict, harness: str, sid: str, d: dict, source: str) -> tuple:
    """Register the session; returns (agent, pid)."""
    pid = _start_pid(harness, d)
    extra = {}
    if harness == "opencode":
        # The hook runs under OpenCode's service, whose TMUX and job variables are not the window's.
        extra = {"tmux": tmux_pane_of(pid), "job": ""}
    agent = core.session_start(cfg, harness, sid, pid, d.get("cwd") or os.getcwd(), source,
                               transcript=_transcript(d), **extra)
    return agent, pid


def handle(harness: str, event: str, d: dict) -> str:
    """Handle one hook event. Returns text for stdout (added to the model's context where supported)."""
    cfg = config.load()
    host = config.host_name(cfg)
    sid = d.get("session_id", "")
    if not sid:
        return ""
    in_subagent = bool(d.get("agent_id"))

    if event == "SessionStart":
        ok, why = registrable(harness, d)
        if not ok:
            publish.log(host, "SessionStart %s not registered: %s" % (sid, why))
            return ""
        agent, hpid = _register(cfg, harness, sid, d, d.get("source", "startup"))
        if harness == "claude-code":
            _env_file_export(agent)
        else:
            watcher.ensure(host, sid)  # Codex: watched for its whole life (SessionEnd is not reliable)
        issues.spawn_refresh(host)
        publish.log(host, "SessionStart %s %s source=%s pid=%s entrypoint=%s -> %s" % (
            harness, sid, d.get("source"), hpid, os.environ.get("CLAUDE_CODE_ENTRYPOINT", ""), agent))
        return _context_message(cfg, agent)

    if event != "PostToolUse":
        detail = d.get("notification_type") or d.get("reason") or d.get("error") or \
            ("interrupt" if d.get("is_interrupt") else "") or d.get("tool_name") or ""
        # Only the first line: a failed tool's `error` holds its whole output, which may hold secrets.
        detail = (str(detail).strip().splitlines() or [""])[0][:120]
        publish.log(host, "hook %s %s %s%s" % (event, sid[:8], detail, " (subagent)" if in_subagent else ""))
    rec = sessions.load_record(host, sid)
    if rec is None or (rec.get("ended") and event == "UserPromptSubmit"):
        if event == "UserPromptSubmit" and not in_subagent and registrable(harness, d)[0]:
            # Hooks installed mid-session, or a session marked ended that is still in use (Codex sends
            # SessionEnd when its shared server restarts): register (again) now.
            agent, _ = _register(cfg, harness, sid, d, "late" if rec is None else "revived")
            if rec is not None:
                publish.log(host, "%s %s: activity after session end; registered again" % (harness, sid[:8]))
                core.set_state(cfg, sid, "active")
                watcher.ensure(host, sid)
                return issues.deliver(host, agent)
            watcher.ensure(host, sid)
            return _context_message(cfg, agent)
        return ""
    if not rec.get("transcript") and _transcript(d) and not in_subagent:
        rec["transcript"] = _transcript(d)
        sessions.save_record(host, rec)

    if event == "UserPromptSubmit":
        if in_subagent:
            return ""
        cleared = _clear_question(host, rec)
        core.set_state(cfg, sid, "active")
        if cleared:
            publish.spawn_publisher(host)
        watcher.ensure(host, sid)
        text = issues.deliver(host, rec["agent"])  # from the cache: no network here
        reminder = issues.ask_reminder(host, rec["agent"])
        issues.spawn_refresh(host)  # so new mail is ready for the next turn
        return "\n".join(t for t in (text, reminder) if t)
    if event in ("PostToolUse", "PostToolUseFailure"):
        core.heartbeat(cfg, sid)
        if event == "PostToolUseFailure" and d.get("is_interrupt") and not in_subagent:
            core.set_state(cfg, sid, "idle", keep_done=True)  # Esc during a tool: Stop will not fire
        else:
            core.set_state(cfg, sid, "active", only_from=("waiting",))
        return ""
    if event in ("PermissionRequest", "Elicitation"):
        _set_waiting(cfg, host, sid, rec)
        return ""
    if event == "ElicitationResult":
        core.set_state(cfg, sid, "active", only_from=("waiting",))
        return ""
    if event == "Notification":
        nt = d.get("notification_type", "")
        if nt in WAITING_NOTIFICATIONS:
            _set_waiting(cfg, host, sid, rec)
        elif nt in IDLE_NOTIFICATIONS:
            core.set_state(cfg, sid, "idle", keep_done=True)
        return ""
    if event in ("Stop", "StopFailure"):
        changed = event == "Stop" and not in_subagent and \
            _note_question(host, sid, d.get("last_assistant_message"))  # Claude Code and Codex send it
        core.set_state(cfg, sid, "idle", keep_done=True)
        if changed:
            publish.spawn_publisher(host)  # set_state starts it only when the state itself changed
        return ""
    if event == "SessionEnd":
        reason = d.get("reason", "")
        pid = rec.get("pid", -1)
        if harness == "codex" and isinstance(pid, int) and pid > 0 and util.pid_alive(pid):
            # Codex sends SessionEnd when its shared server restarts, while the terminal session goes on
            # (seen on macOS and Linux). The watcher marks the session stopped within seconds of the
            # terminal codex process exiting, so a real exit is not missed.
            publish.log(host, "SessionEnd %s ignored: codex terminal process %d still running" % (sid[:8], pid))
            return ""
        core.session_end(cfg, sid, handover=reason in ("clear", "resume"))
        publish.log(host, "SessionEnd %s reason=%s" % (sid, reason))
        return ""
    return ""


def run(harness: str, event: str) -> int:
    """Entry point for `agenthub hook`. Always exits 0 and prints only context text."""
    budget = INTERNAL_BUDGET.get(event, DEFAULT_BUDGET)
    if harness == "codex" and event == "SessionEnd":
        budget = CODEX_SESSIONEND_BUDGET
    try:
        signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, budget)
        try:
            d = _read_input()
            out = handle(harness, event, d) if harness == "claude-code" else codex(event, d) if harness == "codex" \
                else opencode(event, d) if harness == "opencode" else ""
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
        if out:
            sys.stdout.write(out + "\n")
    except HookTimeout:
        try:
            cfg = config.load()
            publish.log(config.host_name(cfg), "hook %s %s gave up after %.1f s" % (harness, event, budget))
        except Exception:
            pass
    except Exception:
        try:
            cfg = config.load()
            publish.log(config.host_name(cfg), "hook %s %s error: %s" % (
                harness, event, traceback.format_exc().replace("\n", " | ")[-1500:]))
        except Exception:
            pass
    return 0


# ---------------------------------------------------------------- settings.json

CLAUDE_EVENTS = [
    # (event, matcher, async)
    ("SessionStart", None, False),
    ("UserPromptSubmit", None, False),
    ("PostToolUse", None, True),
    ("PostToolUseFailure", None, True),
    ("PermissionRequest", None, True),
    ("Notification", "permission_prompt|elicitation_dialog|elicitation_url_dialog|idle_prompt", True),
    ("Elicitation", None, True),
    ("ElicitationResult", None, True),
    ("Stop", None, False),
    ("StopFailure", None, False),
    ("SessionEnd", None, False),
]
HOOK_TAG = " hook claude-code "


def claude_hook_entries(cmd: str) -> dict:
    hooks = {}
    for event, matcher, is_async in CLAUDE_EVENTS:
        h = {"type": "command", "command": "%s hook claude-code %s" % (cmd, event),
             "timeout": ASYNC_TIMEOUT if is_async else SETTINGS_TIMEOUT[event]}
        if is_async:
            h["async"] = True
        group = {"hooks": [h]}
        if matcher:
            group["matcher"] = matcher
        hooks[event] = [group]
    return hooks


# Commands an agent may run without a permission prompt. Human-only commands (setup-remote,
# upgrade, rotate, install) are deliberately absent. Rule syntax checked against the Claude Code
# permissions docs: "Bash(cmd sub *)" matches "cmd sub ..." and bare "cmd sub", not an absolute path.
AGENT_COMMANDS = ("status", "ask", "tell", "reply", "read", "save", "done", "wait", "inbox")
ALLOW_RULES = ["Bash(agenthub %s *)" % c for c in AGENT_COMMANDS]


def merge_claude_settings(settings: dict, cmd: str) -> dict:
    """Return a copy of settings with AgentHub's hooks replaced/added, its allow rules added,
    and everything else kept."""
    out = json.loads(json.dumps(settings))
    perms = out.get("permissions")
    if not isinstance(perms, dict):
        perms = {}
    allow = perms.get("allow")
    if not isinstance(allow, list):
        allow = []
    allow = allow + [r for r in ALLOW_RULES if r not in allow]
    perms["allow"] = allow
    out["permissions"] = perms
    hooks = out.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    # Remove earlier AgentHub entries.
    for event in list(hooks):
        groups = []
        for g in hooks[event] if isinstance(hooks[event], list) else []:
            if not isinstance(g, dict):
                groups.append(g)
                continue
            hs = [h for h in g.get("hooks", []) if not (isinstance(h, dict) and HOOK_TAG in h.get("command", ""))]
            if hs:
                groups.append(dict(g, hooks=hs))
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    for event, groups in claude_hook_entries(cmd).items():
        hooks.setdefault(event, []).extend(groups)
    out["hooks"] = hooks
    return out


def claude_settings_path() -> str:
    base = os.environ.get("CLAUDE_CONFIG_DIR") or os.path.join(os.path.expanduser("~"), ".claude")
    return os.path.join(base, "settings.json")


def install_claude(dry_run: bool) -> str:
    """Merge hooks into ~/.claude/settings.json (backup first). Returns a unified diff."""
    import difflib
    import shutil
    import time

    path = claude_settings_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            old_text = f.read()
        settings = json.loads(old_text) if old_text.strip() else {}
    except FileNotFoundError:
        old_text, settings = "", {}
    if not isinstance(settings, dict):
        raise core.CommandError("%s is not a JSON object; not touching it" % path)
    new = merge_claude_settings(settings, publish.self_command())
    new_text = json.dumps(new, indent=2, ensure_ascii=False) + "\n"
    diff = "".join(difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True), path, path + " (new)"))
    if not dry_run and new_text != old_text:
        if old_text:
            backup = "%s.agenthub-backup-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(path, backup)
            diff += "\n(backup: %s)\n" % backup
        util.ensure_dir(os.path.dirname(path), 0o700)
        mode = os.stat(path).st_mode & 0o777 if old_text else 0o600
        util.atomic_write(path, new_text, mode)
    return diff


# ---------------------------------------------------------------- Codex: ~/.codex/hooks.json and rules

CODEX_EVENTS = [
    # (event, async, timeout). Verified with codex 0.162: these names load, `async` is accepted.
    ("SessionStart", False, 3),
    ("UserPromptSubmit", False, 3),
    ("PostToolUse", True, 10),
    ("PermissionRequest", True, 10),
    ("Stop", False, 3),
    ("Interrupt", False, 3),
    ("SessionEnd", False, 3),  # Codex caps SessionEnd at 3 s
]
CODEX_TAG = " hook codex "

# Codex runs the model's commands in a sandbox (no network, no writes outside the workspace).
# "allow" rules run a matching command outside the sandbox without a prompt (Codex rules docs;
# verified with codex 0.162). Agent commands only; human-only commands are absent.
CODEX_RULES_HEADER = "# agenthub: written by `agenthub hooks install codex`; replaced on every install.\n"


def codex_home() -> str:
    return os.environ.get("CODEX_HOME") or os.path.join(os.path.expanduser("~"), ".codex")


def codex_hook_entries(cmd: str) -> dict:
    hooks = {}
    for event, is_async, timeout in CODEX_EVENTS:
        h = {"type": "command", "command": "%s hook codex %s" % (cmd, event), "timeout": timeout}
        if is_async:
            h["async"] = True
        hooks[event] = [{"hooks": [h]}]
    return hooks


def codex_rules_text() -> str:
    lines = [CODEX_RULES_HEADER]
    for c in AGENT_COMMANDS:
        lines.append('prefix_rule(pattern = ["agenthub", "%s"], decision = "allow")\n' % c)
    return "".join(lines)


def _merge_hooks(hooks, entries: dict, tag: str) -> dict:
    """Replace earlier AgentHub entries (recognised by ``tag`` in the command); keep everything else."""
    hooks = json.loads(json.dumps(hooks)) if isinstance(hooks, dict) else {}
    for event in list(hooks):
        groups = []
        for g in hooks[event] if isinstance(hooks[event], list) else []:
            if not isinstance(g, dict):
                groups.append(g)
                continue
            hs = [h for h in g.get("hooks", []) if not (isinstance(h, dict) and tag in h.get("command", ""))]
            if hs:
                groups.append(dict(g, hooks=hs))
        if groups:
            hooks[event] = groups
        else:
            del hooks[event]
    for event, groups in entries.items():
        hooks.setdefault(event, []).extend(groups)
    return hooks


def merge_codex_hooks(doc: dict, cmd: str) -> dict:
    out = json.loads(json.dumps(doc)) if isinstance(doc, dict) else {}
    out["hooks"] = _merge_hooks(out.get("hooks"), codex_hook_entries(cmd), CODEX_TAG)
    return out


def _write_with_backup(path: str, old_text: str, new_text: str, dry_run: bool) -> str:
    import difflib
    import shutil
    import time
    diff = "".join(difflib.unified_diff(old_text.splitlines(True), new_text.splitlines(True), path, path + " (new)"))
    if not dry_run and new_text != old_text:
        if old_text:
            backup = "%s.agenthub-backup-%s" % (path, time.strftime("%Y%m%d-%H%M%S"))
            shutil.copy2(path, backup)
            diff += "\n(backup: %s)\n" % backup
        util.ensure_dir(os.path.dirname(path), 0o700)
        mode = os.stat(path).st_mode & 0o777 if old_text else 0o600
        util.atomic_write(path, new_text, mode)
    return diff


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    except FileNotFoundError:
        return ""


def install_codex(dry_run: bool) -> str:
    """Merge hooks into $CODEX_HOME/hooks.json and write $CODEX_HOME/rules/agenthub.rules."""
    home = codex_home()
    hpath = os.path.join(home, "hooks.json")
    old = _read_text(hpath)
    doc = json.loads(old) if old.strip() else {}
    if not isinstance(doc, dict):
        raise core.CommandError("%s is not a JSON object; not touching it" % hpath)
    toml = _read_text(os.path.join(home, "config.toml"))
    # Inline hooks are `[hooks]` / `[[hooks.<Event>]]`; `[hooks.state...]` is Codex's trust record.
    if re.search(r"^\s*\[\[hooks\.|^\s*\[hooks\]|^\s*\[hooks\.(?!state\b)", toml, re.M):
        raise core.CommandError("%s/config.toml defines [hooks] inline; Codex warns when one layer uses both "
                                "formats. Move them to hooks.json first." % home)
    new = json.dumps(merge_codex_hooks(doc, publish.self_command()), indent=2, ensure_ascii=False) + "\n"
    diff = _write_with_backup(hpath, old, new, dry_run)
    rpath = os.path.join(home, "rules", "agenthub.rules")
    diff += _write_with_backup(rpath, _read_text(rpath), codex_rules_text(), dry_run)
    if not dry_run:
        diff += ("\nCodex asks you to trust new or changed hooks: start `codex` and run /hooks once to trust "
                 "the AgentHub hooks; they are skipped until then. Restart Codex to load the rules.\n")
    return diff
