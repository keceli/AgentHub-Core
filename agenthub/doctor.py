"""agenthub doctor: check this machine's setup and say what is wrong. Never prints the token."""
from __future__ import annotations

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time

from . import __version__, config, publish, util

OK, WARN, FAIL = "ok", "warn", "FAIL"


class Report:
    def __init__(self):
        self.lines = []

    def add(self, level: str, msg: str) -> None:
        self.lines.append((level, msg))

    @property
    def failed(self) -> bool:
        return any(l == FAIL for l, _ in self.lines)

    def text(self) -> str:
        return "\n".join("%-4s  %s" % (l, m) for l, m in self.lines)


def _token_expiry(cfg: dict, r: Report) -> None:
    exp = cfg.get("token_expires", "")
    if not exp or exp.lower() in ("never", "none"):
        r.add(OK, "token expiry: none recorded")
        return
    try:
        days = (datetime.date.fromisoformat(exp) - datetime.date.today()).days
    except ValueError:
        r.add(WARN, "token expiry %r is not a date (YYYY-MM-DD); run `agenthub rotate`" % exp)
        return
    if days < 0:
        r.add(FAIL, "token expired on %s: run `agenthub rotate`" % exp)
    elif days <= 14:
        r.add(WARN, "token expires in %d days (%s): run `agenthub rotate` soon" % (days, exp))
    else:
        r.add(OK, "token expires in %d days (%s)" % (days, exp))


def _api(cfg: dict, host: str, r: Report) -> None:
    from .github import APIError, Client
    try:
        cl = Client(cfg, host)
        _, repo = cl.request("GET", "/repos/%s" % cl.repo)
        perms = (repo or {}).get("permissions") or {}
        r.add(OK, "GitHub API: %s reachable%s" % (cl.repo, " (push access)" if perms.get("push") else ""))
        rate = util.read_json(os.path.join(cl.cache, "rate.json")) or {}
        if "remaining" in rate:
            lvl = WARN if rate["remaining"] < 500 else OK
            r.add(lvl, "API requests left this hour: %d" % rate["remaining"])
    except APIError as e:
        if e.status == 401:
            r.add(FAIL, "GitHub API: 401, the token is expired or revoked: run `agenthub rotate`")
        else:
            r.add(FAIL, "GitHub API: %s" % e)


def _clone(cfg: dict, host: str, r: Report) -> None:
    d = publish.clone_dir(host)
    if not os.path.isdir(os.path.join(d, ".git")):
        r.add(WARN, "data repo not cloned yet at %s (the first publish or `agenthub ls` clones it)" % d)
        return
    rc, url, _ = publish.git(host, "remote", "get-url", "origin", check=False)
    url = url.strip()
    if url != cfg.get("data_repo"):
        r.add(FAIL, "clone remote is %s, config says %s" % (url, cfg.get("data_repo")))
    if "@" in url.split("://", 1)[-1].split("/", 1)[0]:
        r.add(FAIL, "the clone's remote URL holds credentials")
    _, helpers, _ = publish.git(host, "config", "--local", "--get-all", "credential.helper", check=False)
    hl = helpers.splitlines()
    if len(hl) == 2 and hl[0] == "" and hl[1].endswith(" git-credential"):
        r.add(OK, "clone credential helper: reset, then agenthub's own")
    else:
        r.add(WARN, "clone credential helper is %r; the next publish rewrites it" % hl)
    tok = cfg.get("token", "")
    try:
        with open(os.path.join(d, ".git", "config"), encoding="utf-8") as f:
            leaked = tok and tok in f.read()
    except OSError:
        leaked = False
    r.add(FAIL if leaked else OK, "token %s the clone's .git/config" % ("FOUND in" if leaked else "not in"))
    try:
        rc, _, err = publish.git(host, "ls-remote", "--heads", "origin", "main", check=False, timeout=30)
        r.add(OK if rc == 0 else FAIL, "data repo fetch: %s" % ("ok" if rc == 0 else err.strip()[-200:]))
    except publish.PublishError as e:
        r.add(FAIL, "data repo fetch: %s" % e)


def _queue(host: str, r: Report) -> None:
    ops = publish.pending(host)
    if not ops:
        r.add(OK, "publish queue empty")
        return
    age = time.time() - min(o.get("ts", time.time()) for o in ops)
    lvl = WARN if age > 600 else OK
    r.add(lvl, "%d operations queued, oldest %d min (see %s)" % (
        len(ops), age // 60, os.path.join(config.state_dir(host), "agenthub.log")))


def _hooks(r: Report) -> None:
    from . import hooks
    path = hooks.claude_settings_path()
    if not os.path.exists(path):
        r.add(OK, "Claude Code: no settings file; hooks not installed")
        return
    try:
        with open(path, encoding="utf-8") as f:
            s = json.load(f)
    except (OSError, ValueError) as e:
        r.add(WARN, "Claude Code settings unreadable: %s" % e)
        return
    want = hooks.claude_hook_entries(publish.self_command())
    have = s.get("hooks") or {}
    missing = [ev for ev, groups in want.items()
               if groups[0]["hooks"][0]["command"] not in json.dumps(have.get(ev, []))]
    r.add(WARN if missing else OK, "Claude Code hooks: %s" % (
        "missing or outdated for %s; run `agenthub hooks install claude-code`" % ", ".join(missing) if missing
        else "all %d installed" % len(want)))
    allow = ((s.get("permissions") or {}).get("allow")) or []
    lack = [a for a in hooks.ALLOW_RULES if a not in allow]
    r.add(OK if not lack else WARN, "allow rules for agent commands: %s" % (
        "present" if not lack else "%d missing (agents get a prompt for each command)" % len(lack)))


def _codex(r: Report) -> None:
    from . import hooks
    home = hooks.codex_home()
    if not (shutil.which("codex") or os.path.isdir(home)):
        return
    try:
        with open(os.path.join(home, "hooks.json"), encoding="utf-8") as f:
            have = json.dumps(json.load(f).get("hooks") or {})
    except (OSError, ValueError, AttributeError):
        have = ""
    want = hooks.codex_hook_entries(publish.self_command())
    missing = [ev for ev, g in want.items() if g[0]["hooks"][0]["command"] not in have]
    r.add(WARN if missing else OK, "Codex hooks: %s" % (
        "missing or outdated for %s; run `agenthub hooks install codex`" % ", ".join(missing) if missing
        else "all %d installed (trust them once with /hooks in codex)" % len(want)))
    try:
        with open(os.path.join(home, "rules", "agenthub.rules"), encoding="utf-8") as f:
            ok = f.read() == hooks.codex_rules_text()
    except OSError:
        ok = False
    r.add(OK if ok else WARN, "Codex rules for agent commands: %s" % (
        "present" if ok else "missing or outdated (agenthub commands fail inside the Codex sandbox)"))


def _opencode(r: Report) -> None:
    from . import opencode
    if not (shutil.which("opencode") or os.path.isdir(opencode.config_dir())):
        return
    try:
        with open(opencode.plugin_path(), encoding="utf-8") as f:
            have = f.read()
    except OSError:
        have = ""
    r.add(OK if have == opencode.plugin_text() else WARN, "OpenCode plugin: %s" % (
        "installed" if have == opencode.plugin_text() else
        ("outdated" if have else "missing") + "; run `agenthub hooks install opencode`"))


def _human_credentials(cfg: dict, r: Report) -> None:
    """Design 5.5: anything posted with the human's account counts as [human]. Warn when an agent on
    this machine could post as the human."""
    human = cfg.get("human", "keceli")
    found = []
    gh = shutil.which("gh")
    if gh:
        try:
            p = subprocess.run([gh, "auth", "status", "--hostname", "github.com"], stdout=subprocess.PIPE,
                               stderr=subprocess.STDOUT, timeout=10, env=dict(os.environ, GH_PROMPT_DISABLED="1"))
            out = p.stdout.decode("utf-8", "replace")
            for m in re.finditer(r"[Ll]ogged in to github\.com (?:account|as) (\S+)", out):
                if m.group(1).strip("()") == human:
                    found.append("gh is signed in as %s" % human)
                    break
        except (OSError, subprocess.SubprocessError):
            pass
    for var in ("GH_TOKEN", "GITHUB_TOKEN"):
        if os.environ.get(var):
            found.append("%s is set in the environment (account unknown)" % var)
    try:
        with open(os.path.join(os.path.expanduser("~"), ".git-credentials"), encoding="utf-8") as f:
            for line in f:
                m = re.match(r"^https://([^:@/]+)(?::[^@]*)?@github\.com", line.strip())
                if m and m.group(1) == human:
                    found.append("~/.git-credentials holds a github.com login for %s" % human)
                    break
    except OSError:
        pass
    if found:
        r.add(WARN, "agents on this machine can post to GitHub as %s, which hub messages trust as [human]: %s"
              % (human, "; ".join(found)))
    else:
        r.add(OK, "no sign-in as %s found for gh, GH_TOKEN/GITHUB_TOKEN or ~/.git-credentials" % human)


def _login_shell_which(prog: str) -> str:
    """PATH as a login shell sets it (a bare `ssh host cmd` shell often lacks ~/.local/bin)."""
    shell = os.environ.get("SHELL") or "/bin/sh"
    try:
        p = subprocess.run([shell, "-lc", "command -v %s" % prog], stdout=subprocess.PIPE,
                           stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL, timeout=10)
        out = p.stdout.decode("utf-8", "replace").strip().splitlines()
        return out[-1] if p.returncode == 0 and out and out[-1].startswith("/") else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def run(cfg: dict) -> Report:
    r = Report()
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    info = util.read_json(os.path.join(here, "INSTALLED.json"), {}) or {}
    r.add(OK, "agenthub %s, commit %s, python %s (%s)" % (
        __version__, (info.get("commit") or "")[:12] or "(running from a checkout)", sys.version.split()[0], sys.executable))
    w = publish.wrapper_path()
    if not os.path.exists(w):
        r.add(FAIL, "wrapper %s missing: re-run the installer" % w)
    else:
        found = shutil.which("agenthub") or _login_shell_which("agenthub")
        if not found:
            r.add(WARN, "%s is not on PATH (not even in a login shell)" % os.path.dirname(w))
        elif os.path.realpath(found) != os.path.realpath(w):
            r.add(FAIL, "`agenthub` on PATH is %s, not the installed wrapper %s" % (found, w))
        else:
            r.add(OK, "wrapper %s" % w)
        lp = os.path.join(os.path.dirname(w), "ahub")
        if os.path.islink(lp) and os.readlink(lp) == w:
            other = shutil.which("ahub")
            if other and os.path.realpath(other) != os.path.realpath(w):
                r.add(WARN, "alias ahub: %s comes first on PATH" % other)
            else:
                r.add(OK, "alias ahub -> %s" % w)
        elif os.path.lexists(lp):
            r.add(OK, "alias ahub: %s is something else; use `agenthub`" % lp)
        else:
            r.add(WARN, "alias ahub missing: re-run the installer (or `agenthub upgrade`)")
    cp = config.config_path()
    if not os.path.exists(cp):
        r.add(FAIL, "no config at %s: run the installer" % cp)
        return r
    dmode, fmode = os.stat(os.path.dirname(cp)).st_mode & 0o777, os.stat(cp).st_mode & 0o777
    r.add(OK if (dmode, fmode) == (0o700, 0o600) else FAIL,
          "config %s (dir %o, file %o; want 700/600)" % (cp, dmode, fmode))
    try:
        host = config.host_name(cfg)
        alias = config.ssh_alias(cfg, host)
        r.add(OK, "host name %s%s" % (host, ", ssh alias %s" % alias if alias else " (local machine)"))
    except config.ConfigError as e:
        r.add(FAIL, str(e))
        return r
    if not cfg.get("token"):
        r.add(FAIL if cfg.get("data_repo", "").startswith("https://") else WARN, "no token in the config")
    _token_expiry(cfg, r)
    if os.path.exists(os.path.join(config.state_dir(host), "cache", "auth-failed")):
        r.add(WARN, "the last GitHub API call returned 401")
    _api(cfg, host, r)
    _clone(cfg, host, r)
    _queue(host, r)
    _hooks(r)
    _codex(r)
    _opencode(r)
    _human_credentials(cfg, r)
    opts = ["%s=%s" % (o, "on" if config.option(cfg, host, o) else "off") for o in sorted(config.OPTIONS)]
    r.add(OK, "options: %s" % ", ".join(opts))
    kh = [h for h in cfg.get("known_hosts", "").split(",") if h]
    if kh:
        r.add(OK, "remote machines set up from here: %s" % ", ".join(kh))
    return r
