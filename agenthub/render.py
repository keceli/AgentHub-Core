"""Build REGISTRY.md (design 8) and the resume command (design 5.3) from status files.

The resume command is never read from a file: it is assembled here from validated fields.
Output depends only on the status files and ``now``.
"""
from __future__ import annotations

import hashlib
import os
import shlex
import urllib.parse

from . import statusfile, util

STALE_AFTER = 2 * 3600
KEEP_DAYS = 14

GROUPS = (
    ("needs", "Needs you"),
    ("working", "Working"),
    ("idle", "Idle"),
    ("stopped", "Stopped"),
    ("done", "Done"),
)


# Short codes: a fixed hash of the agent name, so the same agent has the same code on every machine and in
# REGISTRY.md, with no coordination. Crockford's base32 alphabet (no i, l, o, u: nothing to misread).
CODE_ALPHABET = "0123456789abcdefghjkmnpqrstvwxyz"
CODE_MIN = 3


def full_code(agent: str) -> str:
    n = int.from_bytes(hashlib.sha256(agent.encode("utf-8")).digest()[:10], "big")
    out = ""
    for _ in range(16):
        out += CODE_ALPHABET[n & 31]
        n >>= 5
    return out


def short_codes(agents: list) -> dict:
    """{agent name: code}: the shortest prefix (at least CODE_MIN) of its full code that no other agent shares."""
    full = sorted((full_code(a["agent"]), a["agent"]) for a in agents)

    def common(x: str, y: str) -> int:
        n = 0
        while n < len(x) and n < len(y) and x[n] == y[n]:
            n += 1
        return n

    out = {}
    for i, (f, name) in enumerate(full):
        n = CODE_MIN - 1
        if i > 0:
            n = max(n, common(f, full[i - 1][0]))
        if i + 1 < len(full):
            n = max(n, common(f, full[i + 1][0]))
        out[name] = f[:n + 1]
    return out


def harness_resume(harness: str, session_id: str) -> str:
    # Verified against the installed CLIs: claude 2.x `--resume <id>`, codex 0.16x
    # `codex resume <id>`, opencode 2.x `--session <id>`.
    if harness == "claude-code":
        return "claude --resume " + session_id
    if harness == "codex":
        return "codex resume " + session_id
    if harness == "opencode":
        return "opencode --session " + session_id
    return ""


def resume_command(a: dict) -> str:
    """Assemble from validated fields only. Empty string if nothing sensible can be built."""
    parts = []
    resume = harness_resume(a.get("harness", ""), a.get("session_id", "")) if a.get("session_id") else ""
    if resume:
        if a.get("cwd"):
            resume = "cd %s && %s" % (shlex.quote(a["cwd"]), resume)
        parts.append(resume)
    inner = ""
    if a.get("tmux"):
        inner = "tmux attach -t %s" % a["tmux"]
        if parts:
            inner += " || (%s)" % parts[0]
    elif parts:
        inner = parts[0]
    if not inner:
        return ""
    if a.get("ssh_alias"):
        return "ssh -t %s %s" % (a["ssh_alias"], shlex.quote("bash -lc " + shlex.quote(inner)))
    return inner


def load_agents(root: str) -> tuple:
    """Read agents/<host>/<project>/status.md under ``root``. Returns (valid list, n_ignored)."""
    agents, ignored = [], 0
    base = os.path.join(root, "agents")
    try:
        hosts = sorted(os.listdir(base))
    except OSError:
        return agents, ignored
    for h in hosts:
        hdir = os.path.join(base, h)
        if not os.path.isdir(hdir) or os.path.islink(hdir):
            continue
        for p in sorted(os.listdir(hdir)):
            path = os.path.join(hdir, p, "status.md")
            if os.path.islink(path) or os.path.islink(os.path.join(hdir, p)):
                ignored += 1
                continue
            try:
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read(16384)
            except (OSError, UnicodeDecodeError):
                continue
            raw = statusfile.parse(text)
            clean = statusfile.validate(raw, "%s/%s" % (h, p)) if raw is not None else None
            if clean is None:
                ignored += 1
                continue
            agents.append(clean)
    return agents, ignored


# A Stop hook puts the question an agent ended its turn with into its summary, with this prefix
# (no new status field, so older AgentHub versions and the pinned Action still accept the file).
QUESTION_PREFIX = "Question: "


def has_question(a: dict) -> bool:
    return a.get("state") in ("idle", "done") and str(a.get("summary", "")).startswith(QUESTION_PREFIX)


def classify(a: dict, now: float) -> str | None:
    """Group key, or None if the agent is too old to show."""
    st = a["state"]
    seen = util.parse_iso(a.get("last_seen", "")) or util.parse_iso(a.get("started", "")) or 0
    if st == "waiting" or a.get("open_asks", 0) > 0 or has_question(a):
        return "needs"
    if st == "active":
        return "working"
    if st == "idle":
        return "idle"
    if now - seen > KEEP_DAYS * 86400:
        return None
    return "stopped" if st == "stopped" else "done"


def is_stale(a: dict, now: float) -> bool:
    seen = util.parse_iso(a.get("last_seen", "")) or 0
    return a["state"] == "active" and now - seen > STALE_AFTER


def grouped(agents: list, now: float) -> tuple:
    groups = {k: [] for k, _ in GROUPS}
    hidden = 0
    for a in agents:
        g = classify(a, now)
        if g is None:
            hidden += 1
        else:
            groups[g].append(a)
    for k in groups:
        groups[k].sort(key=lambda a: (-(util.parse_iso(a.get("last_seen", "")) or 0), a["agent"]))
    return groups, hidden


def _cell(s: str) -> str:
    """Neutralise markdown/HTML in a table cell."""
    s = s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    s = s.replace("\\", "\\\\")
    for ch in "|[]`*_#!~":
        s = s.replace(ch, "\\" + ch)
    return s


def _code(s: str) -> str:
    # Inline code in a table: pipes must still be escaped; use enough backticks.
    s = s.replace("|", "\\|")
    return "`` %s ``" % s if s else ""


def render(agents: list, now: float, repo_url: str = "", ignored: int = 0) -> str:
    groups, hidden = grouped(agents, now)
    codes = short_codes(agents)
    out = [
        "# Agents",
        "",
        "<!-- Generated by AgentHub. Do not edit by hand. -->",
        "",
    ]
    for key, title in GROUPS:
        rows = groups[key]
        out.append("## %s (%d)" % (title, len(rows)))
        out.append("")
        if not rows:
            out.append("_none_")
            out.append("")
            continue
        out.append("| Code | Agent | Harness | State | Last seen (UTC) | Summary | Resume | Issues |")
        out.append("|---|---|---|---|---|---|---|---|")
        for a in rows:
            state = a["state"]
            if is_stale(a, now):
                state += " (stale)"
            if a.get("open_asks"):
                state += ", %d open ask%s" % (a["open_asks"], "" if a["open_asks"] == 1 else "s")
            issues = ""
            if repo_url:
                q = urllib.parse.quote('is:open "%s"' % a["agent"])
                issues = "[open](%s/issues?q=%s)" % (repo_url, q)
            out.append("| %s | %s | %s | %s | %s | %s | %s | %s |" % (
                _code(codes[a["agent"]]),
                _cell(a["agent"]),
                _cell(a.get("harness", "")),
                _cell(state),
                _cell(a.get("last_seen", "").replace("T", " ").rstrip("Z")),
                _cell(a.get("summary", "")),
                _code(resume_command(a)),
                issues,
            ))
        out.append("")
    notes = []
    if hidden:
        notes.append("%d stopped/done agent%s older than %d days not shown." % (hidden, "" if hidden == 1 else "s", KEEP_DAYS))
    if ignored:
        notes.append("%d status file%s ignored as invalid." % (ignored, "" if ignored == 1 else "s"))
    if notes:
        out.extend(["---", ""] + ["_%s_  " % n for n in notes] + [""])
    return "\n".join(out).rstrip() + "\n"


def render_dir(root: str, now: float, repo_url: str = "") -> str:
    agents, ignored = load_agents(root)
    return render(agents, now, repo_url, ignored)


def main(argv=None) -> int:
    """Used by the GitHub Action: python -m agenthub.render <data-dir> <repo-url>."""
    import sys

    argv = sys.argv[1:] if argv is None else argv
    root = argv[0] if argv else "."
    url = argv[1] if len(argv) > 1 else ""
    text = render_dir(root, util.now_ts(), url)
    util.atomic_write(os.path.join(root, "REGISTRY.md"), text, 0o644)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
