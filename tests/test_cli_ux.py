"""`ls` layout and `resume` lookup (agenthub/term.py)."""
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agenthub import render, term, util  # noqa: E402

NOW = 1_800_000_000.0


def ag(name, state, mins=5, summary="", harness="claude-code", **kw):
    a = {"agent": name, "state": state, "harness": harness, "summary": summary,
         "last_seen": util.iso(NOW - mins * 60), "session_id": "abc-123", "cwd": "/w/" + name.split("/")[1]}
    a.update(kw)
    return a


class Plain(io.StringIO):
    encoding = "utf-8"

    def isatty(self):
        return False


def style(width=0, color=False):
    st = term.Style(Plain(), color=color)
    st.width = width
    return st


class LsTest(unittest.TestCase):
    def setUp(self):
        self.agents = [
            ag("nwx/mlp", "waiting", 3, "Which dataset?", harness="codex"),
            ag("m1pro/web", "active", 0, "Building the page"),
            ag("m1pro/old", "active", 200, "long job"),
            ag("si/docs", "idle", 600, "x" * 300, harness="opencode", open_asks=1),
            ag("si/fin", "done", 60, "shipped"),
        ]
        self.groups, _ = render.grouped(self.agents, NOW)

    def lines(self, shown=("needs", "working", "idle"), **kw):
        return term.ls_lines(self.groups, list(shown), NOW, kw.pop("st", style()), **kw)

    def test_groups_rows_and_no_resume_by_default(self):
        out = self.lines()
        text = "\n".join(out)
        self.assertEqual([l for l in out if l and not l.startswith(" ")], ["NEEDS YOU 2", "WORKING 2"])
        self.assertNotIn("IDLE", text)  # si/docs has an open ask: it needs you
        self.assertIn("active, stale", text)
        self.assertIn("idle, 1 ask", text)
        self.assertIn("codex", text)
        self.assertIn("claude ", text)
        self.assertNotIn("--resume", text)
        self.assertNotIn("si/fin", text)
        self.assertNotIn("\033[", text)

    def test_columns_line_up(self):
        out = self.lines()
        rows = {a["agent"]: next(l for l in out if " %s " % a["agent"] in l)
                for a in self.agents if a["agent"] != "si/fin"}
        for field in (lambda a: term.HARNESS_SHORT[a["harness"]], lambda a: term.state_text(a, NOW),
                      lambda a: a["summary"][:20]):  # ages are right-aligned: summaries line up after them
            starts = {rows[a["agent"]].index(field(a), len(a["agent"]) + 4)
                      for a in self.agents if a["agent"] in rows}
            self.assertEqual(len(starts), 1, rows)

    def test_summary_cut_to_width(self):
        out = self.lines(st=style(width=80))
        self.assertTrue(all(len(l) <= 80 for l in out), out)
        self.assertTrue(any(l.endswith("…") for l in out))
        # Not a terminal: nothing is cut.
        self.assertTrue(any("x" * 300 in l for l in self.lines()))

    def test_resume_lines(self):
        out = self.lines(resume=True)
        self.assertIn("    ↳ cd /w/web && claude --resume abc-123", out)

    def test_all_and_empty(self):
        self.assertIn("DONE 1", self.lines(shown=[k for k, _ in render.GROUPS]))
        self.assertEqual(term.ls_lines({k: [] for k, _ in render.GROUPS}, ["needs"], NOW, style()),
                         ["no agents to show"])

    def test_color_and_ascii(self):
        st = style(color=True)
        st.unicode = False
        text = "\n".join(self.lines(st=st))
        self.assertIn("\033[1;33mNEEDS YOU\033[0m", text)
        self.assertNotIn("●", text)

    def test_age(self):
        self.assertEqual([term.age(util.iso(NOW - s), NOW) for s in (10, 300, 3 * 3600, 5 * 86400)],
                         ["now", "5m", "3h", "5d"])
        self.assertEqual(term.age("", NOW), "-")


class FindTest(unittest.TestCase):
    agents = [ag("m1pro/hub", "idle"), ag("m1pro/hub-2", "idle"), ag("nwx/hub", "idle"), ag("nwx/mlp", "idle")]

    def find(self, q):
        a, names = term.find_agent(self.agents, q)
        return a["agent"] if a else names

    def test_lookup(self):
        self.assertEqual(self.find("nwx/hub"), "nwx/hub")
        self.assertEqual(self.find("NWX/HUB"), "nwx/hub")
        self.assertEqual(self.find("mlp"), "nwx/mlp")
        self.assertEqual(self.find("hub-2"), "m1pro/hub-2")
        self.assertEqual(self.find("hub"), ["m1pro/hub", "nwx/hub"])  # project name in two hosts
        self.assertEqual(self.find("zzz"), [])


if __name__ == "__main__":
    unittest.main()
