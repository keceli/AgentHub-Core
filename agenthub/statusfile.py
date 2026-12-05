"""status.md: a small YAML-subset front matter. Parsing is strict; anything odd is rejected."""
from __future__ import annotations

import json
import re

from . import util

HARNESSES = ("claude-code", "codex", "opencode")
STATES = ("active", "idle", "waiting", "stopped", "done")

# Order in which fields are written.
FIELDS = (
    "agent", "harness", "ssh_alias", "cwd", "session_id", "tmux", "job", "state",
    "started", "last_seen", "summary", "open_asks",
)

_ALIAS = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_TMUX = re.compile(r"^[A-Za-z0-9_-]{1,40}:[0-9]{1,4}(\.[0-9]{1,4})?$")
_JOB = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\[\]-]{0,79}$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
_OPENCODE_ID = re.compile(r"^ses_[A-Za-z0-9]{8,60}$")  # verified (opencode 2.0.18: ses_ + 26 characters)
SESSION_ID = {"claude-code": _UUID, "codex": _UUID, "opencode": _OPENCODE_ID}
_AGENT = re.compile(r"^[a-z0-9][a-z0-9._-]{0,15}/[a-z0-9][a-z0-9._-]{0,29}$")
_TS = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ$")


def _quote(v: str) -> str:
    return json.dumps(v, ensure_ascii=True)


def dump(fields: dict) -> str:
    out = ["---"]
    for k in FIELDS:
        if k in fields and fields[k] not in (None, ""):
            v = fields[k]
            out.append("%s: %s" % (k, v if isinstance(v, int) else _quote(str(v))))
    out.append("---")
    return "\n".join(out) + "\n"


def parse(text: str) -> dict | None:
    """Return the raw field dict, or None if the file is not well-formed front matter."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            return fields
        if not line.strip():
            continue
        m = re.match(r"^([a-z_]+):\s*(.*)$", line)
        if not m:
            return None
        k, v = m.group(1), m.group(2).strip()
        if k in fields:
            return None  # duplicate keys: reject
        if v.startswith('"'):
            try:
                v = json.loads(v)
            except ValueError:
                return None
            if not isinstance(v, str):
                return None
        else:
            v = re.sub(r"\s+#.*$", "", v).strip()
            if v.startswith("'"):
                return None
        fields[k] = v
    return None  # no closing ---


def _printable_line(s: str, maxlen: int) -> bool:
    return len(s) <= maxlen and not any(ord(c) < 32 or ord(c) == 127 for c in s)


def validate(fields: dict, folder_agent: str) -> dict | None:
    """Return a cleaned copy if every field is valid and ``agent`` equals the folder; else None."""
    if not isinstance(fields, dict):
        return None
    if set(fields) - set(FIELDS):
        return None
    if fields.get("agent") != folder_agent or not _AGENT.match(folder_agent):
        return None
    h = fields.get("harness", "")
    if h and h not in HARNESSES:
        return None
    if fields.get("state", "") not in STATES:
        return None
    for k in ("started", "last_seen"):
        v = fields.get(k, "")
        if v and not (_TS.match(v) and util.parse_iso(v) is not None):
            return None
    if fields.get("ssh_alias") and not _ALIAS.match(fields["ssh_alias"]):
        return None
    if fields.get("tmux") and not _TMUX.match(fields["tmux"]):
        return None
    if fields.get("job") and not _JOB.match(fields["job"]):
        return None
    sid = fields.get("session_id", "")
    if sid and not (h and SESSION_ID[h].match(sid)):
        return None
    cwd = fields.get("cwd", "")
    if cwd and not (cwd.startswith("/") and _printable_line(cwd, 400) and "`" not in cwd):
        return None
    if not _printable_line(fields.get("summary", ""), 300):
        return None
    oa = fields.get("open_asks", "0") or "0"
    if not re.match(r"^\d{1,4}$", str(oa)):
        return None
    clean = dict(fields)
    clean["open_asks"] = int(oa)
    return clean
