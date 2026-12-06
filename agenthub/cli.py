"""Command line. Model commands print the resolved agent name in every output (design 6.2)."""
from __future__ import annotations

import argparse
import os
import sys
import time

from . import __version__, config, core, publish, render, sessions, util
from .lock import Lock

MODEL_HELP = """model commands:
  status "one line"     record a milestone
  ask "question" [--wait]   ask the human; --wait waits up to 9 minutes
  wait <#>              keep waiting for an answer
  tell <agent|all> "message"
  reply <#> "message" [--close]
  read <#>              show a full thread
  save <file>           keep a small artifact in my folder
  done "one line"       the task is finished
human commands:
  ls [-a] [-r]          what runs where (-a: also stopped/done, -r: resume commands)
  resume <code|agent>   print the command that gets back to an agent
  inbox [--agent A] [--peek]
  doctor                check this machine
  setup-remote <alias>  set up another machine over ssh      (refuses inside an agent session)
  upgrade [-y] [--remote A | --all]
                        update the installed copy here, on A, or here and on every known host
                                                              (refuses inside an agent session)
  remotes [--check] [--remove A]  machines set up from here, with their versions
  rotate                replace the token everywhere          (refuses inside an agent session)
  hooks install claude-code|codex|opencode [--dry-run]
internal:
  hook, watch, publish, session-start, session-end, git-credential
"""


def _cfg():
    return config.load()


def _say(agent: str, msg: str) -> None:
    print("[agenthub %s] %s" % (agent, msg))


def cmd_status(a):
    agent = core.status(_cfg(), " ".join(a.text))
    _say(agent, "status recorded")


def cmd_done(a):
    agent = core.done(_cfg(), " ".join(a.text))
    _say(agent, "marked done")


def cmd_save(a):
    agent, name, note = core.save(_cfg(), a.file, a.name)
    _say(agent, "saved artifacts/%s (%s)" % (name, note))


def cmd_publish(a):
    cfg = _cfg()
    host = config.host_name(cfg)
    r = publish.publish(cfg, host, wait=a.wait)
    if not a.quiet:
        print("publish: %s (%d operations still queued)" % (r, len(publish.pending(host))))
    return 0 if r in ("ok", "empty", "busy") else 1


def cmd_session_start(a):
    agent = core.session_start(_cfg(), a.harness, a.session_id, a.pid or os.getppid(), a.cwd or os.getcwd(),
                               a.source)
    print(agent)


def cmd_session_end(a):
    agent = core.session_end(_cfg(), a.session_id)
    print(agent or "")


def _fresh_agents(cfg: dict) -> tuple:
    """Sync the clone (best effort) and read it. Returns (host, agents, n_ignored, note)."""
    host = config.host_name(cfg)
    note = ""
    lock = Lock(os.path.join(config.state_dir(host), "publish.lock"), remote_stale=600)
    if lock.acquire(timeout=15):
        try:
            publish.ensure_clone(cfg, host)
            publish.sync_to_remote(host)
        except publish.PublishError as e:
            note = "could not reach the data repo; showing the last copy: %s" % str(e)[:120]
        finally:
            lock.release()
    else:
        note = "a publish is in progress; showing the last copy"
    # A hook that ran while we held the lock did not start a publisher (it saw the lock held);
    # start one now so its operations are not left waiting for the next event.
    core.sweep_dead(cfg, host)
    if publish.pending(host):
        publish.spawn_publisher(host)
    agents, ignored = render.load_agents(publish.clone_dir(host))
    return host, agents, ignored, note


def cmd_ls(a):
    from . import term
    host, agents, ignored, note = _fresh_agents(_cfg())
    now = time.time()
    groups, hidden = render.grouped(agents, now)
    shown = [k for k, _ in render.GROUPS] if a.all else ["needs", "working", "idle"]
    st = term.Style()
    for line in term.ls_lines(groups, shown, now, st, resume=a.resume):
        print(line)
    notes = []
    if not a.all:
        rest = len(groups["stopped"]) + len(groups["done"]) + hidden
        if rest:
            notes.append("%d stopped/done hidden (ls --all)" % rest)
    elif hidden:
        notes.append("%d older than %d days hidden" % (hidden, render.KEEP_DAYS))
    if not a.resume:
        notes.append("resume commands: ls -r, or resume <code>")
    if ignored:
        notes.append("%d invalid status files ignored" % ignored)
    queued = len(publish.pending(host))
    if queued:
        notes.append("%d local operations not yet published" % queued)
    if note:
        notes.append(note)
    if notes:
        print()
        print(st(" · ".join(notes), "2"))


def cmd_resume(a):
    from . import term
    _, agents, _, note = _fresh_agents(_cfg())
    ag, names = term.find_agent(agents, a.agent)
    if not ag:
        if names:
            raise core.CommandError("%r matches several agents: %s" % (a.agent, ", ".join(names)))
        raise core.CommandError("no agent matches %r (see `agenthub ls --all`)" % a.agent)
    cmd = render.resume_command(ag)
    if not cmd:
        raise core.CommandError("%s has no resume command (no session id recorded)" % ag["agent"])
    if note:
        print("(%s)" % note, file=sys.stderr)
    print(cmd)


def cmd_git_credential(a):
    """git credential helper: answer only `get` for https://github.com, never fail."""
    try:
        attrs = {}
        for line in sys.stdin:
            line = line.rstrip("\n")
            if not line:
                break
            if "=" in line:
                k, v = line.split("=", 1)
                attrs[k] = v
        if a.action != "get" or attrs.get("protocol") != "https" or attrs.get("host") != "github.com":
            return 0
        cfg = config.load()
        tok = cfg.get("token", "")
        if tok:
            sys.stdout.write("username=%s\npassword=%s\n\n" % (cfg.get("bot_user", "keceli-agents"), tok))
    except Exception:
        pass
    return 0


def cmd_ask(a):
    from . import issues
    cfg = _cfg()
    agent, rec, issue = issues.ask(cfg, " ".join(a.text))
    _say(agent, "asked the human: #%d %s" % (issue["number"], issue.get("html_url", "")))
    sys.stdout.flush()
    if a.wait:
        return issues.wait(cfg, issue["number"], agent, rec)


def cmd_wait(a):
    from . import issues
    cfg = _cfg()
    agent, rec = sessions.resolve(cfg)
    _say(agent, "waiting for an answer on #%d (up to %d min)" % (a.number, issues.ASK_WAIT_MAX // 60))
    sys.stdout.flush()
    return issues.wait(cfg, a.number, agent, rec)


def cmd_tell(a):
    from . import issues
    agent, issue = issues.tell(_cfg(), a.target, " ".join(a.text))
    _say(agent, "told %s: #%d" % (a.target, issue["number"]))


def cmd_reply(a):
    from . import issues
    agent, _ = issues.reply(_cfg(), a.number, " ".join(a.text), a.close)
    _say(agent, "replied on #%d%s" % (a.number, " and closed it" if a.close else ""))


def cmd_read(a):
    from . import issues
    print(issues.read(_cfg(), a.number))


def cmd_inbox(a):
    from . import issues
    agent, items, r = issues.inbox(_cfg(), a.agent, a.peek)
    _say(agent, "%d new item%s%s" % (len(items), "" if len(items) == 1 else "s",
                                    "" if r in ("ok", "recent") else " (refresh: %s)" % r))
    for it in items:
        print(issues.format_item(it))
    if items:
        print(issues.TRUST_NOTE)


def cmd_refresh(a):
    from . import issues
    cfg = _cfg()
    r = issues.refresh(cfg, config.host_name(cfg), force=not a.quiet)
    if not a.quiet:
        print("refresh: %s" % r)


def cmd_doctor(a):
    from . import doctor
    r = doctor.run(_cfg())
    print(r.text())
    return 1 if r.failed else 0


def cmd_setup_remote(a):
    from . import remote
    opts = {}
    if a.redact_cwd:
        opts["redact_cwd"] = "on"
    if a.no_artifacts:
        opts["artifacts"] = "off"
    if a.no_excerpts:
        opts["excerpts"] = "off"
    return remote.setup_remote(_cfg(), a.alias, a.host, opts, a.yes)


def cmd_upgrade(a):
    from . import remote
    if a.all:
        if a.remote:
            raise remote.RemoteError("use either --all or --remote ALIAS")
        return remote.upgrade_all(_cfg(), a.source, not a.no_pull, a.yes)
    return remote.upgrade(_cfg(), a.remote, a.source, not a.no_pull, a.yes)


def cmd_remotes(a):
    from . import remote
    return remote.remotes(_cfg(), a.remove, a.check)


def cmd_rotate(a):
    from . import remote
    return remote.rotate(_cfg(), a.token_stdin, a.expires)


def cmd_config_merge(a):
    from . import remote
    return remote.config_merge(_cfg())


def cmd_watch(a):
    from . import watcher
    return watcher.run(a.session_id)


def cmd_hook(a):
    from . import hooks
    return hooks.run(a.harness, a.event)


def cmd_hooks_install(a):
    from . import hooks
    if a.harness == "opencode":
        from . import opencode
        diff = opencode.install(dry_run=a.dry_run)
    else:
        diff = hooks.install_claude(dry_run=a.dry_run) if a.harness == "claude-code" else hooks.install_codex(dry_run=a.dry_run)
    print(diff or "(no change)")
    if a.dry_run:
        print("(dry run: nothing written)")


def cmd_version(a):
    here = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    info = util.read_json(os.path.join(here, "INSTALLED.json"), {}) or {}
    print("agenthub %s %s%s" % (__version__, info.get("commit", "(not installed)"),
                               " (dirty: uncommitted changes)" if info.get("dirty") else ""))
    print("python %s" % sys.executable)


def build_parser():
    p = argparse.ArgumentParser(prog="agenthub", epilog=MODEL_HELP,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd")

    s = sub.add_parser("status", help="record a milestone")
    s.add_argument("text", nargs="+")
    s.set_defaults(fn=cmd_status)
    s = sub.add_parser("done", help="the task is finished")
    s.add_argument("text", nargs="+")
    s.set_defaults(fn=cmd_done)
    s = sub.add_parser("save", help="keep a small artifact")
    s.add_argument("file")
    s.add_argument("--name")
    s.set_defaults(fn=cmd_save)
    s = sub.add_parser("ask", help="ask the human (opens an issue assigned to them)")
    s.add_argument("text", nargs="+")
    s.add_argument("--wait", action="store_true", help="wait up to 9 minutes for the answer")
    s.set_defaults(fn=cmd_ask)
    s = sub.add_parser("wait", help="keep waiting for an answer on an issue")
    s.add_argument("number", type=int)
    s.set_defaults(fn=cmd_wait)
    s = sub.add_parser("tell", help="tell another agent (or all) something")
    s.add_argument("target")
    s.add_argument("text", nargs="+")
    s.set_defaults(fn=cmd_tell)
    s = sub.add_parser("reply", help="answer in a thread")
    s.add_argument("number", type=int)
    s.add_argument("text", nargs="+")
    s.add_argument("--close", action="store_true")
    s.set_defaults(fn=cmd_reply)
    s = sub.add_parser("read", help="show a full thread")
    s.add_argument("number", type=int)
    s.set_defaults(fn=cmd_read)
    s = sub.add_parser("inbox", help="show new messages")
    s.add_argument("--agent", help="whose inbox (default: this session's agent)")
    s.add_argument("--peek", action="store_true", help="do not mark items as delivered")
    s.set_defaults(fn=cmd_inbox)
    s = sub.add_parser("doctor", help="check this machine's setup")
    s.set_defaults(fn=cmd_doctor)
    s = sub.add_parser("setup-remote", help="(human) set up another machine over ssh")
    s.add_argument("alias", help="ssh alias of the machine")
    s.add_argument("--host", help="host name for agents there (default: the alias)")
    s.add_argument("--redact-cwd", action="store_true", help="publish only project names, not paths")
    s.add_argument("--no-artifacts", action="store_true")
    s.add_argument("--no-excerpts", action="store_true", help="inbox shows titles only")
    s.add_argument("-y", "--yes", action="store_true", help="do not ask; use the options given (defaults: publish everything)")
    s.set_defaults(fn=cmd_setup_remote)
    s = sub.add_parser("upgrade", help="(human) update the installed copy here, or on --remote ALIAS")
    s.add_argument("--remote", metavar="ALIAS")
    s.add_argument("--all", action="store_true", help="this machine, then every known host (see `agenthub remotes`)")
    s.add_argument("--from", dest="source", metavar="PATH", help="AgentHub-Core checkout (default: where it was installed from)")
    s.add_argument("--no-pull", action="store_true", help="do not git pull the checkout first")
    s.add_argument("-y", "--yes", action="store_true", help="apply hook changes without asking (they are still shown)")
    s.set_defaults(fn=cmd_upgrade)
    s = sub.add_parser("remotes", help="list the machines set up from here (known hosts)")
    s.add_argument("--remove", metavar="ALIAS", help="take a machine off the list (changes nothing on it)")
    s.add_argument("--check", action="store_true", help="ask each machine over ssh which commit it runs")
    s.set_defaults(fn=cmd_remotes)
    s = sub.add_parser("rotate", help="(human) replace the token here and on every known host")
    s.add_argument("--token-stdin", action="store_true", help="read the new token from stdin")
    s.add_argument("--expires", help="YYYY-MM-DD or never")
    s.set_defaults(fn=cmd_rotate)
    s = sub.add_parser("config-merge", help="(internal, human) merge a config sent by rotate")
    s.set_defaults(fn=cmd_config_merge)
    s = sub.add_parser("refresh", help="(internal) refresh the issue cache and inboxes")
    s.add_argument("--quiet", action="store_true")
    s.set_defaults(fn=cmd_refresh)
    s = sub.add_parser("ls", help="what runs where")
    s.add_argument("-a", "--all", action="store_true", help="also stopped and done agents")
    s.add_argument("-r", "--resume", action="store_true", help="show each agent's resume command")
    s.set_defaults(fn=cmd_ls)
    s = sub.add_parser("resume", help="print the command that gets back to an agent")
    s.add_argument("agent", help="code from ls, full name (host/project), or a unique part of the name")
    s.set_defaults(fn=cmd_resume)

    s = sub.add_parser("publish", help="(internal) publish queued operations")
    s.add_argument("--quiet", action="store_true")
    s.add_argument("--wait", type=float, default=0.0)
    s.set_defaults(fn=cmd_publish)
    s = sub.add_parser("session-start", help="(internal) register a session")
    s.add_argument("--harness", required=True)
    s.add_argument("--session-id", required=True)
    s.add_argument("--pid", type=int)
    s.add_argument("--cwd")
    s.add_argument("--source", default="startup")
    s.set_defaults(fn=cmd_session_start)
    s = sub.add_parser("session-end", help="(internal) end a session")
    s.add_argument("--session-id", required=True)
    s.set_defaults(fn=cmd_session_end)
    s = sub.add_parser("git-credential", help="(internal) git credential helper")
    s.add_argument("action")
    s.set_defaults(fn=cmd_git_credential)
    s = sub.add_parser("hook", help="(internal) harness hook; event JSON on stdin")
    s.add_argument("harness")
    s.add_argument("event")
    s.set_defaults(fn=cmd_hook)
    s = sub.add_parser("watch", help="(internal) turn watcher for one session")
    s.add_argument("session_id")
    s.set_defaults(fn=cmd_watch)
    s = sub.add_parser("hooks", help="install harness hooks")
    s.add_argument("action", choices=["install"])
    s.add_argument("harness", choices=["claude-code", "codex", "opencode"])
    s.add_argument("--dry-run", action="store_true")
    s.set_defaults(fn=cmd_hooks_install)
    s = sub.add_parser("version")
    s.set_defaults(fn=cmd_version)
    return p


CODEX_SANDBOX_MSG = (
    "agenthub: blocked by the Codex sandbox (%s).\n"
    "Run agenthub as a command of its own, starting with `agenthub` (not after cd, &&, ;, | or a path), so\n"
    "the AgentHub rule in ~/.codex/rules lets it run outside the sandbox. If it still fails, the rules are not\n"
    "installed: ask the user to run `agenthub hooks install codex` and restart Codex.\n")


def main(argv=None) -> int:
    p = build_parser()
    a = p.parse_args(argv)
    if not getattr(a, "fn", None):
        p.print_help()
        return 0
    try:
        r = a.fn(a)
        return r or 0
    except (config.ConfigError, sessions.IdentityError, core.CommandError, publish.PublishError) as e:
        sys.stderr.write("agenthub: %s\n" % e)
        return 1
    except Exception as e:
        from . import github, issues, remote
        if os.environ.get("CODEX_SANDBOX") and isinstance(e, OSError):
            sys.stderr.write(CODEX_SANDBOX_MSG % e)
            return 1
        if not isinstance(e, (github.APIError, issues.IssueError, util.HumanOnly, remote.RemoteError)):
            raise
        sys.stderr.write("agenthub: %s\n" % e)
        return 1
