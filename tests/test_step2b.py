"""Fixes found in real-session testing: start state, dead-session sweep, fresh summary, turn watcher."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_step1 import ENTRY, Env, dead_pid, uid  # noqa: E402

from agenthub import core, publish, sessions, statusfile, util, watcher  # noqa: E402


def stamp(ts: float) -> str:
    """Claude Code's transcript timestamp format, with milliseconds."""
    return util.iso(ts)[:-1] + ".%03dZ" % int((ts % 1) * 1000)


class TranscriptMixin:
    def transcript(self):
        p = os.path.join(self.tmp, "t.jsonl")
        if not os.path.exists(p):
            open(p, "w").close()
        return p

    def add(self, kind, content, ts=None):
        e = {"type": kind, "timestamp": stamp(ts or time.time()), "message": {"role": kind, "content": content}}
        with open(self.transcript(), "a") as f:
            f.write(json.dumps(e) + "\n")
            f.write(json.dumps({"type": "data-flow-records", "timestamp": stamp(time.time())}) + "\n")


class StartStateTest(Env):
    def test_initial_state_by_source(self):
        self.assertEqual(core.initial_state("startup", None), "idle")
        for s in ("clear", "resume", "fork"):
            self.assertEqual(core.initial_state(s, "active"), "idle")
        self.assertEqual(core.initial_state("compact", "active"), "active")
        self.assertEqual(core.initial_state("compact", "idle"), "idle")
        self.assertEqual(core.initial_state("compact", None), "active")
        self.assertEqual(core.initial_state("late", None), "active")

    def test_fresh_start_clears_summary_but_resume_keeps_it(self):
        pid = self.live_pid()
        core.session_start(self.cfg, "claude-code", uid(1), pid, self.proj, tmux="", job="")
        os.environ["AGENTHUB_AGENT"] = "alpha/mlp"
        core.status(self.cfg, "old work")
        core.session_end(self.cfg, uid(1))
        core.session_start(self.cfg, "claude-code", uid(1), pid, self.proj, "resume", tmux="", job="")
        publish.publish(self.cfg, "alpha")
        self.assertEqual(statusfile.parse(self.remote_file("agents/alpha/mlp/status.md"))["summary"], "old work")
        core.session_end(self.cfg, uid(1))
        core.session_start(self.cfg, "claude-code", uid(2), pid, self.proj, "startup", tmux="", job="")
        publish.publish(self.cfg, "alpha")
        self.assertNotIn("summary", statusfile.parse(self.remote_file("agents/alpha/mlp/status.md")))


class SweepTest(Env):
    def test_crashed_session_is_marked_stopped(self):
        harness = subprocess.Popen(["sleep", "300"])
        core.session_start(self.cfg, "claude-code", uid(1), harness.pid, self.proj, tmux="", job="")
        publish.publish(self.cfg, "alpha")
        harness.kill()
        harness.wait()  # crash: no SessionEnd
        self.assertEqual(core.sweep_dead(self.cfg, "alpha"), ["alpha/mlp"])
        publish.publish(self.cfg, "alpha")
        self.assertEqual(statusfile.parse(self.remote_file("agents/alpha/mlp/status.md"))["state"], "stopped")
        self.assertIn("without notice", self.remote_file("agents/alpha/mlp/log.md"))
        self.assertFalse(os.path.exists(os.path.join(sessions.sessions_dir("alpha"), "claims", "mlp.json")))
        self.assertEqual(core.sweep_dead(self.cfg, "alpha"), [])  # once only

    def test_sweep_leaves_a_taken_over_name_alone(self):
        core.session_start(self.cfg, "claude-code", uid(1), self.live_pid(), self.proj, tmux="", job="")
        rec = sessions.load_record("alpha", uid(1))
        rec["pid"] = dead_pid()
        sessions.save_record("alpha", rec)
        # A new session took the name before anyone swept (session_start sweeps first, so build it by hand).
        rec2 = dict(rec, session_id=uid(2), pid=self.live_pid(), state="active")
        sessions.save_record("alpha", rec2)
        self.assertEqual(core.sweep_dead(self.cfg, "alpha"), [])
        self.assertTrue(sessions.load_record("alpha", uid(1))["ended"])
        self.assertEqual(sessions.load_record("alpha", uid(2))["state"], "active")


class WatcherTest(TranscriptMixin, Env):
    def setUp(self):
        super().setUp()
        self.harness = subprocess.Popen(["sleep", "300"])
        core.session_start(self.cfg, "claude-code", uid(1), self.harness.pid, self.proj, tmux="", job="",
                           transcript=self.transcript())
        self.add("user", "earlier prompt", time.time() - 100)

    def tearDown(self):
        if self.harness.poll() is None:
            self.harness.kill()
            self.harness.wait()
        super().tearDown()

    def state(self):
        return sessions.load_record("alpha", uid(1))["state"]

    def test_interrupt_during_text_sets_idle(self):
        core.set_state(self.cfg, uid(1), "active")
        self.add("assistant", [{"type": "text", "text": "Towers Against the Dark..."}])
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "")
        time.sleep(0.01)
        self.add("user", [{"type": "text", "text": "[Request interrupted by user]"}])
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "idle")
        self.assertEqual(self.state(), "idle")
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "exit")

    def test_old_interrupt_marker_does_not_end_a_new_turn(self):
        self.add("user", [{"type": "text", "text": "[Request interrupted by user]"}], time.time() - 5)
        core.set_state(self.cfg, uid(1), "active")  # new prompt after the interrupt
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "")
        self.assertEqual(self.state(), "active")

    def test_deny_with_esc_at_permission_prompt_sets_idle(self):
        core.set_state(self.cfg, uid(1), "active")
        self.add("assistant", [{"type": "tool_use", "name": "Bash", "input": {"command": "sleep 60"}}])
        core.set_state(self.cfg, uid(1), "waiting", extra={"children_at_wait": []})
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "", "the tool_use entry predates waiting")
        time.sleep(0.01)
        self.add("user", [{"type": "tool_result", "content": "The user doesn't want to proceed", "is_error": True}])
        self.add("user", [{"type": "text", "text": "[Request interrupted by user for tool use]"}])
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "idle")

    def test_deny_with_no_sets_active(self):
        core.set_state(self.cfg, uid(1), "waiting", extra={"children_at_wait": []})
        time.sleep(0.01)  # transcript stamps have ms resolution
        self.add("user", [{"type": "tool_result", "content": "The user doesn't want to proceed", "is_error": True}])
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "active")

    def test_approval_detected_by_new_child_process(self):
        # A fake harness that starts a child (the approved command) a moment after the prompt.
        self.harness.kill()
        self.harness.wait()
        code = "import subprocess,time; time.sleep(1.0); subprocess.Popen(['sleep','30']); time.sleep(60)"
        self.harness = subprocess.Popen([sys.executable, "-c", code])
        rec = sessions.load_record("alpha", uid(1))
        rec["pid"] = self.harness.pid
        sessions.save_record("alpha", rec)
        core.set_state(self.cfg, uid(1), "waiting", extra={"children_at_wait": sorted(watcher.children(self.harness.pid))})
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "")
        for _ in range(30):
            time.sleep(0.2)
            if watcher.children(self.harness.pid):
                break
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "active")
        for p in watcher.children(self.harness.pid):
            os.kill(p, 9)

    def test_children_ignores_agenthub_hooks(self):
        hook = subprocess.Popen(["sh", "-c", "sleep 30; : /x/agenthub hook claude-code Notification"])
        other = subprocess.Popen(["sh", "-c", "sleep 30; : approved command"])
        try:
            time.sleep(0.3)
            kids = watcher.children(os.getpid())
            self.assertIn(other.pid, kids)
            self.assertNotIn(hook.pid, kids)
        finally:
            for p in (hook, other):
                p.kill()
                p.wait()

    def test_harness_gone_sweeps_to_stopped(self):
        core.set_state(self.cfg, uid(1), "active")
        self.harness.kill()
        self.harness.wait()
        self.assertEqual(watcher.step(self.cfg, "alpha", uid(1)), "stopped")
        self.assertEqual(self.state(), "stopped")

    def test_watcher_process_end_to_end(self):
        """The detached watcher turns an interrupted turn idle and then exits."""
        env = dict(os.environ, AGENTHUB_WATCH_INTERVAL="0.2")
        os.environ.pop("AGENTHUB_NO_SPAWN")
        os.environ["AGENTHUB_WATCH_INTERVAL"] = "0.2"
        try:
            core.set_state(self.cfg, uid(1), "active")
            watcher.ensure("alpha", uid(1))
            self.assertTrue(watcher.running("alpha", uid(1)))
            watcher.ensure("alpha", uid(1))  # second call does not start another
            self.add("user", [{"type": "text", "text": "[Request interrupted by user]"}])
            for _ in range(50):
                time.sleep(0.1)
                if self.state() == "idle" and not watcher.running("alpha", uid(1)):
                    break
            self.assertEqual(self.state(), "idle")
            self.assertFalse(watcher.running("alpha", uid(1)))
        finally:
            os.environ["AGENTHUB_NO_SPAWN"] = "1"
        self.assertTrue(env)


class HookWiringTest(TranscriptMixin, Env):
    def test_permission_hook_records_children_and_transcript(self):
        harness = subprocess.Popen(["sleep", "300"])
        try:
            d = {"session_id": uid(1), "cwd": self.proj, "transcript_path": self.transcript(), "source": "startup"}
            env = dict(os.environ, CLAUDE_PID=str(harness.pid), CLAUDE_CODE_ENTRYPOINT="cli")
            for ev, extra in (("SessionStart", {}), ("UserPromptSubmit", {"prompt": "x"}),
                              ("PermissionRequest", {"tool_name": "Bash"})):
                subprocess.run([sys.executable, "-I", ENTRY, "hook", "claude-code", ev],
                               input=json.dumps(dict(d, **extra)).encode(), env=env, check=True,
                               stdout=subprocess.DEVNULL)
            rec = sessions.load_record("alpha", uid(1))
            self.assertEqual(rec["state"], "waiting")
            self.assertEqual(rec["transcript"], self.transcript())
            self.assertIn("children_at_wait", rec)
        finally:
            harness.kill()
            harness.wait()


if __name__ == "__main__":
    unittest.main()
