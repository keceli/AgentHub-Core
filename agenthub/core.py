"""Operations behind the commands and (from step 2) the hooks."""
from __future__ import annotations

import hashlib
import os
import sys
import re
import subprocess

from . import config, guard, publish, sessions, statusfile, util

_TMUX_OK = re.compile(r"^[A-Za-z0-9_-]{1,40}:[0-9]{1,4}\.[0-9]{1,4}$")
_JOB_OK = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,79}$")


def detect_tmux() -> str:
    pane = os.environ.get("TMUX_PANE")
    if not os.environ.get("TMUX") or not pane:
        return ""
    try:
        out = subprocess.run(["tmux", "display-message", "-p", "-t", pane, "#S:#I.#P"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=0.5).stdout.decode().strip()
    except (OSError, subprocess.SubprocessError):
        return ""
    return out if _TMUX_OK.match(out) else ""  # unusual session names: leave it out rather than break the row


def detect_job() -> str:
    j = os.environ.get("PBS_JOBID") or os.environ.get("SLURM_JOB_ID") or ""
    return j if _JOB_OK.match(j) else ""


def _log_line(ts: float, what: str) -> str:
    return "- %s %s" % (util.iso(ts), guard.one_line(what, 300))


def _publish_now(host: str) -> None:
    publish.spawn_publisher(host)


# ---------------------------------------------------------------- sessions

def initial_state(source: str, previous: str | None) -> str:
    """State at session start. A new, cleared, resumed or forked session waits for a prompt: idle.
    Compaction can happen mid-turn, so it keeps the state it had. Late registration happens on
    a prompt: active."""
    if source == "compact":
        return previous if previous in ("active", "idle", "waiting", "done") else "active"
    if source == "late":
        return "active"
    return "idle"


def session_start(cfg: dict, harness: str, session_id: str, pid: int, cwd: str, source: str = "startup",
                  tmux: str | None = None, job: str | None = None, transcript: str = "") -> str:
    if harness not in statusfile.HARNESSES:
        raise sessions.IdentityError("unknown harness %r" % harness)
    if not statusfile.SESSION_ID[harness].match(session_id or ""):
        raise sessions.IdentityError("session id %r does not look like a %s id" % (session_id, harness))
    host = config.host_name(cfg)
    sweep_dead(cfg, host)
    base = sessions.project_name(cwd)
    proj = sessions.claim_name(host, base, session_id, pid)
    agent = "%s/%s" % (host, proj)
    tmux = detect_tmux() if tmux is None else tmux
    job = detect_job() if job is None else job
    now = util.now_ts()
    prev = sessions.load_record(host, session_id) or {}
    state = initial_state(source, prev.get("state"))
    rec = {
        "agent": agent, "harness": harness, "session_id": session_id, "pid": pid, "node": util.node(),
        "cwd": os.path.realpath(cwd), "started": util.iso(now), "tmux": tmux, "job": job,
        "state": state, "since": now, "ended": False, "source": source,
        "transcript": transcript or prev.get("transcript", ""),
    }
    sessions.save_record(host, rec)
    util.touch(sessions.beat_path(host, session_id))
    redact = config.option(cfg, host, "redact_cwd")
    fields = {
        "harness": harness,
        "ssh_alias": config.ssh_alias(cfg, host) or None,
        "cwd": None if redact else rec["cwd"],
        "session_id": session_id,
        "tmux": tmux or None,
        "job": job or None,
        "state": state,
        "started": rec["started"],
    }
    if source == "startup":
        fields["summary"] = None  # a fresh session does not inherit the last one's summary
    publish.enqueue(host, {"agent": agent, "kind": "set", "fields": fields, "ts": now})
    publish.enqueue(host, {"agent": agent, "kind": "log", "ts": now,
                           "line": _log_line(now, "session start (%s, %s)" % (harness, source))})
    _publish_now(host)
    return agent


def session_end(cfg: dict, session_id: str, handover: bool = False) -> str | None:
    """End a session. ``handover``: the same harness process continues under a new session
    (/clear, /resume): keep the claim and the published state; the next start takes over."""
    host = config.host_name(cfg)
    rec = sessions.load_record(host, session_id)
    if not rec or not rec.get("agent") or rec.get("ended"):
        return None
    agent = rec["agent"]
    if handover:
        rec["ended"] = True
        sessions.save_record(host, rec)
        return agent
    state = "done" if rec.get("state") == "done" else "stopped"
    rec.update({"ended": True, "state": state})
    sessions.save_record(host, rec)
    sessions.release_claim(host, agent, session_id)
    now = util.now_ts()
    publish.enqueue(host, {"agent": agent, "kind": "set", "fields": {"state": state}, "ts": now})
    publish.enqueue(host, {"agent": agent, "kind": "log", "ts": now, "line": _log_line(now, "session end")})
    _publish_now(host)
    return agent


def set_state(cfg: dict, session_id: str, state: str, keep_done: bool = False,
              only_from: tuple = (), extra: dict | None = None) -> str | None:
    """Change a live session's state (used by hooks).

    keep_done: leave ``done`` alone (turn end after `agenthub done`).
    only_from: change only if the current state is one of these (e.g. clear ``waiting``)."""
    host = config.host_name(cfg)
    rec = sessions.load_record(host, session_id)
    if not rec or not rec.get("agent") or rec.get("ended") or state not in statusfile.STATES:
        return None
    cur = rec.get("state")
    if cur == state or (keep_done and cur == "done") or (only_from and cur not in only_from):
        return rec["agent"]
    rec["state"] = state
    rec["since"] = util.now_ts()
    if state != "waiting":
        rec.pop("waiting_for", None)
        rec.pop("children_at_wait", None)
    rec.update(extra or {})
    sessions.save_record(host, rec)
    publish.enqueue(host, {"agent": rec["agent"], "kind": "set", "fields": {"state": state}})
    _publish_now(host)
    return rec["agent"]


def sweep_dead(cfg: dict, host: str) -> list:
    """Mark sessions on this node whose harness process died without SessionEnd (a crash, kill -9)
    as stopped. The row is only changed if no live session has taken the name over since."""
    swept = []
    me = util.node()
    live_agents = set()
    dead = []
    for rec in sessions.all_records(host):
        if rec.get("ended"):
            sessions.prune_if_old(host, rec)
            continue
        pid = rec.get("pid", -1)
        if rec.get("node") == me and isinstance(pid, int) and pid > 0 and not util.pid_alive(pid):
            dead.append(rec)
        else:
            live_agents.add(rec.get("agent"))
    now = util.now_ts()
    for rec in dead:
        agent = rec["agent"]
        state = "done" if rec.get("state") == "done" else "stopped"
        rec.update({"ended": True, "state": state, "since": now})
        publish.log(host, "swept %s (%s): pid %s gone; caller: %s" % (
            rec.get("agent"), rec.get("session_id", "")[:8], rec.get("pid"), " ".join(sys.argv[1:3])[:40]))
        sessions.save_record(host, rec)
        sessions.release_claim(host, agent, rec["session_id"])
        if agent in live_agents:
            continue
        publish.enqueue(host, {"agent": agent, "kind": "set", "fields": {"state": state}, "ts": now})
        publish.enqueue(host, {"agent": agent, "kind": "log", "ts": now,
                               "line": _log_line(now, "session ended without notice (process gone)")})
        swept.append(agent)
    if swept:
        _publish_now(host)
    return swept


def heartbeat(cfg: dict, session_id: str) -> None:
    """Per tool call: touch the timestamp; publish last_seen at most every 15 minutes."""
    host = config.host_name(cfg)
    rec = sessions.load_record(host, session_id)
    if not rec or not rec.get("agent"):
        return
    util.touch(sessions.beat_path(host, session_id))
    if publish.heartbeat_due(host, rec["agent"]):
        publish.enqueue(host, {"agent": rec["agent"], "kind": "set", "fields": {}})
        _publish_now(host)


# ---------------------------------------------------------------- model commands

class CommandError(Exception):
    pass


def _check_text(text: str) -> str:
    line = guard.one_line(text, 300)
    if not line:
        raise CommandError("empty message")
    s = guard.find_secret(text)
    if s:
        raise CommandError("refused: the text looks like it contains a secret (%s)" % s)
    return line


def _remember_summary(host: str, rec: dict | None, line: str) -> None:
    """The agent's own summary, restored when a turn-end question is answered (hooks)."""
    if rec:
        rec["summary"] = line
        rec.pop("question", None)
        sessions.save_record(host, rec)


def status(cfg: dict, text: str) -> str:
    agent, rec = sessions.resolve(cfg)
    line = _check_text(text)
    host = agent.split("/", 1)[0]
    _remember_summary(host, rec, line)
    now = util.now_ts()
    publish.enqueue(host, {"agent": agent, "kind": "set", "fields": {"summary": line}, "ts": now})
    publish.enqueue(host, {"agent": agent, "kind": "log", "ts": now, "line": _log_line(now, "status: " + line)})
    _publish_now(host)
    return agent


def done(cfg: dict, text: str) -> str:
    agent, rec = sessions.resolve(cfg)
    line = _check_text(text)
    host = agent.split("/", 1)[0]
    if rec:
        rec["state"] = "done"
        _remember_summary(host, rec, line)
    now = util.now_ts()
    publish.enqueue(host, {"agent": agent, "kind": "set", "fields": {"state": "done", "summary": line}, "ts": now})
    publish.enqueue(host, {"agent": agent, "kind": "log", "ts": now, "line": _log_line(now, "done: " + line)})
    _publish_now(host)
    return agent


def save(cfg: dict, path: str, name: str | None = None) -> tuple:
    """Queue an artifact. Returns (agent, stored name, note)."""
    agent, _ = sessions.resolve(cfg)
    host, proj = agent.split("/", 1)
    if not config.option(cfg, host, "artifacts"):
        raise CommandError("artifacts are turned off on this host")
    if not os.path.isfile(path):
        raise CommandError("no such file: %s" % path)
    name = name or os.path.basename(path)
    name = re.sub(r"[^A-Za-z0-9._-]+", "_", name).lstrip(".") or "artifact"
    size = os.path.getsize(path)
    now = util.now_ts()
    if size > guard.MAX_FILE:
        h = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
        apath = os.path.abspath(path)
        if config.option(cfg, host, "redact_cwd"):
            apath = os.path.basename(apath)
        data = ("# Pointer (file too large to store)\n\nhost: %s\npath: %s\nsize: %d\nsha256: %s\n"
                % (host, apath, size, h.hexdigest())).encode()
        name += ".pointer.md"
        note = "larger than 1 MB: stored a pointer instead"
    else:
        with open(path, "rb") as f:
            data = f.read()
        s = guard.find_secret(data.decode("utf-8", "ignore"))
        if s:
            raise CommandError("refused: the file looks like it contains a secret (%s)" % s)
        current = _artifact_bytes(host, proj, name)
        if current + len(data) > guard.MAX_FOLDER:
            raise CommandError("refused: the artifacts folder would exceed %d MB" % (guard.MAX_FOLDER >> 20))
        note = "%d bytes" % len(data)
    blob = publish.store_blob(host, data)
    publish.enqueue(host, {"agent": agent, "kind": "artifact", "name": name, "blob": blob, "ts": now})
    publish.enqueue(host, {"agent": agent, "kind": "log", "ts": now, "line": _log_line(now, "saved artifact " + name)})
    _publish_now(host)
    return agent, name, note


def _artifact_bytes(host: str, proj: str, replacing: str) -> int:
    """Size of the artifacts folder as last fetched, plus queued artifacts, minus the file replaced."""
    adir = os.path.join(publish.clone_dir(host), "agents", host, proj, "artifacts")
    total = 0
    if os.path.isdir(adir) and not os.path.islink(adir):
        for n in os.listdir(adir):
            if n != replacing:
                try:
                    total += os.lstat(os.path.join(adir, n)).st_size
                except OSError:
                    pass
    for op in publish.pending(host):
        if op.get("kind") == "artifact" and op.get("agent") == "%s/%s" % (host, proj) and op.get("name") != replacing:
            try:
                total += os.path.getsize(os.path.join(publish.queue_dir(host), "blobs", op.get("blob", "")))
            except OSError:
                pass
    return total
