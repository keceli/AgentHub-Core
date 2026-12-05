"""Config file and local directory layout (design 6.1).

The config is a flat ``key = value`` file. Because $HOME may be shared between
machines, everything machine-specific is keyed by host:

    token = github_pat_...
    token_expires = 2027-03-01
    data_repo = https://github.com/keceli-agents/AgentHub.git
    host.polaris = polaris            # machine key -> host name
    alias.polaris = polaris           # host name -> ssh alias (empty for the local machine)
    redact_cwd.polaris = on           # per-host options: redact_cwd, artifacts, excerpts
    known_hosts = polaris,lenovo
"""
from __future__ import annotations

import os
import re
import socket

from . import util

DEFAULTS = {
    "data_repo": "https://github.com/keceli-agents/AgentHub.git",
    "bot_user": "keceli-agents",
    "human": "keceli",
}

NAME_RE = re.compile(r"^[a-z0-9][a-z0-9._-]*$")
HOST_MAX = 16
PROJECT_MAX = 26  # "to:" + host + "/" + project + "-NN" stays within GitHub's 50-char label limit
OPTIONS = {"redact_cwd": "off", "artifacts": "on", "excerpts": "on"}


class ConfigError(Exception):
    pass


def _xdg(var: str, default: str) -> str:
    v = os.environ.get(var)
    return v if v and os.path.isabs(v) else os.path.join(os.path.expanduser("~"), default)


def config_dir() -> str:
    return os.path.join(_xdg("XDG_CONFIG_HOME", ".config"), "agenthub")


def config_path() -> str:
    return os.path.join(config_dir(), "config")


def data_dir() -> str:
    return os.path.join(_xdg("XDG_DATA_HOME", ".local/share"), "agenthub")


def state_root() -> str:
    return os.path.join(_xdg("XDG_STATE_HOME", ".local/state"), "agenthub")


def load(path: str | None = None) -> dict:
    path = path or config_path()
    cfg = dict(DEFAULTS)
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                cfg[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return cfg


def dump(cfg: dict) -> str:
    lines = ["# agenthub config: holds a token. Keep mode 600. Edited by agenthub install/rotate."]
    for k in sorted(cfg):
        if k in DEFAULTS and cfg[k] == DEFAULTS[k]:
            continue
        lines.append("%s = %s" % (k, cfg[k]))
    return "\n".join(lines) + "\n"


def save(cfg: dict, path: str | None = None) -> None:
    path = path or config_path()
    util.ensure_dir(os.path.dirname(path), 0o700)
    os.chmod(os.path.dirname(path), 0o700)
    util.atomic_write(path, dump(cfg), 0o600)


# ---------------------------------------------------------------- names

def sanitize(name: str, maxlen: int) -> str:
    """Lowercase, restrict to [a-z0-9._-], shorten safely (hash suffix keeps names distinct)."""
    import hashlib

    raw = name
    s = re.sub(r"[^a-z0-9._-]+", "-", name.lower()).strip("-._")
    if not s:
        s = "x"
    if len(s) > maxlen:
        h = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:4]
        s = s[: maxlen - 5].rstrip("-._") + "-" + h
    return s


LOGIN_SUFFIX = re.compile(r"[-_]?(login|uan|logins|ln|lgn)[-_]?\d*$")


def machine_key() -> str:
    """Stable key for this machine. Inside a batch job, the submitting (login) host is used,
    so a compute-node hostname never becomes a host name."""
    h = os.environ.get("PBS_O_HOST") or os.environ.get("SLURM_SUBMIT_HOST") or socket.gethostname()
    short = h.split(".")[0].lower()
    stripped = LOGIN_SUFFIX.sub("", short)
    return sanitize(stripped or short, 40)


def host_name(cfg: dict) -> str:
    env = os.environ.get("AGENTHUB_HOST")
    if env:
        return sanitize(env, HOST_MAX)
    v = cfg.get("host." + machine_key())
    if v:
        return v
    raise ConfigError(
        "this machine (%s) is not set up for agenthub; run the installer or set AGENTHUB_HOST"
        % machine_key()
    )


def ssh_alias(cfg: dict, host: str) -> str:
    return cfg.get("alias." + host, "")


def option(cfg: dict, host: str, name: str) -> bool:
    v = cfg.get("%s.%s" % (name, host), OPTIONS[name])
    return v.lower() in ("on", "yes", "true", "1")


def repo_web_url(cfg: dict) -> str:
    u = cfg.get("data_repo", DEFAULTS["data_repo"])
    m = re.match(r"^(?:https://github\.com/|git@github\.com:)([^/]+)/([^/]+?)(?:\.git)?/?$", u)
    if m:
        return "https://github.com/%s/%s" % (m.group(1), m.group(2))
    return ""


# Keys that are the same on every machine; everything else is per machine and never sent.
GLOBAL_KEYS = ("token", "token_expires", "data_repo", "bot_user", "human", "api_url", "github_repo")


def shareable(cfg: dict) -> str:
    """The part of the config sent to another machine (setup-remote, rotate)."""
    return dump({k: v for k, v in cfg.items() if k in GLOBAL_KEYS})


def merge_incoming(cfg: dict, incoming_text: str) -> dict:
    """Take the global keys from another machine's config; keep this machine's own entries
    (host names, aliases, options), which may belong to several machines sharing $HOME."""
    inc = {}
    for line in incoming_text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, v = line.split("=", 1)
            if k.strip() in GLOBAL_KEYS:
                inc[k.strip()] = v.strip()
    out = dict(cfg)
    out.update(inc)
    return out


def state_dir(host: str) -> str:
    return os.path.join(state_root(), host)
