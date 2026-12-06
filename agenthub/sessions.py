"""Name claims, session records and "which agent am I?" (design 5.1, 6.2).

Layout under ~/.local/state/agenthub/<host>/sessions/:
    claims/<project>.json     who holds the name <host>/<project> (pid, node, session id, start time)
    by-id/<session>.json      session record: agent name, harness, pid, cwd, tmux, job, state
    by-id/<session>.beat      touched on every tool call (last_seen source)
    claims.lock/              short-lived mkdir lock around claim decisions
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import time

from . import config, util
from .lock import Lock

BEAT_STALE_REMOTE = 24 * 3600  # a claim from another node is presumed dead after this much silence
SESSION_ENV_VARS = (
    "CLAUDE_CODE_SESSION_ID",  # verified: set by Claude Code for its shell tool
    "CODEX_SESSION_ID",  # verified (codex 0.162): equals the hooks' session_id
    "CODEX_THREAD_ID",  # verified (codex 0.162): same value
    "OPENCODE_SESSION_ID",  # set by the AgentHub OpenCode plugin for the agent's shell (verified, 2.0.18)
)
_SID_SAFE = re.compile(r"^[A-Za-z0-9_-]{1,80}$")


class IdentityError(Exception):
    pass


def sessions_dir(host: str) -> str:
    return os.path.join(config.state_dir(host), "sessions")


def _claim_path(host: str, project: str) -> str:
    return os.path.join(sessions_dir(host), "claims", project + ".json")


def _record_path(host: str, sid: str) -> str:
    if not _SID_SAFE.match(sid or ""):
        raise IdentityError("bad session id %r" % (sid,))
    return os.path.join(sessions_dir(host), "by-id", sid + ".json")


def beat_path(host: str, sid: str) -> str:
    return _record_path(host, sid)[: -len(".json")] + ".beat"


def project_name(cwd: str) -> str:
    env = os.environ.get("AGENTHUB_NAME")
    if env:
        return config.sanitize(env, config.PROJECT_MAX)
    name = ""
    try:
        top = subprocess.run(
            ["git", "-C", cwd, "rev-parse", "--show-toplevel"],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=1,
        ).stdout.decode().strip()
        if top:
            name = os.path.basename(top)
    except (OSError, subprocess.SubprocessError):
        pass
    if not name:
        name = os.path.basename(os.path.abspath(cwd)) or "root"
    return config.sanitize(name, config.PROJECT_MAX)


def _holder_alive(claim: dict, host: str) -> bool:
    pid = claim.get("pid", -1)
    if claim.get("node") == util.node() and isinstance(pid, int) and pid > 0:
        return util.pid_alive(pid)
    # Another node with the same host name (its pids are not visible), or a session whose process is
    # unknown (Codex behind its shared server): use its heartbeat.
    sid = claim.get("session_id", "")
    rec = util.read_json(_record_path(host, sid)) if sid else None
    if rec and rec.get("ended"):
        return False
    try:
        last = util.mtime(beat_path(host, sid)) or util.mtime(_record_path(host, sid)) or 0
    except IdentityError:
        last = 0
    return time.time() - last < BEAT_STALE_REMOTE


def claim_name(host: str, base: str, session_id: str, pid: int) -> str:
    """Return the project part of the claimed name (base, base-2, base-3, ...)."""
    lock = Lock(os.path.join(sessions_dir(host), "claims.lock"), remote_stale=60, fresh_grace=10)
    if not lock.acquire(timeout=1):
        raise IdentityError("could not take the name-claim lock")
    try:
        # A resume / clear / compaction of a known session keeps its name if still free or ours.
        rec = util.read_json(_record_path(host, session_id))
        candidates = []
        if rec and rec.get("agent", "").startswith(host + "/"):
            candidates.append(rec["agent"].split("/", 1)[1])
        candidates += [base] + ["%s-%d" % (base, n) for n in range(2, 100)]
        for proj in candidates:
            path = _claim_path(host, proj)
            claim = {"pid": pid, "node": util.node(), "session_id": session_id, "started": util.iso()}
            util.ensure_dir(os.path.dirname(path))
            try:
                fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                cur = util.read_json(path, {}) or {}
                same_process = cur.get("pid") == pid and cur.get("node") == util.node()
                # Ours already; the same harness process with a new session id (/clear, /resume,
                # compaction); or the holder is dead: take it.
                if cur.get("session_id") == session_id or same_process or not _holder_alive(cur, host):
                    util.write_json(path, claim)  # ours already, or the holder is dead: take it
                    return proj
                continue
            with os.fdopen(fd, "w") as f:
                json.dump(claim, f)
            return proj
        raise IdentityError("no free name for %s/%s" % (host, base))
    finally:
        lock.release()


def release_claim(host: str, agent: str, session_id: str) -> None:
    proj = agent.split("/", 1)[1]
    path = _claim_path(host, proj)
    lock = Lock(os.path.join(sessions_dir(host), "claims.lock"), remote_stale=60, fresh_grace=10)
    if not lock.acquire(timeout=1):
        return
    try:
        cur = util.read_json(path, {}) or {}
        if cur.get("session_id") == session_id:
            os.unlink(path)
    except OSError:
        pass
    finally:
        lock.release()


def save_record(host: str, rec: dict) -> None:
    util.write_json(_record_path(host, rec["session_id"]), rec)


def load_record(host: str, sid: str) -> dict | None:
    try:
        return util.read_json(_record_path(host, sid))
    except IdentityError:
        return None


def all_records(host: str) -> list:
    d = os.path.join(sessions_dir(host), "by-id")
    out = []
    try:
        names = sorted(os.listdir(d))
    except OSError:
        return out
    for n in names:
        if n.endswith(".json"):
            rec = util.read_json(os.path.join(d, n))
            if rec and rec.get("session_id") and rec.get("agent"):
                out.append(rec)
    return out


def prune_if_old(host: str, rec: dict, days: int = 30) -> None:
    """Forget ended sessions after a while (resume by id still works: it just re-registers)."""
    try:
        p = _record_path(host, rec["session_id"])
        if time.time() - (util.mtime(p) or time.time()) > days * 86400:
            os.unlink(p)
            try:
                os.unlink(beat_path(host, rec["session_id"]))
            except OSError:
                pass
    except (OSError, IdentityError, KeyError):
        pass


def live_records(host: str) -> list:
    d = os.path.join(sessions_dir(host), "by-id")
    out = []
    try:
        names = os.listdir(d)
    except OSError:
        return out
    for n in sorted(names):
        if not n.endswith(".json"):
            continue
        rec = util.read_json(os.path.join(d, n))
        if not rec or rec.get("ended"):
            continue
        if _holder_alive({"pid": rec.get("pid"), "node": rec.get("node"), "session_id": rec.get("session_id")}, host):
            out.append(rec)
    return out


def _within(child: str, parent: str) -> bool:
    child, parent = os.path.realpath(child), os.path.realpath(parent)
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def resolve(cfg: dict, cwd: str | None = None) -> tuple:
    """Return (agent name, session record or None). Raise IdentityError when unsure."""
    host = config.host_name(cfg)
    env = os.environ.get("AGENTHUB_AGENT")
    if env:
        if not re.match(r"^[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*$", env):
            raise IdentityError("AGENTHUB_AGENT=%r is not a valid agent name" % env)
        if not env.startswith(host + "/"):
            raise IdentityError("AGENTHUB_AGENT=%s does not belong to this host (%s)" % (env, host))
        rec = None
        for r in live_records(host):
            if r.get("agent") == env:
                rec = r
                break
        return env, rec
    for var in SESSION_ENV_VARS:
        sid = os.environ.get(var)
        if sid:
            rec = load_record(host, sid)
            if rec and rec.get("agent"):
                return rec["agent"], rec
    cwd = cwd or os.getcwd()
    matches = [r for r in live_records(host) if r.get("cwd") and _within(cwd, r["cwd"])]
    agents = sorted({r["agent"] for r in matches})
    if len(agents) == 1:
        return agents[0], matches[0]
    if not agents:
        raise IdentityError(
            "no registered agent session found for %s on host %s; "
            "set AGENTHUB_AGENT=<host>/<project> to name one" % (cwd, host)
        )
    raise IdentityError(
        "several agent sessions match %s (%s); set AGENTHUB_AGENT to choose" % (cwd, ", ".join(agents))
    )
