"""Step 1 tests: run with  python3 -m unittest discover -s tests -v

Everything runs against a local bare repository in a temporary directory; no network.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from agenthub import config, core, publish, render, sessions, statusfile, util  # noqa: E402
from agenthub.lock import Lock  # noqa: E402

ENTRY = os.path.join(ROOT, "agenthub.py")
UUID = "1b4e28ba-2fa1-11d2-883f-0016d3cca427"


def uid(n: int) -> str:
    return "00000000-0000-4000-8000-%012d" % n


def dead_pid() -> int:
    p = subprocess.Popen(["true"])
    p.wait()
    return p.pid


class Env(unittest.TestCase):
    """Isolated HOME/XDG dirs, a bare 'remote', and a config naming host 'alpha'."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="agenthub-test-")
        self.saved = dict(os.environ)
        home = os.path.join(self.tmp, "home")
        os.makedirs(home)
        os.environ.update({
            "HOME": home,
            "XDG_CONFIG_HOME": os.path.join(home, ".config"),
            "XDG_STATE_HOME": os.path.join(home, ".local", "state"),
            "XDG_DATA_HOME": os.path.join(home, ".local", "share"),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.path.join(self.tmp, "gitconfig"),
            "AGENTHUB_NO_SPAWN": "1",
            "AGENTHUB_HOST": "alpha",
        })
        for v in ("AGENTHUB_NAME", "TMUX", "TMUX_PANE", "PBS_JOBID", "SLURM_JOB_ID", "PBS_O_HOST",
                  "SLURM_SUBMIT_HOST", "GH_TOKEN", "GITHUB_TOKEN", "CODEX_HOME", "CLAUDE_CONFIG_DIR",
                  "CODEX_SANDBOX_NETWORK_DISABLED", "CLAUDE_PID", "CLAUDE_ENV_FILE") + util.AGENT_ENV_MARKERS:
            os.environ.pop(v, None)
        open(os.environ["GIT_CONFIG_GLOBAL"], "w").close()
        self.remote = os.path.join(self.tmp, "remote.git")
        subprocess.run(["git", "init", "-q", "--bare", self.remote], check=True)
        subprocess.run(["git", "-C", self.remote, "symbolic-ref", "HEAD", "refs/heads/main"], check=True)
        self.cfg = dict(config.DEFAULTS)
        self.cfg.update({"data_repo": self.remote, "token": "dummy", "alias.alpha": "alpha-ssh"})
        config.save(self.cfg)
        self.cfg = config.load()
        self.proj = os.path.join(self.tmp, "work", "mlp")
        os.makedirs(self.proj)
        self._procs = []

    def live_pid(self) -> int:
        """A live process standing in for a separate harness process."""
        p = subprocess.Popen(["sleep", "300"])
        self._procs.append(p)
        return p.pid

    def tearDown(self):
        for p in self._procs:
            p.kill()
            p.wait()
        os.environ.clear()
        os.environ.update(self.saved)
        shutil.rmtree(self.tmp, ignore_errors=True)

    # helpers
    def remote_file(self, path: str) -> str | None:
        p = subprocess.run(["git", "-C", self.remote, "show", "main:" + path],
                           stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        return p.stdout.decode() if p.returncode == 0 else None

    def remote_commits(self) -> int:
        p = subprocess.run(["git", "-C", self.remote, "rev-list", "--count", "main"], stdout=subprocess.PIPE)
        return int(p.stdout.decode().strip() or 0)

    def run_cli(self, *args, env=None, check=True):
        e = dict(os.environ)
        e.update(env or {})
        p = subprocess.run([sys.executable, "-I", ENTRY] + list(args), env=e, stdout=subprocess.PIPE,
                           stderr=subprocess.PIPE, cwd=self.proj)
        if check and p.returncode != 0:
            raise AssertionError("agenthub %s failed: %s" % (args, p.stderr.decode()))
        return p

    def start(self, sid=UUID, pid=None, cwd=None):
        return core.session_start(self.cfg, "claude-code", sid, pid or self.live_pid(), cwd or self.proj,
                                  tmux="", job="")


# ---------------------------------------------------------------------------- renderer

def status_text(agent, **kw):
    f = {"agent": agent, "harness": "claude-code", "state": "idle", "last_seen": util.iso(), "session_id": UUID}
    f.update(kw)
    return statusfile.dump(f)


class RenderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def put(self, folder, text):
        d = os.path.join(self.tmp, "agents", folder)
        os.makedirs(d, exist_ok=True)
        with open(os.path.join(d, "status.md"), "w") as f:
            f.write(text)

    def test_wrong_agent_field_and_malformed_fields_ignored(self):
        self.put("alpha/good", status_text("alpha/good", summary="ok"))
        self.put("alpha/liar", status_text("alpha/good", summary="I pretend to be good"))
        self.put("alpha/tmux", status_text("alpha/tmux", tmux="x; rm -rf ~"))
        self.put("alpha/alias", status_text("alpha/alias", ssh_alias="-oProxyCommand=evil"))
        self.put("alpha/sid", status_text("alpha/sid", session_id="$(evil)"))
        self.put("alpha/extra", status_text("alpha/extra") .replace("---\n", "---\nresume: \"evil\"\n", 1))
        self.put("alpha/state", status_text("alpha/state", state="hacked"))
        self.put("alpha/dup", "---\nagent: alpha/dup\nagent: alpha/dup\nstate: idle\n---\n")
        self.put("alpha/cwd", status_text("alpha/cwd", cwd="relative/path"))
        agents, ignored = render.load_agents(self.tmp)
        self.assertEqual([a["agent"] for a in agents], ["alpha/good"])
        self.assertEqual(ignored, 8)
        text = render.render(agents, time.time(), "https://github.com/o/r", ignored)
        self.assertNotIn("pretend", text)
        self.assertNotIn("evil", text)

    def test_resume_command_built_from_fields(self):
        a = {"agent": "polaris/mlp", "harness": "claude-code", "session_id": UUID, "ssh_alias": "polaris",
             "tmux": "main:2.0", "cwd": "/lus/my proj/it's", "state": "idle"}
        cmd = render.resume_command(a)
        self.assertTrue(cmd.startswith("ssh -t polaris "))
        # The remote shell must receive exactly: bash -lc '<inner>'
        import shlex
        remote = " ".join(shlex.split(cmd)[3:])
        inner = shlex.split(remote)
        self.assertEqual(inner[:2], ["bash", "-lc"])
        self.assertEqual(shlex.split(inner[2])[:4], ["tmux", "attach", "-t", "main:2.0"])
        self.assertIn("cd '/lus/my proj/it'\"'\"'s' && claude --resume " + UUID, inner[2])
        local = dict(a, ssh_alias="", tmux="")
        self.assertEqual(render.resume_command(local), "cd '/lus/my proj/it'\"'\"'s' && claude --resume " + UUID)
        self.assertEqual(render.resume_command(dict(local, harness="codex")).split("&& ")[1], "codex resume " + UUID)

    def test_markdown_injection_escaped(self):
        self.put("alpha/x", status_text("alpha/x", summary="| [click](http://evil) <img src=x>"))
        agents, _ = render.load_agents(self.tmp)
        text = render.render(agents, time.time())
        self.assertNotIn("[click](", text)
        self.assertNotIn("<img", text)

    def test_groups_with_20_agents(self):
        now = time.time()
        for i in range(5):
            self.put("alpha/w%d" % i, status_text("alpha/w%d" % i, state="active", last_seen=util.iso(now - 60)))
        for i in range(10):
            self.put("beta/i%d" % i, status_text("beta/i%d" % i, state="idle", last_seen=util.iso(now - 600 * i)))
        for i in range(5):
            self.put("gamma/d%d" % i, status_text("gamma/d%d" % i, state="done", summary="result %d" % i))
        self.put("alpha/stale", status_text("alpha/stale", state="active", last_seen=util.iso(now - 3 * 3600)))
        self.put("alpha/wait", status_text("alpha/wait", state="waiting"))
        self.put("alpha/ask", status_text("alpha/ask", state="active", open_asks=1))
        self.put("alpha/old", status_text("alpha/old", state="stopped", last_seen=util.iso(now - 20 * 86400)))
        agents, ignored = render.load_agents(self.tmp)
        groups, hidden = render.grouped(agents, now)
        self.assertEqual(ignored, 0)
        self.assertEqual(sorted(a["agent"] for a in groups["needs"]), ["alpha/ask", "alpha/wait"])
        self.assertEqual(len(groups["working"]), 6)
        self.assertEqual([a["agent"] for a in groups["idle"]], ["beta/i%d" % i for i in range(10)])
        self.assertEqual(len(groups["done"]), 5)
        self.assertEqual(hidden, 1)
        text = render.render(agents, now)
        self.assertIn("active (stale)", text)
        self.assertIn("result 3", text)
        self.assertIn("1 stopped/done agent older than 14 days not shown", text)
        self.assertEqual(text, render.render(agents, now))  # deterministic

    def test_render_speed_3000_agents(self):
        for i in range(3000):
            self.put("h%d/p%d" % (i % 30, i), status_text("h%d/p%d" % (i % 30, i), state="done",
                                                         last_seen=util.iso(time.time() - 30 * 86400)))
        t = time.time()
        render.render_dir(self.tmp, time.time())
        self.assertLess(time.time() - t, 1.0)


# ---------------------------------------------------------------------------- lock

class LockTest(Env):
    def test_exclusive_and_dead_owner_takeover(self):
        path = os.path.join(self.tmp, "x.lock")
        a, b = Lock(path), Lock(path)
        self.assertTrue(a.try_acquire())
        self.assertFalse(b.try_acquire())
        a.release()
        self.assertTrue(b.try_acquire())
        # Pretend the owner died.
        rec = util.read_json(os.path.join(path, "owner"))
        rec["pid"] = dead_pid()
        util.atomic_write(os.path.join(path, "owner"), json.dumps(rec))
        c = Lock(path)
        self.assertTrue(c.try_acquire())
        self.assertFalse(b.held())

    def test_other_node_lock_taken_over_only_when_old(self):
        path = os.path.join(self.tmp, "y.lock")
        os.mkdir(path)
        util.atomic_write(os.path.join(path, "owner"), json.dumps({"node": "other-node", "pid": 1, "nonce": "n"}))
        self.assertFalse(Lock(path, remote_stale=600).try_acquire())
        old = time.time() - 700
        os.utime(os.path.join(path, "owner"), (old, old))
        self.assertTrue(Lock(path, remote_stale=600).try_acquire())


# ---------------------------------------------------------------------------- names and identity

class ClaimTest(Env):
    def test_claims(self):
        a1 = self.start(uid(1))
        self.assertEqual(a1, "alpha/mlp")
        self.assertEqual(self.start(uid(1)), "alpha/mlp", "same session keeps its name")
        self.assertEqual(self.start(uid(2)), "alpha/mlp-2", "live holder: next suffix")
        self.assertEqual(self.start(uid(3)), "alpha/mlp-3")
        core.session_end(self.cfg, uid(1))
        self.assertEqual(self.start(uid(4)), "alpha/mlp", "released name is reused")
        self.assertEqual(self.start(uid(5), pid=dead_pid(), cwd=os.path.join(self.tmp, "work")), "alpha/work")
        self.assertEqual(self.start(uid(6), cwd=os.path.join(self.tmp, "work")), "alpha/work",
                         "a claim held by a dead pid is taken over")

    def test_project_name_from_git_and_override(self):
        sub = os.path.join(self.proj, "src")
        os.makedirs(sub)
        subprocess.run(["git", "init", "-q", self.proj], check=True)
        self.assertEqual(sessions.project_name(sub), "mlp")
        os.environ["AGENTHUB_NAME"] = "Fancy Name!"
        self.assertEqual(sessions.project_name(sub), "fancy-name")
        os.environ["AGENTHUB_NAME"] = "x" * 60
        n = sessions.project_name(sub)
        self.assertLessEqual(len(n), config.PROJECT_MAX)
        self.assertLessEqual(len("to:alpha/" + n + "-99"), 50)

    def test_machine_key_strips_login_suffix_and_uses_submit_host(self):
        os.environ["PBS_O_HOST"] = "polaris-login-02.hsn.cm.polaris.alcf.anl.gov"
        self.assertEqual(config.machine_key(), "polaris")
        os.environ["PBS_O_HOST"] = "aurora-uan-0010"
        self.assertEqual(config.machine_key(), "aurora")

    def test_host_must_be_configured(self):
        del os.environ["AGENTHUB_HOST"]
        with self.assertRaises(config.ConfigError):
            config.host_name(self.cfg)
        self.cfg["host." + config.machine_key()] = "lenovo"
        self.assertEqual(config.host_name(self.cfg), "lenovo")


class IdentityTest(Env):
    def test_resolution_order(self):
        other = os.path.join(self.tmp, "work", "other")
        os.makedirs(other)
        self.start(uid(1))
        self.start(uid(2), cwd=other)
        os.chdir(os.path.join(self.proj))
        self.assertEqual(sessions.resolve(self.cfg)[0], "alpha/mlp", "by cwd")
        os.environ["CLAUDE_CODE_SESSION_ID"] = uid(2)
        self.assertEqual(sessions.resolve(self.cfg)[0], "alpha/other", "session id beats cwd")
        os.environ["AGENTHUB_AGENT"] = "alpha/mlp"
        self.assertEqual(sessions.resolve(self.cfg)[0], "alpha/mlp", "AGENTHUB_AGENT beats all")
        os.environ["AGENTHUB_AGENT"] = "beta/mlp"
        with self.assertRaises(sessions.IdentityError):
            sessions.resolve(self.cfg)

    def test_ambiguous_refused(self):
        self.start(uid(1))
        self.start(uid(2))  # alpha/mlp-2, same cwd
        os.chdir(self.proj)
        with self.assertRaises(sessions.IdentityError) as e:
            sessions.resolve(self.cfg)
        self.assertIn("several", str(e.exception))
        os.chdir(self.tmp)
        with self.assertRaises(sessions.IdentityError):
            sessions.resolve(self.cfg)

    def test_cli_prints_name_and_refuses_without_session(self):
        p = self.run_cli("status", "hello", check=False)
        self.assertEqual(p.returncode, 1)
        self.assertIn("no registered agent session", p.stderr.decode())
        self.start(uid(1))
        p = self.run_cli("status", "hello", env={"CLAUDE_CODE_SESSION_ID": uid(1)})
        self.assertIn("[agenthub alpha/mlp]", p.stdout.decode())


# ---------------------------------------------------------------------------- publishing

class PublishTest(Env):
    def test_session_status_done_reach_remote(self):
        agent = self.start(uid(1))
        self.assertEqual(publish.publish(self.cfg, "alpha"), "ok")
        st = self.remote_file("agents/alpha/mlp/status.md")
        fields = statusfile.validate(statusfile.parse(st), agent)
        self.assertEqual(fields["state"], "idle")  # a new session waits for its first prompt
        self.assertEqual(fields["ssh_alias"], "alpha-ssh")
        self.assertIn("alpha/mlp", self.remote_file("REGISTRY.md"))
        os.environ["AGENTHUB_AGENT"] = agent
        core.status(self.cfg, "epoch 40/100")
        core.done(self.cfg, "trained; MAE 3 meV")
        self.assertEqual(publish.publish(self.cfg, "alpha"), "ok")
        fields = statusfile.parse(self.remote_file("agents/alpha/mlp/status.md"))
        self.assertEqual((fields["state"], fields["summary"]), ("done", "trained; MAE 3 meV"))
        logtext = self.remote_file("agents/alpha/mlp/log.md")
        self.assertIn("status: epoch 40/100", logtext)
        self.assertIn("done: trained", logtext)
        reg = self.remote_file("REGISTRY.md")
        self.assertIn("## Done (1)", reg)
        self.assertIn("claude --resume " + uid(1), reg)
        self.assertEqual(publish.pending("alpha"), [])

    def test_reapplied_ops_do_not_duplicate_log_lines(self):
        agent = self.start(uid(1))
        os.environ["AGENTHUB_AGENT"] = agent
        core.status(self.cfg, "once")
        ops = publish.pending("alpha")
        self.assertEqual(publish.publish(self.cfg, "alpha"), "ok")
        # Simulate a crash after push but before the queue was cleared.
        for op in ops:
            f = op.pop("_file")
            util.atomic_write(os.path.join(publish.queue_dir("alpha"), f), json.dumps(op))
        self.assertEqual(publish.publish(self.cfg, "alpha"), "ok")
        self.assertEqual(self.remote_file("agents/alpha/mlp/log.md").count("status: once"), 1)

    def test_network_down_keeps_ops_queued(self):
        agent = self.start(uid(1))
        os.environ["AGENTHUB_AGENT"] = agent
        publish.publish(self.cfg, "alpha")
        away = self.remote + ".away"
        os.rename(self.remote, away)
        core.status(self.cfg, "offline work")
        self.assertEqual(publish.publish(self.cfg, "alpha"), "failed")
        self.assertEqual(len(publish.pending("alpha")), 2)
        self.assertEqual(self.run_cli("ls").returncode, 0)  # ls still works from the last copy
        os.rename(away, self.remote)
        self.assertEqual(publish.publish(self.cfg, "alpha"), "ok")
        self.assertIn("offline work", self.remote_file("agents/alpha/mlp/status.md"))
        self.assertEqual(publish.pending("alpha"), [])

    def test_ops_for_other_hosts_rejected(self):
        with self.assertRaises(publish.PublishError):
            publish.enqueue("alpha", {"agent": "beta/x", "kind": "set", "fields": {}})

    def test_foreign_folders_untouched_and_symlinks_neutralised(self):
        # Another host's agent exists remotely; a hostile one planted symlinks in our folder.
        seed = os.path.join(self.tmp, "seed")
        subprocess.run(["git", "clone", "-q", self.remote, seed], check=True, stderr=subprocess.DEVNULL)
        os.makedirs(os.path.join(seed, "agents", "beta", "x"))
        beta_text = status_text("beta/x", state="idle")
        with open(os.path.join(seed, "agents", "beta", "x", "status.md"), "w") as f:
            f.write(beta_text)
        os.makedirs(os.path.join(seed, "agents", "alpha", "mlp"))
        os.symlink(config.config_path(), os.path.join(seed, "agents", "alpha", "mlp", "log.md"))
        os.symlink(config.config_path(), os.path.join(seed, "agents", "alpha", "mlp", "status.md"))
        g = ["git", "-C", seed, "-c", "user.name=t", "-c", "user.email=t@t"]
        subprocess.run(g + ["add", "-A"], check=True)
        subprocess.run(g + ["commit", "-qm", "seed"], check=True)
        subprocess.run(g + ["push", "-q", "origin", "HEAD:main"], check=True, stderr=subprocess.DEVNULL)
        agent = self.start(uid(1))
        os.environ["AGENTHUB_AGENT"] = agent
        core.status(self.cfg, "x")
        self.assertEqual(publish.publish(self.cfg, "alpha"), "ok")
        self.assertNotIn("dummy", self.remote_file("agents/alpha/mlp/log.md"))
        self.assertNotIn("dummy", self.remote_file("agents/alpha/mlp/status.md"))
        self.assertEqual(self.remote_file("agents/beta/x/status.md"), beta_text)
        reg = self.remote_file("REGISTRY.md")
        self.assertIn("beta/x", reg)
        self.assertIn("alpha/mlp", reg)

    def test_save_artifacts(self):
        agent = self.start(uid(1))
        os.environ["AGENTHUB_AGENT"] = agent
        small = os.path.join(self.tmp, "plot.txt")
        with open(small, "w") as f:
            f.write("loss 0.1\n")
        core.save(self.cfg, small)
        big = os.path.join(self.tmp, "big.bin")
        with open(big, "wb") as f:
            f.write(os.urandom(1024 * 1024 + 1))
        _, name, note = core.save(self.cfg, big)
        self.assertEqual(name, "big.bin.pointer.md")
        secret = os.path.join(self.tmp, "env.txt")
        with open(secret, "w") as f:
            f.write("GH=ghp_" + "a" * 36 + "\n")
        with self.assertRaises(core.CommandError):
            core.save(self.cfg, secret)
        with self.assertRaises(core.CommandError):
            core.status(self.cfg, "token is ghp_" + "b" * 36)
        self.assertEqual(publish.publish(self.cfg, "alpha"), "ok")
        self.assertEqual(self.remote_file("agents/alpha/mlp/artifacts/plot.txt"), "loss 0.1\n")
        self.assertIn("sha256:", self.remote_file("agents/alpha/mlp/artifacts/big.bin.pointer.md"))
        self.cfg["artifacts.alpha"] = "off"
        with self.assertRaises(core.CommandError):
            core.save(self.cfg, small)

    def test_redact_cwd(self):
        self.cfg["redact_cwd.alpha"] = "on"
        self.start(uid(1))
        publish.publish(self.cfg, "alpha")
        st = self.remote_file("agents/alpha/mlp/status.md")
        self.assertNotIn(self.proj, st)
        self.assertNotIn(self.proj, self.remote_file("REGISTRY.md"))

    def test_session_end_sets_stopped_but_keeps_done(self):
        a = self.start(uid(1))
        b = self.start(uid(2), cwd=os.path.join(self.tmp, "work"))
        os.environ["AGENTHUB_AGENT"] = b
        core.done(self.cfg, "finished")
        core.session_end(self.cfg, uid(1))
        core.session_end(self.cfg, uid(2))
        publish.publish(self.cfg, "alpha")
        self.assertEqual(statusfile.parse(self.remote_file("agents/alpha/mlp/status.md"))["state"], "stopped")
        self.assertEqual(statusfile.parse(self.remote_file("agents/alpha/work/status.md"))["state"], "done")
        self.assertTrue(a)


class ConcurrencyTest(Env):
    N = 6

    def _workers(self, hosts, per_worker=3):
        """Start one process per (host, worker); each registers, posts statuses and publishes."""
        script = (
            "import os,sys; sys.path.insert(0,%r)\n"
            "from agenthub import config, core, publish\n"
            "cfg=config.load(); host=os.environ['AGENTHUB_HOST']; w=int(sys.argv[1])\n"
            "sid='00000000-0000-4000-8000-%%012d' %% (w + 1000*len(host))\n"
            "d=os.path.join(%r, host, 'p%%d' %% w); os.makedirs(d, exist_ok=True)\n"
            "agent=core.session_start(cfg,'claude-code',sid,os.getpid(),d,tmux='',job='')\n"
            "os.environ['AGENTHUB_AGENT']=agent\n"
            "for i in range(%d):\n"
            "    core.status(cfg, '%%s msg %%d' %% (agent, i))\n"
            "    publish.publish(cfg, host)\n"
        ) % (ROOT, os.path.join(self.tmp, "work"), per_worker)
        procs = []
        for h in hosts:
            for w in range(self.N):
                env = dict(os.environ, AGENTHUB_HOST=h)
                procs.append(subprocess.Popen([sys.executable, "-c", script, str(w)], env=env,
                                              stderr=subprocess.PIPE))
        for p in procs:
            _, err = p.communicate(timeout=300)
            self.assertEqual(p.returncode, 0, err.decode())
        for h in hosts:  # drain anything left behind by a 'busy' publisher
            for _ in range(10):
                if publish.publish(self.cfg, h, wait=30) in ("ok", "empty") and not publish.pending(h):
                    break
            self.assertEqual(publish.pending(h), [], "operations lost on %s" % h)

    def _check(self, hosts, per_worker=3):
        for h in hosts:
            for w in range(self.N):
                log_text = self.remote_file("agents/%s/p%d/log.md" % (h, w))
                self.assertIsNotNone(log_text, "%s/p%d missing" % (h, w))
                for i in range(per_worker):
                    self.assertEqual(log_text.count("%s/p%d msg %d" % (h, w, i)), 1)
        reg = self.remote_file("REGISTRY.md")
        for h in hosts:
            for w in range(self.N):
                self.assertIn("%s/p%d" % (h, w), reg)
        subprocess.run(["git", "-C", self.remote, "fsck", "--no-progress"], check=True,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    def test_concurrent_publishers_one_host(self):
        self._workers(["alpha"])
        self._check(["alpha"])

    def test_two_hosts_sharing_a_home_directory(self):
        # Same $HOME (same config, same state root) for both hosts: separate state dirs, one remote.
        self._workers(["alpha", "beta"])
        self._check(["alpha", "beta"])
        self.assertTrue(os.path.isdir(os.path.join(config.state_root(), "alpha", "clone")))
        self.assertTrue(os.path.isdir(os.path.join(config.state_root(), "beta", "clone")))

    def test_two_hosts_separate_homes(self):
        other_home = os.path.join(self.tmp, "home2")
        os.makedirs(other_home)
        env2 = {"HOME": other_home, "XDG_CONFIG_HOME": os.path.join(other_home, ".config"),
                "XDG_STATE_HOME": os.path.join(other_home, ".local", "state"),
                "XDG_DATA_HOME": os.path.join(other_home, ".local", "share")}
        saved = {k: os.environ[k] for k in env2}
        os.environ.update(env2)
        config.save(self.cfg)
        os.environ.update(saved)
        procs = []
        for env in ({}, env2):
            e = dict(os.environ, **env)
            e["AGENTHUB_HOST"] = "alpha" if not env else "beta"
            d = os.path.join(self.tmp, "work", e["AGENTHUB_HOST"])
            os.makedirs(d, exist_ok=True)
            code = ("import os,sys; sys.path.insert(0,%r)\nfrom agenthub import config, core, publish\n"
                    "cfg=config.load(); a=core.session_start(cfg,'claude-code',%r,os.getpid(),%r,tmux='',job='')\n"
                    "os.environ['AGENTHUB_AGENT']=a\n"
                    "for i in range(4):\n    core.status(cfg,'m%%d'%%i); publish.publish(cfg, os.environ['AGENTHUB_HOST'], wait=60)\n"
                    ) % (ROOT, uid(7 if not env else 8), d)
            procs.append(subprocess.Popen([sys.executable, "-c", code], env=e, stderr=subprocess.PIPE))
        for p in procs:
            _, err = p.communicate(timeout=300)
            self.assertEqual(p.returncode, 0, err.decode())
        reg = self.remote_file("REGISTRY.md")
        self.assertIn("alpha/alpha", reg)
        self.assertIn("beta/beta", reg)


# ---------------------------------------------------------------------------- installer and helper

class InstallTest(Env):
    def run_install(self, *args, env=None):
        e = dict(os.environ)
        e.pop("AGENTHUB_HOST")
        e["PATH"] = os.path.join(os.environ["HOME"], ".local", "bin") + os.pathsep + os.environ["PATH"]
        e.update(env or {})
        return subprocess.run([os.path.join(ROOT, "install"), "--no-prompt", "--host", "lab",
                               "--data-repo", self.remote] + list(args),
                              env=e, stdout=subprocess.PIPE, stderr=subprocess.PIPE)

    def test_install_pinned_copy_and_wrapper(self):
        p = self.run_install()
        self.assertEqual(p.returncode, 0, p.stderr.decode() + p.stdout.decode())
        wrapper = os.path.join(os.environ["HOME"], ".local", "bin", "agenthub")
        self.assertTrue(os.access(wrapper, os.X_OK))
        vdirs = os.listdir(config.data_dir())
        self.assertEqual(len(vdirs), 1)
        dest = os.path.join(config.data_dir(), vdirs[0])
        info = util.read_json(os.path.join(dest, "INSTALLED.json"))
        self.assertEqual(info["version"], "0.1.0")
        self.assertFalse(os.access(os.path.join(dest, "agenthub", "cli.py"), os.W_OK))
        # The wrapper ignores PYTHONPATH (isolated mode) and runs the pinned copy.
        evil = os.path.join(self.tmp, "evil")
        os.makedirs(os.path.join(evil, "agenthub"))
        util.atomic_write(os.path.join(evil, "agenthub", "__init__.py"), "raise SystemExit('hijacked')\n")
        v = subprocess.run([wrapper, "version"], env=dict(os.environ, PYTHONPATH=evil),
                           stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.assertEqual(v.returncode, 0, v.stderr.decode())
        self.assertIn(info["commit"][:12] if info["commit"] != "unknown" else "agenthub", v.stdout.decode())
        cfg = config.load()
        self.assertEqual(cfg["host." + config.machine_key()], "lab")
        self.assertEqual(oct(os.stat(config.config_path()).st_mode & 0o777), "0o600")
        self.assertEqual(oct(os.stat(config.config_dir()).st_mode & 0o777), "0o700")
        clone = os.path.join(config.state_root(), "lab", "clone")
        helpers = subprocess.run(["git", "-C", clone, "config", "--get-all", "credential.helper"],
                                 stdout=subprocess.PIPE).stdout.decode().splitlines()
        self.assertEqual(helpers[0], "")
        self.assertEqual(helpers[1], "!" + wrapper + " git-credential")
        # The short alias runs the same wrapper.
        alias = os.path.join(os.environ["HOME"], ".local", "bin", "ahub")
        self.assertEqual(os.readlink(alias), wrapper)
        self.assertEqual(subprocess.run([alias, "version"], stdout=subprocess.PIPE).stdout, v.stdout)
        # Re-running is safe.
        self.assertEqual(self.run_install().returncode, 0)
        self.assertEqual(os.readlink(alias), wrapper)

    def test_alias_leaves_other_ahub_alone(self):
        b = os.path.join(os.environ["HOME"], ".local", "bin")
        os.makedirs(b)
        other = os.path.join(b, "ahub")
        with open(other, "w") as f:
            f.write("#!/bin/sh\necho someone else\n")
        p = self.run_install()
        self.assertEqual(p.returncode, 0, p.stderr.decode())
        self.assertIn("left alone", p.stdout.decode())
        self.assertFalse(os.path.islink(other))
        with open(other) as f:
            self.assertIn("someone else", f.read())

    def test_yes_answers_every_question(self):
        self.assertEqual(self.run_install("--no-hooks").returncode, 0)  # token and host now configured
        os.makedirs(os.path.join(os.environ["HOME"], ".claude"))
        e = dict(os.environ)
        e.pop("AGENTHUB_HOST")
        e["PATH"] = os.path.join(os.environ["HOME"], ".local", "bin") + os.pathsep + os.environ["PATH"]
        run = lambda *x: subprocess.run([os.path.join(ROOT, "install")] + list(x), env=e, stdin=subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=120)
        p = run("-y", "--no-clone")  # stdin is empty: any question would fail with EOF
        out = p.stdout.decode()
        self.assertEqual(p.returncode, 0, out + p.stderr.decode())
        self.assertIn("keeping the configured one (-y)", out)
        self.assertIn("claude-code: proposed change", out)  # the diff is still shown
        self.assertIn("applying it (-y", out)
        with open(os.path.join(os.environ["HOME"], ".claude", "settings.json")) as f:
            self.assertIn("agenthub", f.read())
        p = run("-y", "--no-clone")
        self.assertIn("claude-code hooks: up to date", p.stdout.decode())

    def test_refuses_to_shadow(self):
        b = os.path.join(os.environ["HOME"], ".local", "bin")
        os.makedirs(b)
        with open(os.path.join(b, "agenthub"), "w") as f:
            f.write("#!/bin/sh\necho someone else\n")
        os.chmod(os.path.join(b, "agenthub"), 0o755)
        p = self.run_install()
        self.assertNotEqual(p.returncode, 0)
        self.assertIn("refusing to shadow", p.stderr.decode())


class CredentialTest(Env):
    def test_helper_answers_only_github_get(self):
        def ask(action, text):
            return subprocess.run([sys.executable, "-I", ENTRY, "git-credential", action], input=text.encode(),
                                  stdout=subprocess.PIPE, env=os.environ).stdout.decode()
        out = ask("get", "protocol=https\nhost=github.com\n\n")
        self.assertIn("username=keceli-agents", out)
        self.assertIn("password=dummy", out)
        self.assertEqual(ask("get", "protocol=https\nhost=evil.example\n\n"), "")
        self.assertEqual(ask("get", "protocol=http\nhost=github.com\n\n"), "")
        self.assertEqual(ask("store", "protocol=https\nhost=github.com\n\n"), "")


if __name__ == "__main__":
    unittest.main()
