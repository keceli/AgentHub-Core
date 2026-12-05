"""Step 6 tests: Codex integration (hooks.json, rules, hook events, sandbox message, rollout files).

Hook payloads are the ones codex 0.162 sent in a recorded probe. The Codex process is stood in for by
/bin/sh started under the name `codex`, so the hook finds it as its parent exactly as with real Codex."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_step1 import ENTRY, Env, uid  # noqa: E402

from agenthub import cli, hooks, sessions, watcher  # noqa: E402


class CodexHookTest(Env):
    def setUp(self):
        super().setUp()
        self.bin = os.path.join(self.tmp, "codexbin")
        os.makedirs(self.bin)
        os.symlink("/bin/sh", os.path.join(self.bin, "codex"))

    def hook(self, event, sid=uid(1), subcommand=None, **fields):
        """Run `agenthub hook codex EVENT` as a child of a process named codex (optionally `codex exec`)."""
        d = {"session_id": sid, "transcript_path": None, "cwd": self.proj, "hook_event_name": event,
             "model": "gpt-x", "permission_mode": "default"}
        if event not in ("SessionStart", "SessionEnd"):
            d["turn_id"] = "t-1"
        d.update(fields)
        inner = os.path.join(self.tmp, subcommand or "interactive")
        with open(inner, "w") as f:
            f.write('"%s" -I "%s" hook codex %s\ntrue\n' % (sys.executable, ENTRY, event))
        t = time.time()
        p = subprocess.run([os.path.join(self.bin, "codex"), os.path.basename(inner)], cwd=self.tmp,
                           input=json.dumps(d).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertEqual(p.stderr, b"")
        self.assertLess(time.time() - t, 2.5, "%s hook too slow" % event)
        return p.stdout.decode()

    def state(self, sid=uid(1)):
        return sessions.load_record("alpha", sid)["state"]

    def test_turn_cycle(self):
        out = self.hook("SessionStart", source="startup")
        self.assertIn("registered as agent alpha/mlp", out)
        rec = sessions.load_record("alpha", uid(1))
        self.assertEqual(rec["harness"], "codex")
        self.assertEqual(self.state(), "idle")
        self.hook("UserPromptSubmit", prompt="hi")
        self.assertEqual(self.state(), "active")
        self.hook("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"})
        self.assertEqual(self.state(), "waiting")
        self.hook("PostToolUse", tool_name="Bash", tool_input={}, tool_response="ok", tool_use_id="x")
        self.assertEqual(self.state(), "active")
        self.hook("Interrupt")
        self.assertEqual(self.state(), "idle")
        self.hook("UserPromptSubmit", prompt="again")
        self.hook("Stop", stop_hook_active=False, last_assistant_message="done")
        self.assertEqual(self.state(), "idle")
        self.hook("SessionEnd", reason="other")
        self.assertEqual(self.state(), "stopped")

    def test_codex_exec_is_not_registered(self):
        self.assertEqual(self.hook("SessionStart", subcommand="exec", source="startup"), "")
        self.assertIsNone(sessions.load_record("alpha", uid(1)))
        self.assertEqual(self.hook("UserPromptSubmit", subcommand="exec", prompt="x"), "")
        self.assertIsNone(sessions.load_record("alpha", uid(1)))

    def test_model_commands_find_the_agent_by_codex_session_id(self):
        self.hook("SessionStart", source="startup")
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        p = subprocess.run([sys.executable, "-I", ENTRY, "status", "training"], cwd=elsewhere,
                           env=dict(os.environ, CODEX_SESSION_ID=uid(1)), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn(b"alpha/mlp", p.stdout + p.stderr)


class CodexWatcherAndLogTest(Env):
    def test_idle_codex_session_is_watched_until_its_process_exits(self):
        from agenthub import core
        for harness, expect in (("codex", ""), ("claude-code", "exit")):
            sid = uid(7) if harness == "codex" else uid(8)
            pid = self.live_pid()
            core.session_start(self.cfg, harness, sid, pid, self.proj if harness == "codex" else self.proj + "2")
            self.assertEqual(sessions.load_record("alpha", sid)["state"], "idle")
            self.assertEqual(watcher.step(self.cfg, "alpha", sid), expect, harness)
        proc = self._procs[0]
        proc.kill()
        proc.wait()
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(7)), "stopped")
        self.assertEqual(sessions.load_record("alpha", uid(7))["state"], "stopped")

    def test_failed_tool_output_is_not_copied_into_the_log(self):
        from agenthub import core, publish
        core.session_start(self.cfg, "claude-code", uid(1), self.live_pid(), self.proj)
        d = {"session_id": uid(1), "cwd": self.proj, "tool_name": "Bash",
             "error": "Exit code 1\nSECRET-OUTPUT-LINE\nmore"}
        p = subprocess.run([sys.executable, "-I", ENTRY, "hook", "claude-code", "PostToolUseFailure"],
                           input=json.dumps(d).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0)
        text = open(publish.log_path("alpha")).read()
        self.assertIn("PostToolUseFailure", text)
        self.assertIn("Exit code 1", text)
        self.assertNotIn("SECRET-OUTPUT-LINE", text)
        self.assertEqual(os.stat(publish.log_path("alpha")).st_mode & 0o777, 0o600)
        publish.log("alpha", "a\nb")
        self.assertTrue(open(publish.log_path("alpha")).read().rstrip("\n").endswith("a | b"))


class SandboxMessageTest(Env):
    def test_blocked_write_explains_the_sandbox(self):
        state = os.environ["XDG_STATE_HOME"]
        os.makedirs(state, exist_ok=True)
        os.chmod(state, 0o500)
        try:
            p = subprocess.run([sys.executable, "-I", ENTRY, "status", "x"], cwd=self.proj,
                               env=dict(os.environ, CODEX_SANDBOX="seatbelt", AGENTHUB_AGENT="alpha/mlp"),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        finally:
            os.chmod(state, 0o700)
        self.assertEqual(p.returncode, 1)
        self.assertIn(b"blocked by the Codex sandbox", p.stderr)
        self.assertNotIn(b"Traceback", p.stderr)


class CodexInstallTest(Env):
    def setUp(self):
        super().setUp()
        self.home = os.path.join(self.tmp, "codexhome")
        os.makedirs(self.home)
        os.environ["CODEX_HOME"] = self.home

    def test_install_merges_hooks_and_writes_rules(self):
        mine = {"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "notify-me"}]}]}, "other": 1}
        with open(os.path.join(self.home, "hooks.json"), "w") as f:
            json.dump(mine, f)
        diff = hooks.install_codex(dry_run=True)
        self.assertIn("hook codex SessionStart", diff)
        self.assertEqual(json.load(open(os.path.join(self.home, "hooks.json"))), mine, "dry run writes nothing")
        self.assertFalse(os.path.exists(os.path.join(self.home, "rules", "agenthub.rules")))
        out = hooks.install_codex(dry_run=False)
        self.assertIn("/hooks", out)
        doc = json.load(open(os.path.join(self.home, "hooks.json")))
        self.assertEqual(doc["other"], 1)
        self.assertEqual(doc["hooks"]["Stop"][0]["hooks"][0]["command"], "notify-me")
        self.assertEqual(len(doc["hooks"]["Stop"]), 2)
        self.assertEqual(sorted(doc["hooks"]), sorted(e for e, _, _ in hooks.CODEX_EVENTS))
        self.assertTrue(doc["hooks"]["PostToolUse"][0]["hooks"][0]["async"])
        self.assertLessEqual(doc["hooks"]["SessionEnd"][0]["hooks"][0]["timeout"], 3)
        self.assertTrue([n for n in os.listdir(self.home) if n.startswith("hooks.json.agenthub-backup-")])
        hooks.install_codex(dry_run=False)
        self.assertEqual(json.load(open(os.path.join(self.home, "hooks.json"))), doc, "idempotent")

    def test_inline_hooks_in_config_toml_refused(self):
        with open(os.path.join(self.home, "config.toml"), "w") as f:
            f.write('model = "x"\n[[hooks.Stop]]\n')
        with self.assertRaises(Exception):
            hooks.install_codex(dry_run=True)
        with open(os.path.join(self.home, "config.toml"), "w") as f:  # Codex's trust record is fine
            f.write('[hooks.state]\n\n[hooks.state."x@y:plugin.json#hooks[0]:stop:0:0"]\ntrusted_hash = "h"\n')
        self.assertIn("hook codex SessionStart", hooks.install_codex(dry_run=True))

    @unittest.skipUnless(shutil.which("codex"), "codex not installed")
    def test_rules_allow_agent_commands_only(self):
        hooks.install_codex(dry_run=False)
        rules = os.path.join(self.home, "rules", "agenthub.rules")

        def decision(*cmd):
            p = subprocess.run(["codex", "execpolicy", "check", "--rules", rules, "--"] + list(cmd),
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
            return json.loads(p.stdout.decode() or "{}").get("decision")

        self.assertEqual(decision("agenthub", "status", "training 3/10"), "allow")
        self.assertEqual(decision("agenthub", "ask", "q?", "--wait"), "allow")
        for human in ("upgrade", "rotate", "setup-remote", "config-merge", "hooks"):
            self.assertIsNone(decision("agenthub", human), human)


class RolloutTest(unittest.TestCase):
    def test_codex_rollout_entries_count_as_movement(self):
        import tempfile
        d = tempfile.mkdtemp()
        path = os.path.join(d, "rollout.jsonl")
        lines = [
            {"timestamp": "2026-12-05T19:33:33.238Z", "type": "response_item", "payload": {"type": "message"}},
            {"timestamp": "2026-12-05T19:33:34.898Z", "type": "event_msg", "payload": {"type": "token_count"}},
        ]
        with open(path, "w") as f:
            f.write("\n".join(json.dumps(x) for x in lines) + "\n")
        base = watcher._entry_time(lines[0])
        self.assertEqual(watcher.transcript_signal(path, base - 1), "moved")
        self.assertEqual(watcher.transcript_signal(path, base), "", "token counts are not movement")
        with open(path, "a") as f:
            f.write(json.dumps({"timestamp": "2026-12-05T19:40:00.000Z", "type": "event_msg",
                                "payload": {"type": "turn_aborted"}}) + "\n")
        self.assertEqual(watcher.transcript_signal(path, base), "interrupt")
        shutil.rmtree(d)


if __name__ == "__main__":
    unittest.main()


class CodexServerModeTest(Env):
    """Codex's default mode: hooks run under a shared app-server that can restart (sending SessionEnd)
    while the terminal session goes on. Process lookups are stubbed; the decisions are real."""

    def setUp(self):
        super().setUp()
        self.tui = self.live_pid()
        self.saved_fns = (hooks._ancestor, hooks.codex_tui_pid, hooks.codex_terminal_ancestor)
        hooks._ancestor = lambda names: (4242, "codex app-server --listen unix://")
        hooks.codex_terminal_ancestor = lambda chain=None: 0  # hooks run under the server
        hooks.codex_tui_pid = lambda cwd, exclude=frozenset(): self.tui

    def tearDown(self):
        hooks._ancestor, hooks.codex_tui_pid, hooks.codex_terminal_ancestor = self.saved_fns
        super().tearDown()

    def ev(self, event, **f):
        d = {"session_id": uid(1), "cwd": self.proj, "hook_event_name": event, "transcript_path": None}
        d.update(f)
        return hooks.codex(event, d)

    def rec(self):
        return sessions.load_record("alpha", uid(1))

    def test_terminal_process_recorded_and_server_restart_ignored(self):
        self.assertIn("registered as agent alpha/mlp", self.ev("SessionStart", source="startup"))
        self.assertEqual(self.rec()["pid"], self.tui, "the terminal codex, not the server")
        self.ev("UserPromptSubmit", prompt="hi")
        self.ev("SessionEnd", reason="other")  # the server restarted
        self.assertFalse(self.rec()["ended"])
        self.assertEqual(self.rec()["state"], "active")
        proc = self._procs[0]
        proc.kill()
        proc.wait()
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "stopped", "the watcher sees the exit")
        self.assertEqual(self.rec()["state"], "stopped")

    def test_unknown_terminal_process_is_never_swept_and_revives_on_activity(self):
        from agenthub import core
        hooks.codex_tui_pid = lambda cwd, exclude=frozenset(): 0
        self.ev("SessionStart", source="startup")
        self.assertEqual(self.rec()["pid"], 0)
        self.assertEqual(core.sweep_dead(self.cfg, "alpha"), [], "pid unknown: not dead")
        self.ev("SessionEnd", reason="other")
        self.assertEqual(self.rec()["state"], "stopped")
        out = self.ev("UserPromptSubmit", prompt="still here")
        self.assertFalse(self.rec()["ended"])
        self.assertEqual(self.rec()["state"], "active")
        self.assertEqual(self.rec()["agent"], "alpha/mlp")
        self.assertIsInstance(out, str)

    def test_watcher_finds_the_terminal_process_later(self):
        hooks.codex_tui_pid = lambda cwd, exclude=frozenset(): 0
        self.ev("SessionStart", source="startup")
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "")
        hooks.codex_tui_pid = lambda cwd, exclude=frozenset(): self.tui
        watcher.step(self.cfg, "alpha", uid(1))
        self.assertEqual(self.rec()["pid"], self.tui)

    def test_terminal_found_through_the_hook_ancestors_wins(self):
        hooks.codex_terminal_ancestor = lambda chain=None: self.tui
        hooks.codex_tui_pid = lambda cwd, exclude=frozenset(): 999999  # would be wrong
        self.ev("SessionStart", source="startup")
        self.assertEqual(self.rec()["pid"], self.tui)

    def test_terminal_held_by_another_session_is_not_taken(self):
        from agenthub import core
        core.session_start(self.cfg, "codex", uid(5), self.tui, self.proj)  # older window, same folder
        seen = {}

        def lookup(cwd, exclude=frozenset()):
            seen["exclude"] = set(exclude)
            return 0
        hooks.codex_tui_pid = lookup
        self.ev("SessionStart", source="startup")
        self.assertIn(self.tui, seen["exclude"])
        self.assertEqual(self.rec()["pid"], 0)

    def test_name_claim_with_unknown_pid_held_while_the_session_beats(self):
        hooks.codex_tui_pid = lambda cwd, exclude=frozenset(): 0
        self.ev("SessionStart", source="startup")
        from agenthub import core
        other = core.session_start(self.cfg, "claude-code", uid(2), self.live_pid(), self.proj)
        self.assertEqual(other, "alpha/mlp-2")


class ZombieTest(unittest.TestCase):
    def test_unreaped_child_counts_as_dead(self):
        from agenthub import util
        p = subprocess.Popen(["true"])
        time.sleep(0.5)  # exited, not yet waited for: a zombie
        self.assertFalse(util.pid_alive(p.pid))
        p.wait()
        q = subprocess.Popen(["sleep", "5"])
        self.assertTrue(util.pid_alive(q.pid))
        q.kill()
        q.wait()
