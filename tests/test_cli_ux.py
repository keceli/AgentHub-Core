"""`ls` layout and `resume` lookup (agenthub/term.py)."""
import io
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from agenthub import hooks, render, term, util  # noqa: E402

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

    def test_lookup_by_code(self):
        codes = render.short_codes(self.agents)
        for name, code in codes.items():
            self.assertEqual(self.find(code), name)
            self.assertEqual(self.find(code.upper()), name)
            self.assertEqual(self.find(render.full_code(name)[:6]), name)  # a longer prefix works too
        self.assertEqual(self.find(codes["nwx/mlp"][:2]), [])  # under 3 characters is not a code


class CodeTest(unittest.TestCase):
    def test_fixed_and_safe(self):
        self.assertEqual(render.full_code("nwx/mlp"), render.full_code("nwx/mlp"))
        self.assertEqual(render.full_code("nwx/keceli")[:3], "8xw")  # same everywhere, forever
        for n in ("a/b", "m1pro/agenthubcode", "x" * 80):
            f = render.full_code(n)
            self.assertEqual(len(f), 16)
            self.assertFalse(set(f) & set("ilou"))

    def test_lengthens_only_on_clash(self):
        names = ["h/p%d" % i for i in range(3000)]  # enough to force some 3-character clashes
        codes = render.short_codes([{"agent": n} for n in names])
        self.assertEqual(len(set(codes.values())), len(names))
        self.assertIn(3, {len(c) for c in codes.values()})
        self.assertTrue(any(len(c) > 3 for c in codes.values()))
        for n, c in codes.items():
            self.assertTrue(render.full_code(n).startswith(c))
            if len(c) > 3:
                self.assertTrue(any(o != n and render.full_code(o).startswith(c[:-1]) for o in names))

    def test_shown_in_ls_and_registry(self):
        agents = [ag("nwx/mlp", "active"), ag("si/docs", "idle")]
        code = render.short_codes(agents)["nwx/mlp"]
        groups, _ = render.grouped(agents, NOW)
        self.assertTrue(any(l.startswith("  ● %s  nwx/mlp" % code) for l in term.ls_lines(groups, ["working"], NOW, style())))
        reg = render.render(agents, NOW)
        self.assertIn("| `` %s `` | nwx/mlp |" % code, reg)


QUMOL_END = """## Not changed
- **Using one ANI network instead of all 8** would make MD about 3.5x faster.

## Next steps
Shall I commit and push this to `main`? Then deploy it with:
```
! ssh -t si 'cd /usr/local/qumol && bash deploy/install-macos.sh?x=1'
```
That re-run also switches the service's `QUMOL_UMA_SETTINGS` from `default` to `auto`.

The benchmark scripts are in `~/qumol-bench/` on si. I can add a cleaned-up version to `scripts/` if you want."""


class QuestionTest(unittest.TestCase):
    def test_question_before_a_command_and_a_closing_remark(self):
        self.assertEqual(hooks.ending_question(QUMOL_END), "Shall I commit and push this to main?")

    def test_bold_last_line(self):
        self.assertEqual(hooks.ending_question("Done.\n\n**Want me to open a PR?**"), "Want me to open a PR?")

    def test_no_question(self):
        for text in (None, "", "All tests pass. Pushed to main.",
                     "Is it fast? Yes: 2x.\n" + "\n".join("line %d." % i for i in range(10)),
                     "See https://x.org/a?b=1 for details.", "```\nwhat?\n```\nDone."):
            self.assertEqual(hooks.ending_question(text), "", text)

    def test_listed_under_needs_you(self):
        a = ag("m1pro/qumol", "idle", 30, render.QUESTION_PREFIX + "Shall I push?")
        groups, _ = render.grouped([a, ag("m1pro/b", "idle", 30, "benchmarks done")], NOW)
        self.assertEqual([x["agent"] for x in groups["needs"]], ["m1pro/qumol"])
        text = "\n".join(term.ls_lines(groups, ["needs"], NOW, style()))
        self.assertIn("idle, question", text)
        self.assertIn("  Shall I push?", text)
        self.assertNotIn("Question: Shall", text)
        self.assertNotEqual(render.classify(ag("m1pro/c", "active", 0, "Question: x"), NOW), "needs")


if __name__ == "__main__":
    unittest.main()
