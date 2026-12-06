"""Terminal output for `ls` and `resume`: aligned columns, colour only on a terminal (NO_COLOR honoured)."""
from __future__ import annotations

import os
import shutil
import sys

from . import render, util

HARNESS_SHORT = {"claude-code": "claude", "codex": "codex", "opencode": "opencode"}

# group key -> (marker, ascii marker, colour)
GROUP_STYLE = {
    "needs": ("◆", "!", "33"),     # yellow
    "working": ("●", "*", "32"),   # green
    "idle": ("○", "o", "36"),      # cyan
    "stopped": ("■", "-", "90"),   # grey
    "done": ("✓", "+", "34"),      # blue
}


class Style:
    def __init__(self, stream=None, color=None):
        stream = stream or sys.stdout
        tty = hasattr(stream, "isatty") and stream.isatty()
        if color is None:
            color = tty and not os.environ.get("NO_COLOR") and os.environ.get("TERM") != "dumb"
        self.color = color
        enc = (getattr(stream, "encoding", "") or "").lower().replace("-", "")
        self.unicode = enc in ("utf8", "utf_8")
        self.width = shutil.get_terminal_size((100, 24)).columns if tty else 0  # 0: never cut

    def __call__(self, text: str, code: str) -> str:
        return "\033[%sm%s\033[0m" % (code, text) if self.color and text else text

    def marker(self, group: str) -> str:
        m, a, c = GROUP_STYLE[group]
        return self(m if self.unicode else a, c)

    def ellipsis(self) -> str:
        return "…" if self.unicode else "..."


def age(iso: str, now: float) -> str:
    t = util.parse_iso(iso)
    if not t:
        return "-"
    m = max(0, int((now - t) // 60))
    if m < 1:
        return "now"
    if m < 120:
        return "%dm" % m
    if m < 2880:
        return "%dh" % (m // 60)
    return "%dd" % (m // 1440)


def state_text(a: dict, now: float) -> str:
    s = a["state"]
    if render.is_stale(a, now):
        s += ", stale"
    if render.has_question(a):
        s += ", question"
    n = a.get("open_asks", 0)
    if n:
        s += ", %d ask%s" % (n, "" if n == 1 else "s")
    return s


def _cut(text: str, room: int, st: Style) -> str:
    if room <= 0 or len(text) <= room:
        return text
    e = st.ellipsis()
    return text[: max(0, room - len(e))] + e


def ls_lines(groups: dict, shown: list, now: float, st: Style, resume: bool = False, codes: dict = None) -> list:
    rows = [a for k in shown for a in groups[k]]
    codes = codes or render.short_codes([a for k in groups for a in groups[k]])
    w_code = max([len(codes[a["agent"]]) for a in rows] + [render.CODE_MIN])
    w_name = max([len(a["agent"]) for a in rows] + [5])
    w_harn = max([len(HARNESS_SHORT.get(a.get("harness", ""), a.get("harness", ""))) for a in rows] + [6])
    w_state = max([len(state_text(a, now)) for a in rows] + [5])
    titles = dict(render.GROUPS)
    out = []
    for key in shown:
        members = groups[key]
        if not members:
            continue
        if out:
            out.append("")
        colour = GROUP_STYLE[key][2]
        out.append("%s %s" % (st(titles[key].upper(), "1;" + colour), st(str(len(members)), "2")))
        for a in members:
            harn = HARNESS_SHORT.get(a.get("harness", ""), a.get("harness", ""))
            stxt = state_text(a, now)
            when = age(a.get("last_seen", ""), now)
            used = 2 + 1 + 1 + w_code + 2 + w_name + 2 + w_harn + 2 + w_state + 2 + 4 + 2
            summary = a.get("summary", "")
            if render.has_question(a):
                summary = summary[len(render.QUESTION_PREFIX):]
            summary = _cut(summary, st.width - used if st.width else 0, st)
            state_code = "0" if key == "idle" else colour
            out.append("  %s %s  %s  %s  %s  %s  %s" % (
                st.marker(key), st(codes[a["agent"]].ljust(w_code), colour), st(a["agent"].ljust(w_name), "1"), st(harn.ljust(w_harn), "2"),
                st(stxt.ljust(w_state), state_code), st(when.rjust(4), "2"), summary))
            if resume:
                cmd = render.resume_command(a)
                if cmd:
                    out.append("    %s %s" % (st("↳" if st.unicode else ">", "2"), st(cmd, "2")))
    if not out:
        out.append(st("no agents to show", "2"))
    return out


def find_agent(agents: list, query: str) -> tuple:
    """(agent dict or None, candidate names). In order: the exact name, the project part, the short code
    (any prefix of at least CODE_MIN characters of the full code), a substring of the name."""
    q = query.strip().lower()  # agent names and codes are lowercase
    for test in (lambda n: n == q,
                 lambda n: n.split("/", 1)[-1] == q,
                 lambda n: len(q) >= render.CODE_MIN and render.full_code(n).startswith(q),
                 lambda n: q in n):
        hits = [a for a in agents if test(a["agent"])]
        if len(hits) == 1:
            return hits[0], [hits[0]["agent"]]
        if hits:
            return None, sorted(a["agent"] for a in hits)
    return None, []
