"""Step 4 tests: human-only commands, allow rules, doctor, setup-remote, upgrade, rotate.

setup-remote/upgrade/rotate go through a fake `ssh` that runs the remote command locally with
a separate HOME per alias, and logs its argv (to prove the token is never on a command line)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from fakegithub import FakeGitHub  # noqa: E402
from test_step1 import ENTRY, ROOT, Env  # noqa: E402

from agenthub import config, doctor, hooks, util  # noqa: E402

FAKE_SSH = r'''#!/bin/sh
printf 'CALL %s\n' "$*" >> "$FAKE_SSH_LOG"
while [ $# -gt 0 ]; do case "$1" in -T) shift;; -o) shift 2;; *) break;; esac; done
alias=$1; shift
mkdir -p "$FAKE_REMOTE_ROOT/$alias"
exec env -u XDG_CONFIG_HOME -u XDG_STATE_HOME -u XDG_DATA_HOME -u AGENTHUB_HOST -u AGENTHUB_NO_SPAWN \
    HOME="$FAKE_REMOTE_ROOT/$alias" PATH="$FAKE_REMOTE_ROOT/$alias/.local/bin:$FAKE_SSH_PATH" sh -c "$*"
'''


def read_cfg(home):
    return config.load(os.path.join(home, ".config", "agenthub", "config"))


class HumanOnlyTest(Env):
    def run_cli(self, *args, env=None, stdin=b""):
        e = dict(os.environ, **(env or {}))
        return subprocess.run([sys.executable, "-I", ENTRY] + list(args), env=e, input=stdin,
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_human_commands_refuse_inside_an_agent_session(self):
        for marker in ({"CLAUDECODE": "1"}, {"CLAUDE_CODE_SESSION_ID": "x"}, {"AGENTHUB_AGENT": "alpha/mlp"}):
            for args in (["setup-remote", "lab1", "--yes"], ["upgrade", "--no-pull"], ["upgrade", "--remote", "lab1"],
                         ["rotate", "--token-stdin", "--expires", "never"], ["config-merge"]):
                p = self.run_cli(*args, env=marker, stdin=b"tok\n")
                self.assertEqual(p.returncode, 1, (marker, args))
                self.assertIn(b"is for the human", p.stderr, (marker, args))
        self.assertEqual(read_cfg(os.environ["HOME"]).get("token"), "dummy", "nothing changed")

    def test_installer_refuses_inside_an_agent_session(self):
        p = subprocess.run([os.path.join(ROOT, "install"), "--no-prompt", "--host", "lab"],
                           env=dict(os.environ, CLAUDECODE="1"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(b"is for the human", p.stderr)
        self.assertFalse(os.path.exists(os.path.join(os.environ["HOME"], ".local", "bin", "agenthub")))

    def test_agent_commands_still_work_inside_an_agent_session(self):
        p = self.run_cli("doctor", env={"CLAUDECODE": "1"})
        self.assertNotIn(b"is for the human", p.stderr + p.stdout)


class AllowRulesTest(unittest.TestCase):
    def test_only_agent_commands_are_allowed(self):
        user = {"permissions": {"allow": ["Bash(git log *)"], "deny": ["Bash(rm *)"]}}
        out = hooks.merge_claude_settings(user, "/w/agenthub")
        allow = out["permissions"]["allow"]
        self.assertEqual(allow[0], "Bash(git log *)")
        self.assertEqual(out["permissions"]["deny"], ["Bash(rm *)"])
        self.assertEqual(sorted(a for a in allow if "agenthub" in a), sorted(
            "Bash(agenthub %s *)" % c for c in ("status", "ask", "tell", "reply", "read", "save", "done", "wait", "inbox")))
        for bad in ("setup-remote", "upgrade", "rotate", "install", "config-merge", "hooks", "Bash(agenthub *)"):
            self.assertFalse(any(bad in a for a in allow), bad)
        self.assertEqual(hooks.merge_claude_settings(out, "/w/agenthub"), out, "idempotent")


class RemoteEnv(Env):
    def setUp(self):
        super().setUp()
        self.gh = FakeGitHub()
        self.cfg.update({"api_url": self.gh.url, "github_repo": "o/r"})
        config.save(self.cfg)
        self.cfg = config.load()
        bindir = os.path.join(self.tmp, "fakebin")
        os.makedirs(bindir)
        ssh = os.path.join(bindir, "ssh")
        with open(ssh, "w") as f:
            f.write(FAKE_SSH)
        os.chmod(ssh, 0o755)
        self.remote_root = os.path.join(self.tmp, "remotes")
        self.ssh_log = os.path.join(self.tmp, "ssh.log")
        os.environ.update({"AGENTHUB_SSH": ssh, "FAKE_SSH_LOG": self.ssh_log, "FAKE_REMOTE_ROOT": self.remote_root,
                           "FAKE_SSH_PATH": os.pathsep.join(d for d in os.environ["PATH"].split(os.pathsep)
                                                            if not d.rstrip("/").endswith("/.local/bin"))})

    def tearDown(self):
        self.gh.close()
        super().tearDown()

    def cli(self, *args, stdin=b""):
        return subprocess.run([sys.executable, "-I", ENTRY] + list(args), input=stdin, env=dict(os.environ),
                              stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)

    def rhome(self, alias):
        return os.path.join(self.remote_root, alias)

    def ssh_calls(self):
        try:
            return [l for l in open(self.ssh_log).read().splitlines() if l.startswith("CALL ")]
        except OSError:
            return []


class SetupRemoteTest(RemoteEnv):
    def test_setup_remote_installs_everything_over_one_connection(self):
        os.makedirs(os.path.join(self.rhome("lab1"), ".claude"))  # Claude Code present there
        p = self.cli("setup-remote", "lab1", "--yes", "--redact-cwd")
        out = p.stdout.decode()
        self.assertEqual(p.returncode, 0, out)
        self.assertEqual(len(self.ssh_calls()), 1, "one ssh connection")
        self.assertNotIn("dummy", open(self.ssh_log).read(), "token never on a command line")
        rc = read_cfg(self.rhome("lab1"))
        self.assertEqual(rc["token"], "dummy")
        self.assertEqual(rc["host." + config.machine_key()], "lab1")
        self.assertEqual(rc["alias.lab1"], "lab1")
        self.assertEqual(rc["redact_cwd.lab1"], "on")
        self.assertNotIn("alias.alpha", rc, "this machine's own entries are not sent")
        cp = os.path.join(self.rhome("lab1"), ".config", "agenthub", "config")
        self.assertEqual(os.stat(cp).st_mode & 0o777, 0o600)
        self.assertEqual(os.stat(os.path.dirname(cp)).st_mode & 0o777, 0o700)
        self.assertTrue(os.access(os.path.join(self.rhome("lab1"), ".local", "bin", "agenthub"), os.X_OK))
        self.assertTrue(os.path.isdir(os.path.join(self.rhome("lab1"), ".local", "state", "agenthub", "lab1", "clone", ".git")))
        st = json.load(open(os.path.join(self.rhome("lab1"), ".claude", "settings.json")))
        self.assertIn("SessionStart", st["hooks"])
        self.assertIn("Bash(agenthub ask *)", st["permissions"]["allow"])
        share = os.path.join(self.rhome("lab1"), ".local", "share", "agenthub")
        self.assertFalse([d for d in os.listdir(share) if d.startswith("incoming")], "temp dir removed")
        self.assertIn("doctor:", out)
        self.assertEqual(config.load()["known_hosts"], "lab1")
        # Safe to re-run.
        self.assertEqual(self.cli("setup-remote", "lab1", "--yes").returncode, 0)
        self.assertEqual(config.load()["known_hosts"], "lab1")

    def test_setup_remote_questions(self):
        # Enter = yes (allow) for paths and excerpts, "n" for saved files, then confirm.
        p = self.cli("setup-remote", "lab1", stdin=b"\nn\n\n\n")
        out = p.stdout.decode()
        self.assertEqual(p.returncode, 0, out)
        self.assertIn("What may agents on lab1 share with", out)
        self.assertIn("directory paths  full paths", out)
        self.assertIn("file uploads     refused", out)
        self.assertIn("inbox previews   shown", out)
        rc = read_cfg(self.rhome("lab1"))
        self.assertEqual(rc["artifacts.lab1"], "off")
        self.assertNotIn("redact_cwd.lab1", rc)
        self.assertNotIn("excerpts.lab1", rc)
        # An option given on the command line is not asked again; "n" at the end cancels.
        p = self.cli("setup-remote", "lab2", "--redact-cwd", stdin=b"\n\nn\n")
        out = p.stdout.decode()
        self.assertEqual(p.returncode, 1, out)
        self.assertNotIn("Share full directory paths", out)
        self.assertIn("directory paths  project names only", out)
        self.assertIn("cancelled", out)
        self.assertEqual(len(self.ssh_calls()), 1, "nothing sent to lab2")

    def test_setup_remote_keeps_other_machines_in_a_shared_home(self):
        cp = os.path.join(self.rhome("lab2"), ".config", "agenthub", "config")
        os.makedirs(os.path.dirname(cp))
        with open(cp, "w") as f:
            f.write("host.othermachine = sophia\nalias.sophia = sophia\ntoken = old\n")
        self.assertEqual(self.cli("setup-remote", "lab2", "--yes").returncode, 0)
        rc = read_cfg(self.rhome("lab2"))
        self.assertEqual(rc["host.othermachine"], "sophia")
        self.assertEqual(rc["token"], "dummy")

    def test_bad_alias_refused(self):
        p = self.cli("setup-remote", "-oProxyCommand=evil", "--yes")
        self.assertNotEqual(p.returncode, 0)
        self.assertEqual(self.ssh_calls(), [])


class UpgradeRotateTest(RemoteEnv):
    def setUp(self):
        super().setUp()
        self.assertEqual(self.cli("setup-remote", "lab1", "--yes").returncode, 0)
        open(self.ssh_log, "w").close()

    def test_upgrade_remote_sends_the_code_and_keeps_the_config(self):
        before = read_cfg(self.rhome("lab1"))
        p = self.cli("upgrade", "--remote", "lab1")
        self.assertEqual(p.returncode, 0, p.stdout.decode())
        self.assertEqual(len(self.ssh_calls()), 1)
        self.assertEqual(read_cfg(self.rhome("lab1")), before)

    def test_rotate_checks_the_token_then_updates_every_host(self):
        self.gh.token = "newtoken"
        p = self.cli("rotate", "--token-stdin", "--expires", "never", stdin=b"wrongtoken\n")
        self.assertNotEqual(p.returncode, 0)
        self.assertIn(b"does not work", p.stdout)
        self.assertEqual(config.load()["token"], "dummy", "nothing changed")
        p = self.cli("rotate", "--token-stdin", "--expires", "never", stdin=b"newtoken\n")
        self.assertEqual(p.returncode, 0, p.stdout.decode())
        self.assertEqual(config.load()["token"], "newtoken")
        rc = read_cfg(self.rhome("lab1"))
        self.assertEqual(rc["token"], "newtoken")
        self.assertEqual(rc["host." + config.machine_key()], "lab1", "remote's own entries kept")
        self.assertNotIn("newtoken", open(self.ssh_log).read())


class UpgradeAllTest(RemoteEnv):
    def test_upgrade_all_and_remotes(self):
        env = dict(os.environ)
        env.pop("AGENTHUB_HOST")
        env["PATH"] = os.path.join(os.environ["HOME"], ".local", "bin") + os.pathsep + env["PATH"]
        p = subprocess.run([os.path.join(ROOT, "install"), "--no-prompt", "--no-hooks"], env=env,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(p.returncode, 0, p.stdout.decode())
        self.assertIn("No known hosts", self.cli("remotes").stdout.decode())
        self.assertEqual(self.cli("setup-remote", "lab1", "-y").returncode, 0)
        cfg = config.load()
        cfg["known_hosts"] += ",ghost"  # listed but never set up: its upgrade fails
        config.save(cfg)
        out = self.cli("remotes").stdout.decode()
        self.assertRegex(out, r"\n  lab1 .*\n  ghost ")
        calls = len(self.ssh_calls())
        wrapper = os.path.join(os.environ["HOME"], ".local", "bin", "agenthub")
        p = subprocess.run([wrapper, "upgrade", "--all", "--no-pull"], env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
        out = p.stdout.decode()
        self.assertEqual(p.returncode, 1, out)
        self.assertIn("  this machine     upgraded", out)
        self.assertIn("  lab1             upgraded", out)
        self.assertIn("  ghost            FAILED", out)
        self.assertEqual(len(self.ssh_calls()), calls + 2, "one connection per known host")
        # remotes: the commit last sent (recorded, no ssh) and, with --check, what each machine runs.
        commit = util.read_json(os.path.join(config.data_dir(), sorted(
            d for d in os.listdir(config.data_dir()) if d.startswith("0."))[-1], "INSTALLED.json"))["commit"][:12]
        p = subprocess.run([wrapper, "remotes"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = p.stdout.decode()
        self.assertIn("This machine runs %s" % commit, out)
        self.assertRegex(out, r"\n  lab1   %s(-dirty)? \d{4}-\d\d-\d\d" % commit)
        self.assertRegex(out, r"\n  ghost  -\n")
        calls = len(self.ssh_calls())
        p = subprocess.run([wrapper, "remotes", "--check"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        out = p.stdout.decode()
        self.assertEqual(p.returncode, 1, out)
        self.assertRegex(out, r"lab1 .* %s" % commit)
        self.assertRegex(out, r"ghost .* unreachable")
        self.assertEqual(len(self.ssh_calls()), calls + 2)
        p = self.cli("remotes", "--remove", "ghost")
        self.assertEqual(p.returncode, 0, p.stdout.decode())
        self.assertEqual(config.load()["known_hosts"], "lab1")
        self.assertNotEqual(self.cli("remotes", "--remove", "ghost").returncode, 0)
        self.assertNotEqual(self.cli("upgrade", "--all", "--remote", "lab1").returncode, 0)


class LocalUpgradeTest(Env):
    def test_upgrade_reinstalls_from_source_and_prunes_old_copies(self):
        env = dict(os.environ)
        env.pop("AGENTHUB_HOST")
        env["PATH"] = os.path.join(os.environ["HOME"], ".local", "bin") + os.pathsep + env["PATH"]
        p = subprocess.run([os.path.join(ROOT, "install"), "--no-prompt", "--host", "lab", "--data-repo", self.remote,
                            "--no-hooks"], env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
        self.assertEqual(p.returncode, 0, p.stdout.decode())
        root = config.data_dir()
        for k, name in enumerate(("0.0.1-aaaa", "0.0.2-bbbb", "0.0.3-cccc", "0.0.4-dddd")):
            os.makedirs(os.path.join(root, name))
            t = time.time() - 1000 + k
            os.utime(os.path.join(root, name), (t, t))
        wrapper = os.path.join(os.environ["HOME"], ".local", "bin", "agenthub")
        p = subprocess.run([wrapper, "upgrade", "--no-pull"], env=env, stdin=subprocess.DEVNULL,
                           stdout=subprocess.PIPE, stderr=subprocess.STDOUT, timeout=300)
        self.assertEqual(p.returncode, 0, p.stdout.decode())
        left = sorted(os.listdir(root))
        self.assertEqual(len(left), 3, left)
        self.assertIn("0.0.4-dddd", left)
        self.assertTrue(any(d.startswith("0.1.0-") for d in left))


class DoctorTest(RemoteEnv):
    def lines(self, cfg=None):
        return doctor.run(cfg or config.load()).lines

    def test_doctor_on_a_set_up_remote_has_no_failures(self):
        self.assertEqual(self.cli("setup-remote", "lab1", "--yes").returncode, 0)
        p = subprocess.run(["sh", "-c", '"$HOME/.local/bin/agenthub" doctor'], stdout=subprocess.PIPE,
                           stderr=subprocess.STDOUT,
                           env={k: v for k, v in dict(os.environ, HOME=self.rhome("lab1"),
                                                      PATH=os.path.join(self.rhome("lab1"), ".local", "bin") + ":" + os.environ["PATH"]).items()
                                if k not in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "XDG_DATA_HOME", "AGENTHUB_HOST")})
        out = p.stdout.decode()
        self.assertEqual(p.returncode, 0, out)
        self.assertNotIn("FAIL", out)
        self.assertIn("token not in the clone's .git/config", out)
        self.assertIn("host name lab1, ssh alias lab1", out)

    def test_doctor_reports_bad_token_and_permissions(self):
        self.gh.token = "something-else"
        os.chmod(config.config_path(), 0o644)
        text = "\n".join("%s %s" % l for l in self.lines())
        self.assertIn("FAIL GitHub API: 401", text)
        self.assertIn("FAIL config", text)

    def test_doctor_warns_when_agents_could_post_as_the_human(self):
        fake_gh = os.path.join(self.tmp, "fakebin", "gh")
        with open(fake_gh, "w") as f:
            f.write("#!/bin/sh\necho 'github.com'\necho '  ✓ Logged in to github.com account keceli (keyring)'\n")
        os.chmod(fake_gh, 0o755)
        os.environ["PATH"] = os.path.dirname(fake_gh) + os.pathsep + os.environ["PATH"]
        text = "\n".join("%s %s" % l for l in self.lines())
        self.assertIn("warn agents on this machine can post to GitHub as keceli", text)
        self.assertIn("gh is signed in as keceli", text)

    def test_doctor_never_prints_the_token(self):
        text = "\n".join(m for _, m in self.lines())
        self.assertNotIn("dummy", text)

    def test_token_expiry_levels(self):
        import datetime
        for exp, level in (("never", "ok"), ((datetime.date.today() + datetime.timedelta(days=3)).isoformat(), "warn"),
                           ("2000-01-01", "FAIL")):
            r = doctor.Report()
            doctor._token_expiry({"token_expires": exp}, r)
            self.assertEqual(r.lines[0][0], level, exp)


if __name__ == "__main__":
    unittest.main()
