"""AgentHub installer (run through ./install). Standard library only.

1. Copy the code to ~/.local/share/agenthub/<version>/ (read-only) and record the commit.
2. Write ~/.local/bin/agenthub, a wrapper that runs that copy with a fixed interpreter, and the
   short alias ~/.local/bin/ahub (a symlink to it) unless something else already has that name.
3. Write the config (token asked once, hidden input), with this machine's host name.
4. Clone the data repo with AgentHub's own credential helper (by running the installed copy).
"""
from __future__ import annotations

import argparse
import datetime
import getpass
import hashlib
import os
import re
import shutil
import subprocess
import sys

SRC = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SRC)

from agenthub import __version__, config, util  # noqa: E402

from agenthub.publish import WRAPPER_MARKER as MARKER  # noqa: E402
CODE_FILES = ["agenthub.py", "install", "install.py"]
CODE_DIRS = ["agenthub"]


def die(msg: str) -> None:
    sys.stderr.write("agenthub install: %s\n" % msg)
    sys.exit(1)


def code_files() -> list:
    files = [f for f in CODE_FILES if os.path.isfile(os.path.join(SRC, f))]
    for d in CODE_DIRS:
        for n in sorted(os.listdir(os.path.join(SRC, d))):
            if n.endswith(".py"):
                files.append(os.path.join(d, n))
    return files


def content_hash(files: list) -> str:
    h = hashlib.sha256()
    for f in files:
        h.update(f.encode() + b"\0")
        with open(os.path.join(SRC, f), "rb") as fh:
            h.update(fh.read())
    return h.hexdigest()


def source_commit() -> tuple:
    """(commit, dirty) of the source tree; falls back to INSTALLED.json when installing a copy."""
    try:
        commit = subprocess.run(["git", "-C", SRC, "rev-parse", "HEAD"], stdout=subprocess.PIPE,
                                stderr=subprocess.DEVNULL, timeout=10).stdout.decode().strip()
        if re.match(r"^[0-9a-f]{40}$", commit):
            dirty = subprocess.run(["git", "-C", SRC, "status", "--porcelain", "--", *CODE_FILES, *CODE_DIRS],
                                   stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=10).stdout.strip() != b""
            return commit, dirty
    except (OSError, subprocess.SubprocessError):
        pass
    info = util.read_json(os.path.join(SRC, "INSTALLED.json"), {}) or {}
    return info.get("commit", "unknown"), bool(info.get("dirty", True))


def install_code(files: list) -> tuple:
    commit, dirty = source_commit()
    chash = content_hash(files)
    vname = "%s-%s" % (__version__, commit[:12] if commit != "unknown" else "nogit")
    if dirty or commit == "unknown":
        vname += "-dirty-" + chash[:8]
    root = util.ensure_dir(config.data_dir(), 0o755)
    dest = os.path.join(root, vname)
    if os.path.isdir(dest):
        info = util.read_json(os.path.join(dest, "INSTALLED.json"), {}) or {}
        if info.get("content") == chash:
            return dest, commit, dirty
        _make_writable(dest)
        shutil.rmtree(dest)
    tmp = dest + ".tmp-%d" % os.getpid()
    for f in files:
        os.makedirs(os.path.dirname(os.path.join(tmp, f)), exist_ok=True)
        shutil.copy2(os.path.join(SRC, f), os.path.join(tmp, f))
    util.write_json(os.path.join(tmp, "INSTALLED.json"), {
        "version": __version__, "commit": commit, "dirty": dirty, "content": chash,
        "installed": util.iso(), "source": SRC,
    })
    # Read-only: the pinned copy is never modified in place, only replaced by `agenthub upgrade`.
    for dp, dns, fns in os.walk(tmp, topdown=False):
        for fn in fns:
            p = os.path.join(dp, fn)
            os.chmod(p, 0o555 if fn in ("install", "agenthub.py") else 0o444)
        os.chmod(dp, 0o555)
    os.rename(tmp, dest)
    return dest, commit, dirty


def _make_writable(path: str) -> None:
    for dp, dns, fns in os.walk(path):
        os.chmod(dp, 0o755)
        for fn in fns:
            os.chmod(os.path.join(dp, fn), 0o644)


def wrapper_path() -> str:
    return os.path.join(os.path.expanduser("~"), ".local", "bin", "agenthub")


def check_no_shadow(wp: str) -> None:
    """Refuse to shadow another program called agenthub."""
    found = shutil.which("agenthub")
    for p in filter(None, {found, wp}):
        if os.path.exists(p) and not _is_ours(p):
            die("%s exists and is not AgentHub's wrapper; refusing to shadow it" % p)


def _is_ours(path: str) -> bool:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            return MARKER in f.read(4096)
    except OSError:
        return False


def _old_pythons(wp: str) -> list:
    try:
        text = open(wp, encoding="utf-8").read()
    except OSError:
        return []
    m = re.search(r"^for py in (.*); do$", text, re.M)
    if not m:
        return []
    import shlex
    return shlex.split(m.group(1))


def write_wrapper(wp: str, dest: str, python: str) -> None:
    """The wrapper tries each interpreter recorded by an install on any machine sharing this $HOME."""
    import shlex
    pys = [python] + [p for p in _old_pythons(wp) if p != python]
    entry = os.path.join(dest, "agenthub.py")
    text = "\n".join([
        "#!/bin/sh",
        MARKER,
        "# Runs the pinned copy %s; changed only by agenthub install/upgrade." % os.path.basename(dest),
        "for py in %s; do" % " ".join(shlex.quote(p) for p in pys[:8]),
        '    [ -x "$py" ] && exec "$py" -I %s "$@"' % shlex.quote(entry),
        "done",
        'echo "agenthub: none of the recorded Python interpreters exists on this machine; re-run the installer" >&2',
        "exit 1",
        "",
    ])
    util.ensure_dir(os.path.dirname(wp), 0o755)
    util.atomic_write(wp, text, 0o755)


ALIAS = "ahub"


def link_alias(wp: str) -> str:
    """~/.local/bin/ahub -> the wrapper. Never replaces anything that is not already that link."""
    lp = os.path.join(os.path.dirname(wp), ALIAS)
    if os.path.islink(lp) and os.readlink(lp) == wp:
        return "alias %s -> %s" % (lp, wp)
    if os.path.lexists(lp):
        return "alias: %s exists and is not AgentHub's link; left alone (use `agenthub`)" % lp
    other = shutil.which(ALIAS)
    try:
        os.symlink(wp, lp)
    except OSError as e:
        return "alias: could not create %s: %s" % (lp, e)
    if other and os.path.realpath(other) != os.path.realpath(wp):
        return "alias %s -> %s (but %s comes first on PATH)" % (lp, wp, other)
    return "alias %s -> %s" % (lp, wp)


def ask(prompt: str, default: str = "") -> str:
    v = input("%s%s: " % (prompt, " [%s]" % default if default else "")).strip()
    return v or default


def configure(a) -> dict:
    cfg = config.load()
    if a.merge_config:
        path = a.merge_config if os.path.isabs(a.merge_config) else os.path.join(SRC, a.merge_config)
        with open(path, encoding="utf-8") as f:
            cfg = config.merge_incoming(cfg, f.read())
    if a.upgrade:
        if not cfg.get("host." + config.machine_key()) and not os.environ.get("AGENTHUB_HOST"):
            die("--upgrade on a machine that is not set up; run the installer (or setup-remote) instead")
        config.save(cfg)
        return cfg
    if a.data_repo:
        cfg["data_repo"] = a.data_repo
    key = config.machine_key()
    host = a.host or cfg.get("host." + key) or config.sanitize(key, config.HOST_MAX)
    if not a.no_prompt and not a.yes and not a.host and not cfg.get("host." + key):
        host = ask("Name for this machine (used in agent names, e.g. %s/myproject)" % host, host)
    host = config.sanitize(host, config.HOST_MAX)
    for k, v in cfg.items():
        if k.startswith("host.") and v == host and k != "host." + key:
            print("note: host name %r is also used by machine %r in this (shared) config" % (host, k[5:]))
    cfg["host." + key] = host
    if a.ssh_alias is not None:
        cfg["alias." + host] = a.ssh_alias
    if not a.no_prompt:
        if cfg.get("token") and (a.yes or ask("A token is already configured. Keep it? (Y/n)", "y").lower().startswith("y")):
            if a.yes:
                print("token: keeping the configured one (-y)")
        else:
            tok = getpass.getpass("Token of %s for %s (hidden): " % (cfg["bot_user"], cfg["data_repo"])).strip()
            if not tok:
                die("no token given")
            cfg["token"] = tok
            while True:
                exp = ask("Token expiry date (YYYY-MM-DD, or never)", "never")
                try:
                    if exp != "never":
                        datetime.date.fromisoformat(exp)
                    break
                except ValueError:
                    print("please use YYYY-MM-DD or never")
            cfg["token_expires"] = exp
    elif not cfg.get("token") and cfg["data_repo"].startswith("https://"):
        die("--no-prompt but the config holds no token (setup-remote sends it first)")
    for kv in a.set or []:
        k, _, v = kv.partition("=")
        if k not in config.OPTIONS or v not in ("on", "off"):
            die("--set expects one of %s with =on or =off, not %r" % (", ".join(sorted(config.OPTIONS)), kv))
        cfg["%s.%s" % (k, host)] = v
    config.save(cfg)
    return cfg


def prune_versions(keep_dir: str, keep: int = 3) -> None:
    """Remove old pinned copies, keeping the current one and the newest few."""
    root = config.data_dir()
    dirs = [os.path.join(root, d) for d in os.listdir(root)
            if re.match(r"^\d+\.\d+\.\d+-", d) and ".tmp-" not in d and os.path.isdir(os.path.join(root, d))]
    dirs.sort(key=lambda d: os.stat(d).st_mtime, reverse=True)
    for d in dirs[keep:]:
        if os.path.realpath(d) == os.path.realpath(keep_dir):
            continue
        _make_writable(d)
        shutil.rmtree(d, ignore_errors=True)


def main() -> None:
    p = argparse.ArgumentParser(prog="install")
    p.add_argument("--python", required=True, help="(set by ./install)")
    p.add_argument("--host")
    p.add_argument("--ssh-alias", help="how this machine is reached by ssh (empty for the local machine)")
    p.add_argument("--data-repo")
    p.add_argument("--no-prompt", action="store_true")
    p.add_argument("-y", "--yes", action="store_true",
                   help="answer yes to every yes/no question (diffs are still shown); a missing token is still asked for")
    p.add_argument("--no-clone", action="store_true")
    p.add_argument("--no-hooks", action="store_true", help="do not touch harness settings")
    p.add_argument("--merge-config", help="(setup-remote) shareable config to merge in")
    p.add_argument("--set", action="append", metavar="OPTION=on|off", help="per-machine option, e.g. redact_cwd=on")
    p.add_argument("--upgrade", action="store_true", help="keep the config; replace the code")
    a = p.parse_args()
    try:
        util.require_human("install")
    except util.HumanOnly as e:
        die(str(e))

    if a.upgrade and not a.merge_config and not config.load().get("host." + config.machine_key()) \
            and not os.environ.get("AGENTHUB_HOST"):
        # Checked before anything is written: a failed upgrade must not leave a copy behind.
        die("--upgrade on a machine that is not set up; run the installer (or setup-remote) instead")
    wp = wrapper_path()
    check_no_shadow(wp)
    files = code_files()
    dest, commit, dirty = install_code(files)
    write_wrapper(wp, dest, a.python)
    print("installed %s (commit %s%s) -> %s" % (__version__, commit[:12], ", uncommitted changes" if dirty else "", dest))
    print("wrapper %s (python %s)" % (wp, a.python))
    print(link_alias(wp))
    cfg = configure(a)
    host = config.host_name(cfg)
    print("config %s, host name %s" % (config.config_path(), host))

    prune_versions(dest)
    if not a.no_clone and not a.upgrade:
        print("cloning the data repo and listing agents:", flush=True)
        r = subprocess.run([wp, "ls"], env=dict(os.environ, AGENTHUB_HOST=host))
        if r.returncode != 0:
            print("warning: could not list agents (see %s)" % os.path.join(config.state_dir(host), "agenthub.log"))
    bindir = os.path.dirname(wp)
    if bindir not in os.environ.get("PATH", "").split(os.pathsep):
        print("note: %s is not on PATH; add it to your shell profile" % bindir)
    if a.no_hooks:
        print("hooks: skipped (--no-hooks)")
    else:
        home = os.path.expanduser("~")
        if shutil.which("claude") or os.path.isdir(os.path.join(home, ".claude")):
            install_hooks(wp, "claude-code", "~/.claude/settings.json (hooks and allow rules)", a.no_prompt, a.yes)
        if shutil.which("codex") or os.path.isdir(os.environ.get("CODEX_HOME") or os.path.join(home, ".codex")):
            install_hooks(wp, "codex", "~/.codex/hooks.json and ~/.codex/rules/agenthub.rules", a.no_prompt, a.yes)
        xdg = os.environ.get("XDG_CONFIG_HOME") or os.path.join(home, ".config")
        if shutil.which("opencode") or os.path.isdir(os.path.join(xdg, "opencode")):
            install_hooks(wp, "opencode", "~/.config/opencode/plugins/agenthub.js (a new plugin file)", a.no_prompt, a.yes)
    print("doctor:", flush=True)
    subprocess.run([wp, "doctor"], env=dict(os.environ, AGENTHUB_HOST=host))


def install_hooks(wp: str, harness: str, what: str, no_prompt: bool, yes: bool = False) -> None:
    """Show the change to the harness's files; apply it after confirmation (directly with -y, after showing
    it; silently with --no-prompt)."""
    def hooks_cmd(*extra):
        return subprocess.run([wp, "hooks", "install", harness] + list(extra), cwd=os.path.expanduser("~"),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT).stdout.decode()
    if not no_prompt:
        preview = hooks_cmd("--dry-run")
        if "(no change)" in preview.splitlines():
            print("%s hooks: up to date" % harness)
            return
        print("%s: proposed change to %s:" % (harness, what))
        print(preview)
        if yes:
            print("applying it (-y; a backup is made first)")
        elif not ask("Apply it (a backup is made first)? (y/N)", "n").lower().startswith("y"):
            print("%s hooks: not installed; run `agenthub hooks install %s` later" % (harness, harness))
            return
    print(hooks_cmd())


if __name__ == "__main__":
    main()
