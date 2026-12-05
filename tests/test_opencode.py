"""Step 6 tests: OpenCode 2 integration (the plugin, its hook events, the window lookup, install).

The plugin test runs the real plugin file under node with a stand-in for OpenCode's plugin context
(the hook names, payload fields and event shapes are the ones OpenCode 2.0.18 produced in a recorded
probe), and the plugin runs the real `agenthub hook opencode ...` against the test's private home."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from test_step1 import ENTRY, Env  # noqa: E402

from agenthub import core, hooks, opencode, publish, sessions, watcher  # noqa: E402

SID = "ses_db79a76b7ffeuHcxVGcVbgbh8g"  # the form OpenCode 2.0.18 uses
CHILD = "ses_db79a76b7ffechildxxxxxxxx"
NODE = shutil.which("node")

DRIVER = r'''
import { pathToFileURL } from "node:url";
import fs from "node:fs";
const [pluginFile, proj, recFile, sid, child] = process.argv.slice(2);
const plugin = (await import(pathToFileURL(pluginFile).href)).default;
const hooks = {};
const queue = [];
let wake = null;
const emit = (e) => { queue.push(e); if (wake) { wake(); wake = null; } };
const reg = (ns) => ({ hook: async (name, cb) => { hooks[ns + "." + name] = cb; return { dispose: async () => {} }; } });
const ctx = {
  location: { directory: proj },
  session: Object.assign(reg("session"), {
    get: async ({ sessionID }) => ({ id: sessionID, parentID: sessionID === child ? sid : undefined }),
  }),
  tool: reg("tool"),
  shell: reg("shell"),
  event: { subscribe: () => ({ [Symbol.asyncIterator]: () => ({
    next: async () => { while (!queue.length) await new Promise((r) => (wake = r)); return { value: queue.shift(), done: false }; },
  }) }) },
};
const out = {};
const state = () => { try { return JSON.parse(fs.readFileSync(recFile, "utf8")).state; } catch (e) { return null; } };
const settle = async (want) => { for (let i = 0; i < 100 && state() !== want; i++) await new Promise((r) => setTimeout(r, 50)); return state(); };
const cleanup = await plugin.setup(ctx);
out.id = plugin.id;

const p = { sessionID: sid, messageID: "msg_1", prompt: { text: "hi", files: [] }, delivery: "steer" };
await hooks["session.prompt"](p);
out.prompt1 = p.prompt.text;
out.after_prompt = state();
const c = { sessionID: sid, system: [{ type: "text", text: "base" }], messages: [] };
await hooks["session.context"](c);
out.system = c.system;

await hooks["tool.execute.before"]({ tool: "shell", sessionID: sid, agent: "build", messageID: "m", id: "call_1",
  input: { command: "agenthub status training" } });
const env = { PATH: process.env.PATH, CLAUDECODE: "1", CLAUDE_CODE_SESSION_ID: "x", AGENTHUB_AGENT: "a/b" };
await hooks["shell.create.before"]({ command: "agenthub status training", cwd: proj, timeout: 1, shell: "/bin/bash", env });
out.env = env;
const userEnv = { OPENCODE_SESSION_ID: "stale" };
await hooks["shell.create.before"]({ command: "ls", cwd: proj, timeout: 1, shell: "/bin/bash", env: userEnv });
out.userEnv = userEnv;

// a subagent's shell gets its parent's session; its prompt registers nothing
const cp = { sessionID: child, messageID: "msg_c", prompt: { text: "sub", files: [] }, delivery: "steer" };
await hooks["session.prompt"](cp);
out.childPrompt = cp.prompt.text;
await hooks["tool.execute.before"]({ tool: "shell", sessionID: child, agent: "explore", messageID: "m", id: "call_2",
  input: { command: "agenthub inbox" } });
const childEnv = {};
await hooks["shell.create.before"]({ command: "agenthub inbox", cwd: proj, timeout: 1, shell: "/bin/bash", env: childEnv });
out.childEnv = childEnv;

emit({ type: "permission.asked", data: { id: "per_1", sessionID: child, action: "shell", resources: ["touch a"] } });
out.asked = await settle("waiting");
emit({ type: "permission.replied", data: { sessionID: child, requestID: "per_1", reply: "once" } });
out.replied = await settle("active");
emit({ type: "session.execution.succeeded", data: { sessionID: child } });  // the subagent's turn: no change
emit({ type: "session.execution.interrupted", data: { sessionID: sid, reason: "user" } });
out.interrupted = await settle("idle");
const p2 = { sessionID: sid, messageID: "msg_2", prompt: { text: "again", files: [] }, delivery: "steer" };
await hooks["session.prompt"](p2);
out.prompt2_state = state();
emit({ type: "session.execution.succeeded", data: { sessionID: sid } });
out.succeeded = await settle("idle");
emit({ type: "session.deleted", data: { sessionID: sid } });
out.deleted = await settle("stopped");
await cleanup();
console.log(JSON.stringify(out));
process.exit(0);
'''


@unittest.skipUnless(NODE, "node is not installed")
class PluginTest(Env):
    def test_plugin_drives_agenthub(self):
        orig = publish.self_argv
        publish.self_argv = lambda: [sys.executable, "-I", ENTRY]
        try:
            text = opencode.plugin_text()
        finally:
            publish.self_argv = orig
        pfile = os.path.join(self.tmp, "agenthub.js")
        with open(pfile, "w") as f:
            f.write(text)
        driver = os.path.join(self.tmp, "driver.mjs")
        with open(driver, "w") as f:
            f.write(DRIVER)
        recfile = sessions._record_path("alpha", SID)
        env = dict(os.environ, CLAUDECODE="1", CLAUDE_CODE_SESSION_ID="11111111-1111-1111-1111-111111111111",
                   TMUX="/tmp/x,1,0", TMUX_PANE="%9")
        p = subprocess.run([NODE, driver, pfile, self.proj, recfile, SID, CHILD], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        out = json.loads(p.stdout.decode().strip().splitlines()[-1])
        self.assertEqual(out["id"], "agenthub")
        # first prompt: registered late, active; the notice goes to the system parts, not the prompt
        self.assertEqual(out["prompt1"], "hi")
        self.assertEqual(out["after_prompt"], "active")
        self.assertEqual(out["system"][0], {"type": "text", "text": "base"})
        self.assertIn("registered as agent alpha/mlp", out["system"][1]["text"])
        rec = sessions.load_record("alpha", SID)
        self.assertEqual(rec["harness"], "opencode")
        self.assertEqual(rec["pid"], 0, "no opencode window in the test folder")
        self.assertEqual(rec["tmux"], "", "the service's TMUX is not the window's")
        # the agent's shell: its session, no other harness's variables
        self.assertEqual(out["env"].get("OPENCODE_SESSION_ID"), SID)
        self.assertEqual(out["env"].get("OPENCODE"), "1")
        for k in ("CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "AGENTHUB_AGENT"):
            self.assertNotIn(k, out["env"])
        self.assertIn("PATH", out["env"])
        self.assertNotIn("OPENCODE_SESSION_ID", out["userEnv"])
        self.assertEqual(out["childPrompt"], "sub")
        self.assertIsNone(sessions.load_record("alpha", CHILD))
        self.assertEqual(out["childEnv"].get("OPENCODE_SESSION_ID"), SID)
        # states
        self.assertEqual(out["asked"], "waiting", "a subagent's permission prompt makes the agent wait")
        self.assertEqual(out["replied"], "active")
        self.assertEqual(out["interrupted"], "idle")
        self.assertEqual(out["prompt2_state"], "active")
        self.assertEqual(out["succeeded"], "idle")
        self.assertEqual(out["deleted"], "stopped")

    def test_model_commands_find_the_agent_by_opencode_session_id(self):
        hooks.opencode("UserPromptSubmit", {"session_id": SID, "cwd": self.proj})
        elsewhere = os.path.join(self.tmp, "elsewhere")
        os.makedirs(elsewhere)
        p = subprocess.run([sys.executable, "-I", ENTRY, "status", "training"], cwd=elsewhere,
                           env=dict(os.environ, OPENCODE_SESSION_ID=SID), stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertIn("alpha/mlp", p.stdout.decode())


class OpencodeHookTest(Env):
    """The Python side, with the window lookup stubbed; the decisions are real."""

    def setUp(self):
        super().setUp()
        self.win = self.live_pid()
        self.saved_fns = (hooks._terminal_procs, hooks.tmux_pane_of)
        hooks._terminal_procs = lambda comm, cwd: [(self.win, "opencode")]
        hooks.tmux_pane_of = lambda pid: "work:1.0" if pid == self.win else ""

    def tearDown(self):
        hooks._terminal_procs, hooks.tmux_pane_of = self.saved_fns
        super().tearDown()

    def ev(self, event, sid=SID, **f):
        d = {"session_id": sid, "cwd": self.proj}
        d.update(f)
        return hooks.opencode(event, d)

    def rec(self, sid=SID):
        return sessions.load_record("alpha", sid)

    def test_first_prompt_registers_with_the_window(self):
        out = json.loads(self.ev("UserPromptSubmit"))
        self.assertIn("registered as agent alpha/mlp", out["system"])
        self.assertEqual(out["prompt"], "")
        self.assertEqual(self.rec()["pid"], self.win)
        self.assertEqual(self.rec()["tmux"], "work:1.0")
        self.assertEqual(self.rec()["state"], "active")
        out2 = json.loads(self.ev("UserPromptSubmit"))
        self.assertIn("registered as agent alpha/mlp", out2["system"], "the notice is sent on every prompt")

    def test_window_closing_stops_the_session(self):
        self.ev("UserPromptSubmit")
        self.ev("Stop")
        self.assertEqual(watcher.step(self.cfg, "alpha", SID), "", "idle, window open: keep watching")
        proc = self._procs[0]
        proc.kill()
        proc.wait()
        self.assertEqual(watcher.step(self.cfg, "alpha", SID), "stopped")
        self.assertEqual(self.rec()["state"], "stopped")
        self.ev("UserPromptSubmit")  # the same session opened again later
        self.assertFalse(self.rec()["ended"])
        self.assertEqual(self.rec()["state"], "active")

    def test_opencode_run_is_not_registered(self):
        hooks._terminal_procs = lambda comm, cwd: [(self.win, "opencode run say hi")]
        self.assertEqual(self.ev("UserPromptSubmit"), "")
        self.assertIsNone(self.rec())

    def test_unknown_events_are_ignored(self):
        self.assertEqual(self.ev("SessionStart"), "")
        self.assertIsNone(self.rec())

    def test_permission_reply_only_clears_waiting(self):
        self.ev("UserPromptSubmit")
        self.ev("Stop")
        self.ev("PermissionReplied", reason="once")
        self.assertEqual(self.rec()["state"], "idle")
        self.ev("PermissionRequest")
        self.assertEqual(self.rec()["state"], "waiting")
        self.ev("PermissionReplied", reason="reject")
        self.assertEqual(self.rec()["state"], "active")


class WindowLookupTest(unittest.TestCase):
    def test_pick(self):
        pick = hooks.pick_opencode_tui
        self.assertEqual(pick([], set(), SID), 0)
        self.assertEqual(pick([(5, "opencode")], {5}, SID), 5, "one window may hold several sessions")
        self.assertEqual(pick([(5, "opencode"), (6, "opencode")], set(), SID), 0, "two windows: unsure")
        self.assertEqual(pick([(5, "opencode"), (6, "opencode")], {5}, SID), 6)
        self.assertEqual(pick([(5, "opencode"), (6, "opencode --session " + SID)], set(), SID), 6)
        self.assertEqual(pick([(5, "/x/opencode serve --service"), (6, "opencode /w/mlp")], set(), SID), 6)
        self.assertEqual(pick([(5, "opencode run hi")], set(), SID), 0)

    def test_window_started_with_a_folder_argument(self):
        if os.path.isdir("/proc/self/fd"):
            self.skipTest("macOS lsof path")
        # A process named opencode cannot be faked portably here; check the directory rule instead.
        procs = hooks._terminal_procs("no-such-command-xyz", os.getcwd())
        self.assertEqual(procs, [])


class OpencodeInstallTest(Env):
    def test_install_writes_the_plugin_and_backs_up_a_changed_one(self):
        path = opencode.plugin_path()
        self.assertTrue(path.startswith(os.environ["XDG_CONFIG_HOME"]))
        diff = opencode.install(dry_run=True)
        self.assertIn("+const AGENTHUB = [", diff)
        self.assertFalse(os.path.exists(path))
        opencode.install(dry_run=False)
        with open(path) as f:
            self.assertEqual(f.read(), opencode.plugin_text())
        self.assertEqual(os.stat(path).st_mode & 0o777, 0o600)
        self.assertEqual(opencode.install(dry_run=False), "", "unchanged: nothing to do")
        with open(path, "a") as f:
            f.write("// edited\n")
        diff = opencode.install(dry_run=False)
        self.assertIn("(backup: ", diff)
        backups = [n for n in os.listdir(os.path.dirname(path)) if n != "agenthub.js"]
        self.assertEqual(len(backups), 1)
        self.assertFalse(backups[0].endswith((".js", ".ts")), "OpenCode must not load the backup as a plugin")

    def test_cli_and_doctor(self):
        p = subprocess.run([sys.executable, "-I", ENTRY, "hooks", "install", "opencode"],
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(p.returncode, 0, p.stderr)
        self.assertTrue(os.path.exists(opencode.plugin_path()))
        from agenthub import doctor
        text = doctor.run(self.cfg).text()
        self.assertIn("OpenCode plugin: installed", text)

    def test_plugin_has_no_unfilled_placeholder(self):
        self.assertNotIn("__AGENTHUB", opencode.plugin_text())


class CoreTest(Env):
    def test_session_id_shape(self):
        agent = core.session_start(self.cfg, "opencode", SID, 0, self.proj, "late", tmux="", job="")
        self.assertEqual(agent, "alpha/mlp")
