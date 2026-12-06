"""Step 2 tests: Claude Code hook state machine, replayed with the JSON Claude Code sends."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_step1 import ENTRY, Env, uid  # noqa: E402

from agenthub import config, core, hooks, publish, sessions, statusfile, util  # noqa: E402


class HookTest(Env):
    def setUp(self):
        super().setUp()
        self.harness = subprocess.Popen(["sleep", "300"])  # stands in for the claude process
        self.env_file = os.path.join(self.tmp, "claude-env")

    def tearDown(self):
        self.harness.kill()
        self.harness.wait()
        super().tearDown()

    def hook(self, event, sid=uid(1), extra_env=None, **fields):
        d = {"session_id": sid, "cwd": self.proj, "hook_event_name": event, "transcript_path": "/x"}
        d.update(fields)
        env = dict(os.environ, CLAUDE_PID=str(self.harness.pid), CLAUDE_ENV_FILE=self.env_file,
                   CLAUDE_CODE_ENTRYPOINT="cli")
        env.update(extra_env or {})
        t = time.time()
        p = subprocess.run([sys.executable, "-I", ENTRY, "hook", "claude-code", event], input=json.dumps(d).encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env, cwd=self.proj)
        self.assertEqual(p.returncode, 0)
        self.assertEqual(p.stderr, b"")
        self.assertLess(time.time() - t, 2.0, "%s hook too slow" % event)
        return p.stdout.decode()

    def state(self, sid=uid(1)):
        return sessions.load_record("alpha", sid)["state"]

    def published_state(self, agent="alpha/mlp"):
        publish.publish(self.cfg, "alpha", wait=10)
        return statusfile.parse(self.remote_file("agents/%s/status.md" % agent))["state"]

    def test_turn_cycle(self):
        out = self.hook("SessionStart", source="startup", model="x")
        self.assertIn("registered as agent alpha/mlp", out)
        with open(self.env_file) as f:
            self.assertEqual(f.read(), "export AGENTHUB_AGENT=alpha/mlp\n")
        self.assertEqual(sessions.load_record("alpha", uid(1))["pid"], self.harness.pid)
        self.assertEqual(self.published_state(), "idle")
        self.hook("UserPromptSubmit", prompt="hi")
        self.hook("PostToolUse", tool_name="Bash", tool_input={}, tool_response={})
        self.hook("Stop", stop_hook_active=False)
        self.assertEqual(self.state(), "idle")
        self.assertEqual(self.published_state(), "idle")
        self.hook("UserPromptSubmit", prompt="again")
        self.assertEqual(self.state(), "active")
        self.hook("StopFailure", error="rate_limit")
        self.assertEqual(self.state(), "idle")

    def test_permission_prompt_and_clearing(self):
        self.hook("SessionStart", source="startup")
        self.hook("UserPromptSubmit", prompt="hi")
        self.hook("PermissionRequest", tool_name="Bash", tool_input={"command": "ls"})
        self.assertEqual(self.state(), "waiting")
        self.assertEqual(self.published_state(), "waiting")
        self.hook("PostToolUse", tool_name="Bash", tool_input={}, tool_response={})
        self.assertEqual(self.state(), "active")
        self.hook("Notification", notification_type="permission_prompt", message="Claude needs permission")
        self.assertEqual(self.state(), "waiting")
        self.hook("Stop")
        self.assertEqual(self.state(), "idle")
        # Elicitation dialogs count as waiting too.
        self.hook("UserPromptSubmit", prompt="x")
        self.hook("Notification", notification_type="elicitation_dialog", message="?")
        self.assertEqual(self.state(), "waiting")
        self.hook("UserPromptSubmit", prompt="y")
        self.assertEqual(self.state(), "active")

    def test_idle_notification_never_means_waiting(self):
        self.hook("SessionStart", source="startup")
        self.hook("Stop")
        self.hook("Notification", notification_type="idle_prompt", message="Claude is waiting for your input")
        self.assertEqual(self.state(), "idle")
        self.hook("Notification", notification_type="auth_success", message="")
        self.assertEqual(self.state(), "idle")

    def test_interrupt(self):
        self.hook("SessionStart", source="startup")
        self.hook("UserPromptSubmit", prompt="long job")
        # Esc during a tool call: Stop does not fire, PostToolUseFailure says is_interrupt.
        self.hook("PostToolUseFailure", tool_name="Bash", tool_input={}, error="interrupted", is_interrupt=True)
        self.assertEqual(self.state(), "idle")
        # Esc while the model is writing: only the idle notification (about 60 s later) arrives.
        self.hook("UserPromptSubmit", prompt="again")
        self.hook("Notification", notification_type="idle_prompt", message="")
        self.assertEqual(self.state(), "idle")

    def test_done_survives_turn_end_and_session_end(self):
        self.hook("SessionStart", source="startup")
        self.hook("UserPromptSubmit", prompt="go")
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID=uid(1))
        subprocess.run([sys.executable, "-I", ENTRY, "done", "all good"], env=env, check=True, cwd=self.proj,
                       stdout=subprocess.DEVNULL)
        self.hook("Stop")
        self.hook("Notification", notification_type="idle_prompt")
        self.assertEqual(self.state(), "done")
        self.hook("SessionEnd", reason="prompt_input_exit")
        self.assertEqual(self.published_state(), "done")

    def test_clear_and_resume_keep_the_name(self):
        self.hook("SessionStart", source="startup")
        # /clear: SessionEnd(reason=clear) for the old id, SessionStart(source=clear) with a new id.
        self.hook("SessionEnd", reason="clear")
        out = self.hook("SessionStart", sid=uid(2), source="clear")
        self.assertIn("alpha/mlp\n", out.replace(" (see", "\n"))
        self.assertNotIn("mlp-2", out)
        self.assertEqual(self.published_state(), "idle")
        self.assertNotIn("stopped", self.remote_file("agents/alpha/mlp/log.md"))
        # Compaction keeps the same id.
        self.hook("SessionStart", sid=uid(2), source="compact")
        self.assertNotIn("mlp-2", json.dumps(sessions.load_record("alpha", uid(2))))
        # Real exit, then `claude --resume` in a new process.
        self.hook("SessionEnd", sid=uid(2), reason="prompt_input_exit")
        self.assertEqual(self.published_state(), "stopped")
        self.harness.kill()
        self.harness.wait()
        self.harness = subprocess.Popen(["sleep", "300"])
        out = self.hook("SessionStart", sid=uid(2), source="resume")
        self.assertIn("registered as agent alpha/mlp ", out)
        self.assertEqual(self.published_state(), "idle")

    def published_field(self, field, agent="alpha/mlp"):
        publish.publish(self.cfg, "alpha", wait=10)
        return statusfile.parse(self.remote_file("agents/%s/status.md" % agent)).get(field)

    def test_turn_end_question_shows_until_the_next_prompt(self):
        self.hook("SessionStart", source="startup")
        self.hook("UserPromptSubmit", prompt="go")
        env = dict(os.environ, CLAUDE_CODE_SESSION_ID=uid(1))
        subprocess.run([sys.executable, "-I", ENTRY, "status", "benchmarks done"], env=env, check=True,
                       cwd=self.proj, stdout=subprocess.DEVNULL)
        self.hook("Stop", last_assistant_message="All done.\n\nShall I commit and push this to `main`?")
        self.assertEqual(self.state(), "idle")
        self.assertEqual(self.published_field("summary"), "Question: Shall I commit and push this to main?")
        self.hook("UserPromptSubmit", prompt="yes")
        self.assertEqual(self.published_field("summary"), "benchmarks done")
        self.hook("Stop", last_assistant_message="Pushed.")
        self.assertEqual(self.published_field("summary"), "benchmarks done")
        # A secret-looking question is not published.
        self.hook("UserPromptSubmit", prompt="x")
        self.hook("Stop", last_assistant_message="Use password=hunter2hunter2 here?")
        self.assertEqual(self.published_field("summary"), "Question: (see the agent's terminal)")

    def test_second_session_same_project_gets_suffix(self):
        self.hook("SessionStart", source="startup")
        other = subprocess.Popen(["sleep", "300"])
        try:
            out = self.hook("SessionStart", sid=uid(2), source="startup", extra_env={"CLAUDE_PID": str(other.pid)})
            self.assertIn("alpha/mlp-2", out)
        finally:
            other.kill()
            other.wait()

    def test_subagent_and_noninteractive_not_registered(self):
        self.assertEqual(self.hook("SessionStart", source="startup", agent_id="a1", agent_type="Explore"), "")
        self.assertEqual(self.hook("SessionStart", sid=uid(3), source="startup",
                                   extra_env={"CLAUDE_CODE_ENTRYPOINT": "sdk-cli"}), "")
        self.assertIsNone(sessions.load_record("alpha", uid(1)))
        self.assertIsNone(sessions.load_record("alpha", uid(3)))
        # Subagent events inside a registered session do not change the main state.
        self.hook("SessionStart", source="startup")
        self.hook("Stop")
        self.hook("UserPromptSubmit", prompt="from subagent", agent_id="a1", agent_type="Explore")
        self.hook("PostToolUseFailure", agent_id="a1", agent_type="Explore", is_interrupt=True, error="x")
        self.assertEqual(self.state(), "idle")

    def test_late_registration_on_first_prompt(self):
        out = self.hook("UserPromptSubmit", prompt="hi")
        self.assertIn("registered as agent alpha/mlp", out)

    def test_hook_is_silent_on_bad_input_and_missing_setup(self):
        p = subprocess.run([sys.executable, "-I", ENTRY, "hook", "claude-code", "SessionStart"], input=b"{not json",
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))
        env = dict(os.environ)
        env.pop("AGENTHUB_HOST")
        p = subprocess.run([sys.executable, "-I", ENTRY, "hook", "claude-code", "SessionStart"],
                           input=json.dumps({"session_id": uid(1), "cwd": self.proj}).encode(),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, env=env)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))

    def test_token_expiry_warning(self):
        import datetime
        self.cfg["token_expires"] = (datetime.date.today() + datetime.timedelta(days=5)).isoformat()
        config.save(self.cfg)
        self.assertIn("expires in 5 days", self.hook("SessionStart", source="startup"))


class SettingsMergeTest(unittest.TestCase):
    def test_merge_keeps_other_settings_and_is_idempotent(self):
        user = {
            "model": "opus",
            "hooks": {
                "Stop": [{"hooks": [{"type": "command", "command": "say done"}]}],
                "PreToolUse": [{"matcher": "Bash", "hooks": [{"type": "command", "command": "check.sh"}]}],
            },
        }
        once = hooks.merge_claude_settings(user, "/h/.local/bin/agenthub")
        twice = hooks.merge_claude_settings(once, "/h/.local/bin/agenthub")
        self.assertEqual(once, twice)
        self.assertEqual(once["model"], "opus")
        self.assertEqual(once["hooks"]["PreToolUse"], user["hooks"]["PreToolUse"])
        stop_cmds = [h["command"] for g in once["hooks"]["Stop"] for h in g["hooks"]]
        self.assertEqual(stop_cmds, ["say done", "/h/.local/bin/agenthub hook claude-code Stop"])
        moved = hooks.merge_claude_settings(once, "/new/agenthub")
        self.assertNotIn("/h/.local/bin/agenthub", json.dumps(moved))
        self.assertTrue(once["hooks"]["PostToolUse"][0]["hooks"][0]["async"])
        self.assertNotIn("async", once["hooks"]["SessionStart"][0]["hooks"][0])
        def ours(ev):
            return [h for g in once["hooks"][ev] for h in g["hooks"] if "agenthub" in h["command"]][0]
        for ev in ("SessionStart", "UserPromptSubmit", "Stop", "StopFailure"):
            self.assertEqual(ours(ev)["timeout"], 3)
        self.assertEqual(ours("SessionEnd")["timeout"], 10)


class LsDrainTest(Env):
    def test_ls_starts_a_publisher_for_ops_queued_while_it_held_the_lock(self):
        agent = core.session_start(self.cfg, "claude-code", uid(1), self.live_pid(), self.proj, tmux="", job="")
        self.assertTrue(publish.pending("alpha"))  # queued; no publisher (spawning is off in tests)
        env = dict(os.environ)
        env.pop("AGENTHUB_NO_SPAWN")
        subprocess.run([sys.executable, "-I", ENTRY, "ls"], env=env, check=True, stdout=subprocess.DEVNULL)
        for _ in range(100):
            if not publish.pending("alpha") and self.remote_file("agents/%s/status.md" % agent):
                break
            time.sleep(0.1)
        self.assertEqual(publish.pending("alpha"), [])
        self.assertIsNotNone(self.remote_file("agents/%s/status.md" % agent))


class WatchdogTest(Env):
    def test_hook_gives_up_within_budget_when_claim_lock_is_stuck(self):
        # A live process holds the claims lock: the hook must still return quickly, silently, exit 0.
        lockdir = os.path.join(sessions.sessions_dir("alpha"), "claims.lock")
        os.makedirs(lockdir)
        util.atomic_write(os.path.join(lockdir, "owner"),
                          json.dumps({"node": util.node(), "pid": os.getpid(), "nonce": "x"}))
        d = {"session_id": uid(1), "cwd": self.proj}
        t = time.time()
        p = subprocess.run([sys.executable, "-I", ENTRY, "hook", "claude-code", "SessionStart"],
                           input=json.dumps(d).encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           env=dict(os.environ, CLAUDE_CODE_ENTRYPOINT="cli"))
        self.assertLess(time.time() - t, 2.5)
        self.assertEqual((p.returncode, p.stdout, p.stderr), (0, b"", b""))


if __name__ == "__main__":
    unittest.main()
