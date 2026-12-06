"""setup-remote, upgrade, rotate (design 4, 9). Human-only commands.

Everything goes to the other machine over ONE ssh connection, as a tar stream on stdin:
the installed code (and, for setup-remote, the shareable part of the config). On the remote
it is unpacked into a fresh private directory under ~/.local/share/agenthub (mktemp -d, umask
077), never a shared temp directory, and the token never appears on a command line.
One connection means one-time-password hosts prompt once.
"""
from __future__ import annotations

import getpass
import io
import os
import re
import shlex
import subprocess
import sys
import tarfile

from . import config, util

ALIAS_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))  # the running (installed) copy


class RemoteError(Exception):
    pass


def _ssh() -> list:
    return shlex.split(os.environ.get("AGENTHUB_SSH", "ssh"))


def _check_alias(alias: str) -> str:
    if not ALIAS_RE.match(alias or ""):
        raise RemoteError("not a usable ssh alias: %r" % alias)
    return alias


def _bundle(extra: dict | None = None) -> bytes:
    """tar of the running installed copy, plus extra {name: text} files (mode 600)."""
    names = [n for n in ("agenthub.py", "install", "install.py", "INSTALLED.json") if os.path.isfile(os.path.join(HERE, n))]
    names += sorted(os.path.join("agenthub", n) for n in os.listdir(os.path.join(HERE, "agenthub")) if n.endswith(".py"))
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        for n in names:
            tar.add(os.path.join(HERE, n), arcname=n, recursive=False)
        for name, text in (extra or {}).items():
            data = text.encode()
            ti = tarfile.TarInfo(name)
            ti.size, ti.mode = len(data), 0o600
            tar.addfile(ti, io.BytesIO(data))
    return buf.getvalue()


def _remote_install(alias: str, install_args: list, extra: dict | None = None) -> int:
    script = "\n".join([
        "set -e",
        "umask 077",
        'mkdir -p "$HOME/.local/share/agenthub" "$HOME/.config/agenthub"',
        'chmod 700 "$HOME/.config/agenthub"',
        'd=$(mktemp -d "$HOME/.local/share/agenthub/incoming.XXXXXX")',
        "trap 'chmod -R u+w \"$d\" 2>/dev/null; rm -rf \"$d\"' EXIT",
        'tar -xf - -C "$d"',
        '"$d/install" ' + " ".join(shlex.quote(a) for a in install_args),
    ])
    cmd = _ssh() + ["-T", "-o", "ConnectTimeout=30", alias, "sh -c " + shlex.quote(script)]
    p = subprocess.run(cmd, input=_bundle(extra))
    return p.returncode


def _known_hosts(cfg: dict) -> list:
    return [h for h in cfg.get("known_hosts", "").split(",") if h]


def _commit() -> str:
    info = util.read_json(os.path.join(HERE, "INSTALLED.json"), {}) or {}
    if not info.get("commit"):
        return "checkout"  # running from a source checkout, not an installed copy
    return info["commit"][:12] + ("-dirty" if info.get("dirty") else "")


def _record_sent(alias: str) -> None:
    """Remember which commit this machine last installed on ``alias`` (shown by `agenthub remotes`)."""
    cfg = config.load()  # reload: an earlier step of this command may have saved the config
    cfg["sent." + alias] = "%s %s" % (_commit(), util.iso(util.now_ts())[:10])
    config.save(cfg)


def _ask_yn(prompt: str, default: bool = False) -> bool:
    d = "Y/n" if default else "y/N"
    v = input("%s (%s): " % (prompt, d)).strip().lower()
    return default if not v else v.startswith("y")


# ---------------------------------------------------------------- setup-remote

# option -> (question, value when answered no, summary label, summary when allowed / restricted).
# Each question asks whether something may be shared, so "yes" always allows and is the default.
SHARE_QUESTIONS = (
    ("redact_cwd", "Share full directory paths instead of just project names?", "on",
     "directory paths", "full paths", "project names only"),
    ("artifacts", "Allow file uploads via `agenthub save`?", "off",
     "file uploads", "allowed", "refused"),
    ("excerpts", "Share inbox message previews instead of just titles?", "off",
     "inbox previews", "shown", "titles only"),
)


def _ask_options(cfg: dict, alias: str, host: str, options: dict):
    """Ask what agents on the new machine may share; returns the options, or None if cancelled."""
    repo = config.repo_web_url(cfg).replace("https://github.com/", "") or cfg.get("data_repo", "the data repo")
    print("Setting up %s. Agents there will be named %s/<project> (change with --host NAME)." % (alias, host))
    print()
    print("What may agents on %s share with %s?" % (alias, repo))
    print('Press Enter to accept the default (Yes), or type "n" to restrict')
    print("sharing for privacy or security reasons.")
    print()
    out = dict(options)
    for n, (opt, q, off, *_rest) in enumerate(SHARE_QUESTIONS, 1):
        if opt not in out and not _ask_yn("%d. %s" % (n, q), True):
            out[opt] = off
    print()
    print("Summary for %s:" % alias)
    print("  %-16s %s/<project>" % ("agent names", host))
    for opt, _q, off, label, allowed, restricted in SHARE_QUESTIONS:
        print("  %-16s %s" % (label, restricted if out.get(opt) == off else allowed))
    print()
    return out if _ask_yn("Set up %s now?" % alias, True) else None


def setup_remote(cfg: dict, alias: str, host: str | None, options: dict, yes: bool) -> int:
    util.require_human("agenthub setup-remote")
    _check_alias(alias)
    host = config.sanitize(host or alias, config.HOST_MAX)
    if not cfg.get("token"):
        raise RemoteError("this machine has no token in its config; run the installer here first")
    if not yes:
        options = _ask_options(cfg, alias, host, options)
        if options is None:
            print("cancelled")
            return 1
    args = ["--no-prompt", "--host", host, "--ssh-alias", alias, "--merge-config", "config.incoming"]
    for k, v in sorted(options.items()):
        args += ["--set", "%s=%s" % (k, v)]
    rc = _remote_install(alias, args, {"config.incoming": config.shareable(cfg)})
    if rc == 0:
        kh = _known_hosts(cfg)
        if alias not in kh:
            cfg["known_hosts"] = ",".join(kh + [alias])
            config.save(cfg)
        _record_sent(alias)
        print("%s is set up. `agenthub rotate` on this machine will also send it a new token." % alias)
    else:
        print("setup of %s failed (exit %d); it is safe to re-run." % (alias, rc))
    return rc


# ---------------------------------------------------------------- upgrade

def upgrade(cfg: dict, remote: str | None, source: str | None, pull: bool, yes: bool = False) -> int:
    util.require_human("agenthub upgrade")
    if remote:
        _check_alias(remote)
        info = util.read_json(os.path.join(HERE, "INSTALLED.json"), {}) or {}
        print("sending %s (commit %s) to %s" % (os.path.basename(HERE), (info.get("commit") or "?")[:12], remote))
        rc = _remote_install(remote, ["--upgrade", "--no-prompt"])
        print("%s: %s" % (remote, "upgraded" if rc == 0 else "failed (exit %d)" % rc))
        if rc == 0:
            _record_sent(remote)
        return rc
    info = util.read_json(os.path.join(HERE, "INSTALLED.json"), {}) or {}
    src = source or info.get("source", "")
    if not src or not os.path.isfile(os.path.join(src, "install")):
        raise RemoteError("no source checkout to upgrade from (installed from %r); use --from <AgentHub-Core checkout>"
                          % src)
    if pull and os.path.isdir(os.path.join(src, ".git")):
        print("updating %s" % src)
        p = subprocess.run(["git", "-C", src, "pull", "--ff-only"])
        if p.returncode != 0:
            raise RemoteError("git pull failed in %s; fix it or use --no-pull" % src)
    args = [os.path.join(src, "install"), "--upgrade"]
    if not sys.stdin.isatty():
        args.append("--no-prompt")
    elif yes:
        args.append("--yes")
    return subprocess.run(args).returncode


def upgrade_all(cfg: dict, source: str | None, pull: bool, yes: bool) -> int:
    """Upgrade this machine, then every known host with the NEW installed copy (this process still runs
    the old one, so each remote upgrade goes through the freshly installed wrapper)."""
    util.require_human("agenthub upgrade")
    rc = upgrade(cfg, None, source, pull, yes)
    if rc != 0:
        print("this machine: failed (exit %d); remote machines not touched" % rc)
        return rc
    from . import publish
    results = [("this machine", "upgraded")]
    for alias in _known_hosts(cfg):
        print()
        r = subprocess.run([publish.wrapper_path(), "upgrade", "--remote", alias]).returncode
        results.append((alias, "upgraded" if r == 0 else "FAILED (exit %d)" % r))
    print()
    print("Summary:")
    for name, what in results:
        print("  %-16s %s" % (name, what))
    if len(results) == 1:
        print("  (no known hosts: machines set up from here with `agenthub setup-remote` are added)")
    return 0 if all(w == "upgraded" for _, w in results) else 1


def remotes(cfg: dict, remove: str | None, check: bool = False) -> int:
    """List the known hosts (set up from this machine) with the commit each was last sent; --check asks each
    machine over ssh what it runs; --remove takes one off the list."""
    kh = _known_hosts(cfg)
    if remove:
        if remove not in kh:
            raise RemoteError("%s is not a known host (see `agenthub remotes`)" % remove)
        util.require_human("agenthub remotes --remove")
        cfg["known_hosts"] = ",".join(h for h in kh if h != remove)
        cfg.pop("sent." + remove, None)
        config.save(cfg)
        print("%s removed; upgrade --all and rotate skip it now (nothing was changed on %s)" % (remove, remove))
        return 0
    c = _commit()
    print("This machine runs %s." % ("a checkout (not installed)" if c == "checkout" else c))
    if not kh:
        print("No known hosts. Machines set up from here with `agenthub setup-remote <alias>` are added.")
        return 0
    print()
    print("Known hosts (set up from this machine; reached by `upgrade --all` and `rotate`):")
    w = max([len(h) for h in kh] + [4])
    print(("  %-*s  %-25s" % (w, "host", "last sent (commit, date)") + ("  running now" if check else "")).rstrip())
    rc = 0
    for h in kh:
        sent = cfg.get("sent." + h, "") or "-"
        line = "  %-*s  %-25s" % (w, h, sent)
        if check:
            now = _remote_version(h)
            rc = rc or (0 if now else 1)
            line += "  " + (now or "unreachable")
        print(line.rstrip())
    if not check:
        print()
        print("`agenthub remotes --check` asks each machine what it runs (one ssh connection each).")
    return rc


def _remote_version(alias: str) -> str:
    """The commit `agenthub version` reports on ``alias``, or '' if it cannot be reached."""
    try:
        p = subprocess.run(_ssh() + ["-T", "-o", "ConnectTimeout=15", _check_alias(alias),
                                     '"$HOME/.local/bin/agenthub" version'],
                           stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=120)
    except (OSError, subprocess.SubprocessError):
        return ""
    for line in p.stdout.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if p.returncode == 0 and len(parts) >= 3 and parts[0] == "agenthub":
            return parts[2][:12] + ("-dirty" if "dirty" in line else "")
    return ""


# ---------------------------------------------------------------- rotate

def rotate(cfg: dict, token_stdin: bool, expires: str | None) -> int:
    util.require_human("agenthub rotate")
    from .github import APIError, Client
    if token_stdin:
        tok = sys.stdin.readline().strip()
    else:
        tok = getpass.getpass("New token of %s (hidden): " % cfg.get("bot_user", "keceli-agents")).strip()
    if not tok:
        raise RemoteError("no token given")
    if expires is None:
        expires = input("Expiry date (YYYY-MM-DD, or never): ").strip() or "never"
    new = dict(cfg, token=tok, token_expires=expires)
    host = config.host_name(cfg)
    try:
        Client(new, host).request("GET", "/repos/%s" % Client(new, host).repo)
    except APIError as e:
        raise RemoteError("the new token does not work (%s); nothing changed" % e)
    config.save(new)
    _clear_auth_flag(host)
    print("token updated on this machine")
    rc = 0
    for alias in _known_hosts(new):
        p = subprocess.run(_ssh() + ["-T", "-o", "ConnectTimeout=30", alias, '"$HOME/.local/bin/agenthub" config-merge'],
                           input=config.shareable(new).encode())
        print("%s: %s" % (alias, "updated" if p.returncode == 0 else "FAILED (exit %d); re-run rotate or setup-remote"
                          % p.returncode))
        rc = rc or p.returncode
    return rc


def _clear_auth_flag(host: str) -> None:
    try:
        os.unlink(os.path.join(config.state_dir(host), "cache", "auth-failed"))
    except OSError:
        pass


def config_merge(cfg: dict) -> int:
    """Remote end of rotate: read the shareable config on stdin and merge it in."""
    util.require_human("agenthub config-merge")
    text = sys.stdin.read(65536)
    new = config.merge_incoming(cfg, text)
    config.save(new)
    try:
        _clear_auth_flag(config.host_name(new))
    except config.ConfigError:
        pass
    print("config updated")
    return 0
