"""OpenCode 2 integration: a plugin file in OpenCode's global plugin folder (design 7).

OpenCode 2 runs plugins inside its background service (`opencode serve --service`), shared by all
windows, and has no command hooks. The plugin below forwards the events AgentHub needs to
`agenthub hook opencode <event>` (event JSON on stdin), the same entry point as the other harnesses.
Everything it relies on was verified with OpenCode 2.0.18 and a logging probe (see the design doc):

  session.hook("prompt")        sessionID; the prompt text can be changed (the model sees it)
  session.hook("context")       every model request; system parts can be added (not shown)
  tool.hook("execute.before")   sessionID and the shell command, just before
  shell.hook("create.before")   the shell's environment (no sessionID: matched by command)
  events                        session.execution.succeeded|failed|interrupted, permission.asked|
                                replied, session.deleted (all with data.sessionID)

Closing a window sends no event: the window's process is tracked instead (hooks.opencode_tui_pid).
"""
from __future__ import annotations

import json
import os

from . import hooks, publish

PLUGIN_FILE = "agenthub.js"
HEADER = "// AgentHub plugin for OpenCode 2: written by `agenthub hooks install opencode`; replaced on every install.\n"

PLUGIN = HEADER + r'''// It tells AgentHub (the local `agenthub` command) about this machine's OpenCode sessions: the first prompt registers
// a session, then turn ends, permission prompts and deletions change its state. It also gives the
// agent's shell OPENCODE_SESSION_ID, so `agenthub status` etc. know which session runs them. The plugin
// itself makes no network requests; `agenthub` publishes.
import { spawn } from "node:child_process";

const AGENTHUB = __AGENTHUB_ARGV__;
const PROMPT_MS = 3000; // the prompt waits for registration and hub messages at most this long
const EVENT_MS = 10000;
const BEAT_MS = 60000; // heartbeat at most once a minute per session
// Variables of other harnesses (OpenCode's service may have been started from inside one) and of the
// service's own terminal: wrong for the agent's shell and for the hook.
const FOREIGN = ["CLAUDECODE", "CLAUDE_CODE_SESSION_ID", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_PID", "CLAUDE_ENV_FILE",
  "CODEX_SESSION_ID", "CODEX_THREAD_ID", "CODEX_SANDBOX", "CODEX_SANDBOX_NETWORK_DISABLED", "AGENTHUB_AGENT"];
const SERVICE_ONLY = ["TMUX", "TMUX_PANE", "PBS_JOBID", "SLURM_JOB_ID"];

function hook(event, payload, ms) {
  return new Promise((resolve) => {
    let out = "";
    let finished = false;
    let timer = null;
    const finish = () => {
      if (finished) return;
      finished = true;
      if (timer) clearTimeout(timer);
      resolve(out);
    };
    const env = { ...process.env };
    for (const k of FOREIGN.concat(SERVICE_ONLY)) delete env[k];
    let child;
    try {
      child = spawn(AGENTHUB[0], AGENTHUB.slice(1).concat(["hook", "opencode", event]),
        { env, cwd: "/", stdio: ["pipe", "pipe", "ignore"] });
    } catch (e) {
      return finish();
    }
    timer = setTimeout(() => { try { child.kill("SIGKILL"); } catch (e) {} finish(); }, ms);
    child.stdout.on("data", (b) => { if (out.length < 65536) out += b; });
    child.on("error", finish);
    child.on("close", finish);
    child.stdin.on("error", () => {});
    child.stdin.end(JSON.stringify(payload));
  });
}

export default {
  id: "agenthub",
  setup: async (ctx) => {
    const dir = (ctx.location && ctx.location.directory) || process.cwd();
    const mine = new Map(); // sessionID -> { system, beat }: sessions this plugin instance registered
    const parentOf = new Map(); // subagent sessionID -> parent sessionID
    const chains = new Map(); // per-session queue: hook calls run in event order
    const pending = []; // shell commands about to start: { command, sid }
    const regs = [];
    let stopped = false;

    const send = (sid, event, extra, ms) => {
      const run = () => hook(event, Object.assign({ session_id: sid, cwd: dir }, extra || {}), ms || EVENT_MS);
      const p = (chains.get(sid) || Promise.resolve()).then(run, run);
      chains.set(sid, p.catch(() => ""));
      return p;
    };
    const owner = (sid) => (mine.has(sid) ? sid : mine.has(parentOf.get(sid)) ? parentOf.get(sid) : null);

    regs.push(await ctx.session.hook("prompt", async (i) => {
      const sid = i.sessionID;
      if (parentOf.has(sid)) return;
      if (!mine.has(sid)) {
        let info = null;
        try {
          const r = await ctx.session.get({ sessionID: sid });
          info = r && r.data ? r.data : r;
        } catch (e) {}
        if (info && info.parentID) { // a subagent's session: its parent is the agent
          parentOf.set(sid, info.parentID);
          return;
        }
        mine.set(sid, { system: "", beat: 0 });
      }
      let r = {};
      try { r = JSON.parse((await send(sid, "UserPromptSubmit", {}, PROMPT_MS)) || "{}"); } catch (e) {}
      const s = mine.get(sid);
      if (s && typeof r.system === "string" && r.system) s.system = r.system;
      if (typeof r.prompt === "string" && r.prompt.trim()) i.prompt.text = (i.prompt.text || "") + "\n\n" + r.prompt;
    }));

    regs.push(await ctx.session.hook("context", (i) => {
      const s = mine.get(i.sessionID) || mine.get(parentOf.get(i.sessionID));
      if (s && s.system && Array.isArray(i.system)) i.system.push({ type: "text", text: s.system });
    }));

    regs.push(await ctx.tool.hook("execute.before", (i) => {
      if (i.tool === "shell" && i.input && typeof i.input.command === "string") {
        pending.push({ command: i.input.command, sid: owner(i.sessionID) || parentOf.get(i.sessionID) || i.sessionID });
        if (pending.length > 50) pending.shift();
      }
    }));

    regs.push(await ctx.shell.hook("create.before", (i) => {
      if (!i.env) return;
      for (const k of FOREIGN) delete i.env[k];
      i.env.OPENCODE = "1";
      const n = pending.findIndex((p) => p.command === i.command);
      if (n >= 0) i.env.OPENCODE_SESSION_ID = pending.splice(n, 1)[0].sid;
      else delete i.env.OPENCODE_SESSION_ID; // a shell the user started (!): no agent session
    }));

    regs.push(await ctx.tool.hook("execute.after", (i) => {
      const sid = owner(i.sessionID);
      const s = sid && mine.get(sid);
      if (!s || Date.now() - s.beat < BEAT_MS) return;
      s.beat = Date.now();
      send(sid, "PostToolUse", { tool_name: String(i.tool || "") });
    }));

    (async () => {
      while (!stopped) {
        try {
          for await (const e of ctx.event.subscribe()) {
            if (stopped) return;
            const sid = e && e.data && e.data.sessionID;
            if (!sid) continue;
            switch (e.type) {
              case "session.execution.succeeded":
                if (mine.has(sid)) send(sid, "Stop");
                break;
              case "session.execution.failed":
                if (mine.has(sid)) send(sid, "StopFailure");
                break;
              case "session.execution.interrupted":
                if (mine.has(sid)) send(sid, "Stop", { reason: "interrupt" });
                break;
              case "permission.asked":
                if (owner(sid)) send(owner(sid), "PermissionRequest", { tool_name: String(e.data.action || "") });
                break;
              case "permission.replied":
                if (owner(sid)) send(owner(sid), "PermissionReplied", { reason: String(e.data.reply || "") });
                break;
              case "session.deleted":
                if (mine.has(sid)) {
                  send(sid, "SessionEnd", { reason: "deleted" });
                  mine.delete(sid);
                }
                break;
            }
          }
        } catch (e) {}
        if (!stopped) await new Promise((r) => setTimeout(r, 5000));
      }
    })();

    return async () => {
      stopped = true;
      for (const r of regs) {
        try { if (r && r.dispose) await r.dispose(); } catch (e) {}
      }
    };
  },
};
'''


def config_dir() -> str:
    """OpenCode's global config folder (`opencode debug paths`: ~/.config/opencode)."""
    base = os.environ.get("XDG_CONFIG_HOME") or os.path.join(os.path.expanduser("~"), ".config")
    return os.path.join(base, "opencode")


def plugin_path() -> str:
    return os.path.join(config_dir(), "plugins", PLUGIN_FILE)


def plugin_text() -> str:
    return PLUGIN.replace("__AGENTHUB_ARGV__", json.dumps(publish.self_argv()))


def install(dry_run: bool) -> str:
    """Write the plugin into OpenCode's global plugin folder (backing up a changed one)."""
    path = plugin_path()
    diff = hooks._write_with_backup(path, hooks._read_text(path), plugin_text(), dry_run)
    if diff and not dry_run:
        diff += ("\nOpenCode picks up the plugin by itself; if open windows do not, run `opencode service restart`."
                 "\nA session registers on its next prompt.\n")
    return diff
