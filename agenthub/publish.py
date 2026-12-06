"""Queue of pending operations and the publisher (design 6.3, 6.4).

Operations are small JSON files in queue/. The publisher, holding the per-host lock, resets the
clone to the remote, re-applies every queued operation to this host's agent folders, rebuilds
REGISTRY.md with the installed renderer, commits only those paths and pushes. A rejected push
starts over from the fetch. Nothing in the clone is ever executed or imported.
"""
from __future__ import annotations

import hashlib
import json
import os
import random
import shlex
import subprocess
import sys
import time
import uuid

from . import config, guard, render, statusfile, util
from .lock import Lock

ENTRY = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "agenthub.py")
PUSH_ATTEMPTS = 6
GIT_TIMEOUT = 90
HEARTBEAT_EVERY = 15 * 60
LOG_LIMIT = 2000  # lines kept in log.md


class PublishError(Exception):
    pass


# ------------------------------------------------------------------ paths

def _sd(host):
    return config.state_dir(host)


def queue_dir(host):
    return os.path.join(_sd(host), "queue")


def clone_dir(host):
    return os.path.join(_sd(host), "clone")


def cache_dir(host):
    return os.path.join(_sd(host), "cache")


def log_path(host: str) -> str:
    return os.path.join(_sd(host), "agenthub.log")


def open_log(host: str):
    """The local log, append mode, created 600 (it may name paths and sessions)."""
    util.ensure_dir(_sd(host))
    path = log_path(host)
    fd = os.open(path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        if os.fstat(fd).st_mode & 0o077:
            os.fchmod(fd, 0o600)
    except OSError:
        pass
    return os.fdopen(fd, "a", encoding="utf-8")


def log(host, msg):
    """One line per call: newlines in ``msg`` are folded, and it is capped at 2000 characters."""
    msg = " | ".join(str(msg).splitlines())[:2000]
    try:
        with open_log(host) as f:
            f.write("%s pid=%d %s\n" % (util.iso(), os.getpid(), msg))
    except OSError:
        pass


# ------------------------------------------------------------------ queue

def enqueue(host: str, op: dict) -> str:
    """Write one operation. ``op`` must hold ``agent`` and ``kind``."""
    if not op.get("agent", "").startswith(host + "/"):
        raise PublishError("operation for %s does not belong to host %s" % (op.get("agent"), host))
    op = dict(op)
    op.setdefault("ts", time.time())
    op["id"] = uuid.uuid4().hex
    q = util.ensure_dir(queue_dir(host))
    name = "%020d-%s.json" % (int(op["ts"] * 1e6), op["id"][:12])
    util.atomic_write(os.path.join(q, name), json.dumps(op, sort_keys=True))
    return name


def store_blob(host: str, data: bytes) -> str:
    sha = hashlib.sha256(data).hexdigest()
    d = util.ensure_dir(os.path.join(queue_dir(host), "blobs"))
    p = os.path.join(d, sha)
    if not os.path.exists(p):
        util.atomic_write(p, data)
    return sha


def pending(host: str) -> list:
    try:
        names = sorted(n for n in os.listdir(queue_dir(host)) if n.endswith(".json") and not n.startswith("."))
    except OSError:
        return []
    ops = []
    for n in names:
        op = util.read_json(os.path.join(queue_dir(host), n))
        if op is None:
            continue
        op["_file"] = n
        ops.append(op)
    return ops


def _drop(host: str, ops: list) -> None:
    for op in ops:
        try:
            os.unlink(os.path.join(queue_dir(host), op["_file"]))
        except OSError:
            pass
    # Remove blobs no remaining op refers to.
    keep = {o.get("blob") for o in pending(host)}
    bd = os.path.join(queue_dir(host), "blobs")
    try:
        for b in os.listdir(bd):
            if b not in keep and not b.startswith("."):
                os.unlink(os.path.join(bd, b))
    except OSError:
        pass


# ------------------------------------------------------------------ git

# Identifies the wrapper on every installed machine: never change this text (the code repo was later
# renamed AgentHub-Core).
WRAPPER_MARKER = "# agenthub wrapper: installed by AgentHubCode/install"


def wrapper_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".local", "bin", "agenthub")


def self_argv() -> list:
    """Command (argv) that runs the installed tool by absolute path: the wrapper when it is ours
    (it survives upgrades and Python moves), else this interpreter and entry point."""
    w = wrapper_path()
    try:
        with open(w, "r", encoding="utf-8", errors="replace") as f:
            if WRAPPER_MARKER in f.read(4096):
                return [w]
    except OSError:
        pass
    return [sys.executable, "-I", ENTRY]


def self_command() -> str:
    """self_argv() as a shell command."""
    return " ".join(shlex.quote(a) for a in self_argv())


def _helper() -> str:
    return "!%s git-credential" % self_command()


def git(host: str, *args, check=True, timeout=GIT_TIMEOUT, cwd=None):
    env = dict(os.environ)
    env.update({
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_ASKPASS": "",
        "SSH_ASKPASS": "",
        "GCM_INTERACTIVE": "never",
        "GIT_OPTIONAL_LOCKS": "0",
    })
    env.pop("GIT_DIR", None)
    env.pop("GIT_WORK_TREE", None)
    cmd = [
        "git",
        "-c", "credential.helper=",
        "-c", "credential.helper=" + _helper(),
        "-c", "core.hooksPath=/dev/null",
        "-c", "core.fsmonitor=false",
        "-c", "commit.gpgsign=false",
        "-c", "gc.auto=0",
        "-c", "core.logAllRefUpdates=false",
        "-c", "core.symlinks=false",  # symlinks in the data repo are checked out as plain files
    ] + list(args)
    try:
        p = subprocess.run(cmd, cwd=cwd or clone_dir(host), env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise PublishError("git %s timed out" % args[0])
    out, err = p.stdout.decode("utf-8", "replace"), p.stderr.decode("utf-8", "replace")
    if check and p.returncode != 0:
        raise PublishError("git %s failed: %s" % (args[0], err.strip()[-500:]))
    return p.returncode, out, err


def ensure_clone(cfg: dict, host: str) -> str:
    d = clone_dir(host)
    if not os.path.isdir(os.path.join(d, ".git")):
        util.ensure_dir(d)
        git(host, "init", "-q", cwd=d)
        git(host, "symbolic-ref", "HEAD", "refs/heads/main")
        git(host, "remote", "add", "origin", cfg["data_repo"])
    # Keep the recorded configuration current (also used by anyone running git in clone/ by hand).
    git(host, "remote", "set-url", "origin", cfg["data_repo"])
    git(host, "config", "--unset-all", "credential.helper", check=False)
    git(host, "config", "--add", "credential.helper", "")
    git(host, "config", "--add", "credential.helper", _helper())
    for k, v in (("core.hooksPath", "/dev/null"), ("gc.auto", "0"), ("core.logAllRefUpdates", "false"),
                 ("commit.gpgsign", "false"), ("core.symlinks", "false")):
        git(host, "config", k, v)
    return d


def sync_to_remote(host: str) -> bool:
    """Make clone/ equal to origin/main. Returns False if the remote has no main branch yet."""
    rc, out, err = git(host, "fetch", "-q", "--no-tags", "--depth", "1", "origin",
                       "+refs/heads/main:refs/remotes/origin/main", check=False)
    if rc != 0:
        if "couldn't find remote ref" in err or "could not find remote ref" in err.lower():
            # Empty remote: start main from nothing.
            git(host, "symbolic-ref", "HEAD", "refs/heads/main")
            git(host, "update-ref", "-d", "refs/heads/main", check=False)
            git(host, "read-tree", "--empty")
            git(host, "clean", "-ffdxq")
            return False
        raise PublishError("fetch failed: " + err.strip()[-300:])
    git(host, "checkout", "-q", "-f", "-B", "main", "refs/remotes/origin/main")
    git(host, "reset", "-q", "--hard", "refs/remotes/origin/main")
    git(host, "clean", "-ffdxq")
    return True


# ------------------------------------------------------------------ applying operations

def _status_base(host: str, folder: str, agent: str) -> dict:
    """Fields to apply operations on: the remote's file if valid, else our own last copy."""
    if os.path.islink(os.path.join(folder, "status.md")):
        os.unlink(os.path.join(folder, "status.md"))
    try:
        with open(os.path.join(folder, "status.md"), "r", encoding="utf-8") as f:
            raw = statusfile.parse(f.read(16384))
    except (OSError, UnicodeDecodeError):
        raw = None
    if raw is not None and raw.get("agent") == agent:
        clean = {k: v for k, v in raw.items() if k in statusfile.FIELDS}
        return clean
    cached = util.read_json(os.path.join(cache_dir(host), "status", agent.split("/", 1)[1] + ".json"))
    return dict(cached or {})


def _real_dir(root: str, rel: str) -> str:
    """Create root/rel as real directories, replacing any symlink or file in the way."""
    cur = root
    for part in rel.split("/"):
        cur = os.path.join(cur, part)
        if os.path.islink(cur) or (os.path.exists(cur) and not os.path.isdir(cur)):
            os.unlink(cur)
        if not os.path.isdir(cur):
            os.mkdir(cur, 0o755)
    return cur


def _dir_size(path: str) -> int:
    total = 0
    for root, _, files in os.walk(path):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def apply_ops(host: str, clone: str, ops: list) -> list:
    """Apply operations to the working tree. Returns the agent folders touched (repo-relative)."""
    by_agent = {}
    for op in ops:
        by_agent.setdefault(op["agent"], []).append(op)
    touched = []
    for agent in sorted(by_agent):
        h, p = agent.split("/", 1)
        if h != host:
            continue  # never write another host's folders
        rel = os.path.join("agents", h, p)
        folder = _real_dir(clone, rel)
        fields = _status_base(host, folder, agent)
        log_lines = []
        latest = 0.0
        for op in by_agent[agent]:
            latest = max(latest, op.get("ts", 0))
            kind = op.get("kind")
            if kind == "set":
                for k, v in (op.get("fields") or {}).items():
                    if k in statusfile.FIELDS and k != "agent":
                        if v is None:
                            fields.pop(k, None)
                        else:
                            fields[k] = v
            elif kind == "log":
                log_lines.append(op["line"])
            elif kind == "artifact":
                _apply_artifact(host, folder, op, log_lines)
        fields["agent"] = agent
        if latest:
            fields["last_seen"] = util.iso(max(latest, util.parse_iso(fields.get("last_seen", "")) or 0))
        sp = os.path.join(folder, "status.md")
        if os.path.islink(sp):
            os.unlink(sp)
        util.atomic_write(sp, statusfile.dump(fields), 0o644)
        util.write_json(os.path.join(cache_dir(host), "status", p + ".json"), fields)
        if log_lines:
            _append_log(os.path.join(folder, "log.md"), log_lines)
        touched.append(rel)
    return touched


def _append_log(path: str, lines: list) -> None:
    if os.path.islink(path):
        os.unlink(path)
    try:
        with open(path, "r", encoding="utf-8") as f:
            existing = f.read().splitlines()
    except (OSError, UnicodeDecodeError):
        existing = []
    have = set(existing[-500:])
    new = [l for l in lines if l not in have]  # re-applied operations must not duplicate lines
    if not new:
        return
    allines = (existing + new)[-LOG_LIMIT:]
    util.atomic_write(path, "\n".join(allines) + "\n", 0o644)


def _apply_artifact(host: str, folder: str, op: dict, log_lines: list) -> None:
    name = op.get("name", "")
    if not name or "/" in name or name.startswith("."):
        return
    src = os.path.join(queue_dir(host), "blobs", op.get("blob", ""))
    try:
        with open(src, "rb") as f:
            data = f.read()
    except OSError:
        return
    adir = _real_dir(folder, "artifacts")
    dst = os.path.join(adir, name)
    old = os.lstat(dst).st_size if os.path.lexists(dst) else 0
    if _dir_size(adir) - old + len(data) > guard.MAX_FOLDER:
        log_lines.append("- %s artifact %s refused: folder over %d MB" % (util.iso(op["ts"]), name, guard.MAX_FOLDER >> 20))
        return
    if os.path.islink(dst):
        os.unlink(dst)
    util.atomic_write(dst, data, 0o644)


# ------------------------------------------------------------------ publish

def _attempt(cfg: dict, host: str, ops: list) -> str:
    """One fetch/apply/commit/push round: 'ok', 'retry' (push rejected) or raise."""
    clone = ensure_clone(cfg, host)
    had_main = sync_to_remote(host)
    touched = apply_ops(host, clone, ops)
    text = render.render_dir(clone, time.time(), config.repo_web_url(cfg))
    util.atomic_write(os.path.join(clone, "REGISTRY.md"), text, 0o644)
    paths = sorted(set(touched)) + ["REGISTRY.md"]
    git(host, "add", "-A", "--", *paths)
    rc, _, _ = git(host, "diff", "--cached", "--quiet", check=False)
    if rc == 0:
        return "ok"  # nothing changed
    agents = sorted({op["agent"] for op in ops}) or [host]
    msg = "%s: %s" % (", ".join(agents)[:200], _describe(ops))
    git(host, "-c", "user.name=agenthub %s" % host,
        "-c", "user.email=%s@users.noreply.github.com" % cfg.get("bot_user", "agenthub"),
        "commit", "-q", "--no-verify", "-m", msg)
    rc, _, err = git(host, "push", "-q", "origin", "HEAD:refs/heads/main", check=False)
    if rc == 0:
        return "ok"
    low = err.lower()
    if "rejected" in low or "fetch first" in low or "non-fast-forward" in low or "stale info" in low \
            or "cannot lock ref" in low or "failed to update ref" in low:
        return "retry"
    raise PublishError("push failed: " + err.strip()[-300:])


def _describe(ops: list) -> str:
    kinds = []
    for op in ops:
        if op.get("kind") == "set" and "state" in (op.get("fields") or {}):
            kinds.append(op["fields"]["state"])
        elif op.get("kind") == "log":
            kinds.append("log")
        elif op.get("kind") == "artifact":
            kinds.append("artifact")
    seen = []
    for k in kinds:
        if k not in seen:
            seen.append(k)
    return ", ".join(seen) or "last_seen"


def publish(cfg: dict, host: str, wait: float = 0.0) -> str:
    """Publish everything queued for this host. Returns 'ok', 'busy', 'empty' or 'failed'."""
    lock = Lock(os.path.join(_sd(host), "publish.lock"), remote_stale=600)
    if not (lock.acquire(wait) if wait else lock.try_acquire()):
        return "busy"
    result = "empty"
    try:
        for _ in range(20):
            ops = pending(host)
            if not ops:
                break
            result = "failed"
            for attempt in range(PUSH_ATTEMPTS):
                lock.refresh()
                try:
                    r = _attempt(cfg, host, ops)
                except PublishError as e:
                    log(host, "publish failed: %s" % e)
                    r = "failed"
                if r == "ok":
                    _drop(host, ops)
                    util.touch(os.path.join(cache_dir(host), "last-publish"))
                    for a in {op["agent"] for op in ops}:
                        util.touch(os.path.join(cache_dir(host), "published", a.split("/", 1)[1]))
                    result = "ok"
                    break
                if r == "failed":
                    break
                time.sleep(random.uniform(0.2, 1.0) * (attempt + 1))
            if result != "ok":
                break
        if result == "ok" and random.random() < 0.02:
            git(host, "gc", "-q", "--prune=now", check=False, timeout=300)
    finally:
        lock.release()
    # Operations queued while we held the lock would otherwise wait for the next trigger.
    if result == "ok" and pending(host):
        return publish(cfg, host)
    return result


def spawn_publisher(host: str) -> None:
    """Start one detached publisher unless one is already running (it will pick our ops up)."""
    if os.environ.get("AGENTHUB_NO_SPAWN"):
        return
    lock = Lock(os.path.join(_sd(host), "publish.lock"), remote_stale=600)
    if lock.holder_alive():
        # The holder re-checks the queue after releasing the lock, so our ops are not stranded.
        return
    env = dict(os.environ)
    env["AGENTHUB_HOST"] = host
    try:
        logf = open_log(host)
        subprocess.Popen([sys.executable, "-I", ENTRY, "publish", "--quiet"], stdin=subprocess.DEVNULL,
                         stdout=logf, stderr=logf, env=env, start_new_session=True, close_fds=True,
                         cwd="/")
        logf.close()
    except OSError as e:
        log(host, "could not start publisher: %s" % e)


def heartbeat_due(host: str, agent: str) -> bool:
    last = util.mtime(os.path.join(cache_dir(host), "published", agent.split("/", 1)[1])) or 0
    return time.time() - last >= HEARTBEAT_EVERY
