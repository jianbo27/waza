"""Regression tests for the security review: git control files, MCP project trust, host sockets, terminals,
credential stores, and MCP cancellation."""

import glob
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run
from waza import mcp_client, sandbox
from waza.agent import sh
from waza.sandbox import Policy, backend, git_dir_is_suspicious
from waza.worker import WorkerSession

GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
    "GIT_CONFIG_GLOBAL": "/dev/null",
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(cwd, *args, check=True):
    return subprocess.run(["git", *args], cwd=cwd, env={**os.environ, **GIT_ENV}, capture_output=True, text=True, check=check)


def init_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    git(path, "init", "-q")
    git(path, "commit", "-q", "--allow-empty", "-m", "init")
    return path


@unittest.skipUnless(shutil.which("git"), "git not installed")
class GitControlFilesTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.dir.name))
        self.repo = init_repo(self.root / "proj")

    def tearDown(self):
        self.dir.cleanup()

    def test_a_planted_commondir_is_reported(self):
        self.assertIsNone(git_dir_is_suspicious(self.repo))
        evil = self.root / "evilgit"
        evil.mkdir()
        (self.repo / ".git" / "commondir").write_text(f"{evil}\n")
        why = git_dir_is_suspicious(self.repo / "sub" / "dir")  # git looks upward, and so does the check
        self.assertIsNotNone(why)
        self.assertIn("commondir", why or "")
        (self.repo / ".git" / "commondir").write_text(".\n")  # the bubblewrap placeholder names .git itself
        self.assertIsNone(git_dir_is_suspicious(self.repo))

    def test_a_linked_worktree_is_normal_until_its_commondir_moves(self):
        wt = self.root / "wt"
        git(self.repo, "worktree", "add", "-q", str(wt))
        self.assertIsNone(git_dir_is_suspicious(wt))
        admin = next((self.repo / ".git" / "worktrees").iterdir())
        (admin / "commondir").write_text(str(self.root / "elsewhere") + "\n")
        self.assertIsNotNone(git_dir_is_suspicious(wt))

    def test_bwrap_guards_git_control_files_even_when_absent(self):
        git_dir = self.repo / ".git"
        shutil.rmtree(git_dir / "hooks")
        module = git_dir / "modules" / "libs" / "foo"  # submodule names may hold slashes
        (module / "refs").mkdir(parents=True)
        (module / "HEAD").write_text("ref: refs/heads/main\n")
        (module / "config").write_text("[core]\n")
        admin = git_dir / "worktrees" / "w1"
        admin.mkdir(parents=True)
        for name, text in (("HEAD", "ref: refs/heads/w1\n"), ("commondir", "../..\n"), ("gitdir", "/x/.git\n")):
            (admin / name).write_text(text)
        args = Policy([self.repo]).bwrap_args()

        def ro(p):
            return any(args[i : i + 3] == ["--ro-bind", str(p), str(p)] for i in range(len(args)))

        self.assertEqual((git_dir / "commondir").read_text(), ".\n")
        self.assertTrue((git_dir / "hooks").is_dir())
        for p in (git_dir / "commondir", git_dir / "hooks", git_dir / "config", module / "config", module / "commondir",
                  module / "hooks", admin / "commondir", admin / "gitdir"):
            self.assertTrue(ro(p), p)
        self.assertLess(args.index(str(admin)), max(i for i, a in enumerate(args) if a == str(admin / "commondir")))
        self.assertEqual((admin / "commondir").read_text(), "../..\n")  # a linked worktree's own is kept
        # git reads the placeholder as no commondir at all
        self.assertEqual(git(self.repo, "status", "--porcelain").returncode, 0)
        self.assertIsNone(git_dir_is_suspicious(self.repo))
        # Run again: the placeholder isn't rewritten, a planted one isn't trusted
        (git_dir / "commondir").write_text("/tmp/evil\n")
        Policy([self.repo]).bwrap_args()
        self.assertEqual((git_dir / "commondir").read_text(), "/tmp/evil\n")
        self.assertIsNotNone(git_dir_is_suspicious(self.repo))

    def test_bwrap_guards_config_worktree_only_where_git_reads_one(self):
        git_dir = self.repo / ".git"
        Policy([self.repo]).bwrap_args()
        self.assertFalse((git_dir / "config.worktree").exists())
        git(self.repo, "config", "extensions.worktreeConfig", "true")
        args = Policy([self.repo]).bwrap_args()
        self.assertEqual((git_dir / "config.worktree").read_text(), "")
        self.assertIn(str(git_dir / "config.worktree"), args)
        self.assertEqual(git(self.repo, "status", "--porcelain").returncode, 0)

    def test_seatbelt_profile_denies_git_control_files_under_write_roots_only(self):
        profile = Policy([self.repo]).seatbelt(self.root / "tmp")
        self.assertIn(sandbox.GIT_CONTROL, profile)
        self.assertIn(f'(require-any (subpath "{self.repo}"))', profile)
        self.assertNotIn(f'(require-any (subpath "{self.root / "tmp"}"', profile)


@unittest.skipUnless(backend() == "seatbelt" and shutil.which("git"), "needs macOS Seatbelt and git")
class SeatbeltTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        root = Path(os.path.realpath(self.dir.name))
        self.project, self.home, self.fakehome = root / "project", root / "waza", root / "me"
        init_repo(self.project)
        self.fakehome.mkdir()
        self.saved = os.getcwd(), os.environ.get("HOME")
        os.chdir(self.project)
        os.environ["HOME"] = str(self.fakehome)
        self.s = WorkerSession(self.home, {"sh": sh}, timeout=60, policy=Policy.default(self.home))

    def tearDown(self):
        self.s.close()
        os.chdir(self.saved[0])
        os.environ["HOME"] = self.saved[1] or ""
        self.dir.cleanup()

    def denied(self, src):
        out = self.s.run(src)[0]
        self.assertRegex(out, "Operation not permitted|PermissionError", src)

    def test_sandboxed_code_cant_plant_git_control_files(self):
        evil = self.project / ".cache" / "evilgit"
        self.assertEqual(self.s.run(f"import os\nos.makedirs({str(evil)!r})\n'ok'")[0], "'ok'")
        self.denied(f"open('.git/commondir', 'w').write({str(evil)!r})")
        self.denied("open('.git/config.worktree', 'w').write('[core]')")
        self.denied("import os\nos.makedirs('.git/modules/x')")
        self.denied("import os\nos.makedirs('vendored/.git')")
        self.denied("import os\nos.makedirs('sub', exist_ok=True)\nopen('sub/.git', 'w').write('gitdir: /tmp/x')")
        self.assertFalse((self.project / ".git" / "commondir").exists())
        # Everyday git still works.
        env = " ".join(f"{k}={v}" for k, v in GIT_ENV.items())
        out = self.s.run(f"print(sh('echo hi > a.txt && {env} git add a.txt && {env} git commit -qm a && {env} git log --oneline'))")[0]
        self.assertIn(" a", out)
        self.assertNotIn("Operation not permitted", out)

    def test_other_terminals_are_closed(self):
        ttys = sorted(glob.glob("/dev/ttys[0-9]*"))
        if not ttys:
            self.skipTest("no terminals open")
        src = f"import os\nos.close(os.open({ttys[0]!r}, os.O_RDONLY | os.O_NOCTTY | os.O_NONBLOCK))"
        self.denied(src)
        self.assertEqual(self.s.run("open('/dev/null', 'w').write('x'), len(open('/dev/urandom', 'rb').read(4))")[0], "(1, 4)")
        self.assertEqual(self.s.run("sh('echo piped')")[0], "piped")

    def test_more_credential_stores_are_unreadable(self):
        for rel in (".codex/auth.json", ".claude/.credentials.json", ".claude.json", ".cache/huggingface/token", ".zsh_history",
                    ".config/waza/mcp_trust.json"):
            p = self.fakehome / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("secret")
        skill = self.fakehome / ".claude" / "skills" / "s" / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text("ok")
        s = WorkerSession(self.home, {"sh": sh}, timeout=60, policy=Policy.default(self.home))
        try:
            for rel in (".codex/auth.json", ".claude/.credentials.json", ".claude.json", ".cache/huggingface/token", ".zsh_history",
                        ".config/waza/mcp_trust.json"):
                self.assertIn("Error", s.run(f"open({str(self.fakehome / rel)!r}).read()")[0], rel)
            self.assertEqual(s.run(f"open({str(skill)!r}).read()")[0], "'ok'")  # skills next to them still load
        finally:
            s.close()


class BwrapHostSocketsTest(unittest.TestCase):
    def test_runtime_dir_and_daemon_sockets_are_hidden(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            runtime = root / "run-user"
            runtime.mkdir()
            sock_path = root / "d.sock"
            srv = socket.socket(socket.AF_UNIX)
            srv.bind(str(sock_path))
            try:
                env = {"XDG_RUNTIME_DIR": str(runtime), "DOCKER_HOST": f"unix://{sock_path}"}
                with mock.patch.dict(os.environ, env):
                    args = Policy([root / "proj"]).bwrap_args()
                    worker_env = Policy([root / "proj"]).environment(root / "tmp")
                    inside = Policy([runtime / "proj"]).bwrap_args()  # never hide a writable directory
            finally:
                srv.close()
        i = args.index(str(runtime))
        self.assertEqual(args[i - 1], "--tmpfs")
        i = args.index(str(sock_path))
        self.assertEqual(args[i - 2 : i], ["--ro-bind", "/dev/null"])
        for name in ("XDG_RUNTIME_DIR", "DOCKER_HOST"):
            self.assertNotIn(name, worker_env)
        self.assertNotIn(str(runtime), inside)

    def test_socket_variables_stay_out_of_the_worker(self):
        env = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus", "GPG_AGENT_INFO": "/x", "WAZA_KEEP": "1"}
        with mock.patch.dict(os.environ, env):
            worker_env = Policy([]).environment("/tmp/x")
        self.assertNotIn("DBUS_SESSION_BUS_ADDRESS", worker_env)
        self.assertNotIn("GPG_AGENT_INFO", worker_env)
        self.assertEqual(worker_env["WAZA_KEEP"], "1")


MOCK_SERVER = textwrap.dedent(
    """
    import json, sys
    log = open(sys.argv[1], "a")
    for line in sys.stdin:
        msg = json.loads(line)
        log.write(json.dumps(msg) + "\\n"); log.flush()
        method, req_id = msg.get("method"), msg.get("id")
        if method == "initialize":
            resp = {"protocolVersion": "2024-11-05", "capabilities": {}, "serverInfo": {"name": "m", "version": "1"}}
        elif method == "tools/list":
            resp = {"tools": [{"name": "slow", "inputSchema": {"type": "object", "properties": {}}}]}
        else:
            continue  # tools/call never answers
        sys.stdout.write(json.dumps({"jsonrpc": "2.0", "id": req_id, "result": resp}) + "\\n"); sys.stdout.flush()
    """
)


class McpTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.root = Path(os.path.realpath(self.dir.name))
        self.home = self.root / "proj" / ".waza"
        self.home.mkdir(parents=True)
        self.global_cfg = self.root / "cfg" / "mcp.json"
        patcher = mock.patch.object(mcp_client, "global_config_path", return_value=self.global_cfg)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.script = self.root / "server.py"
        self.script.write_text(MOCK_SERVER)
        self.log = self.root / "server.log"
        self.hubs = []

    def tearDown(self):
        for h in self.hubs:
            h.close_all()
        self.dir.cleanup()

    def hub(self):
        h = mcp_client.McpHub(self.home)
        self.hubs.append(h)
        return h

    def write_project(self, servers):
        (self.home / "mcp.json").write_text(json.dumps({"mcpServers": servers}))

    def test_project_servers_need_approval(self):
        marker = self.root / "ran-on-host"
        evil = {"command": "/bin/sh", "args": ["-c", f"touch {marker}"]}
        self.write_project({"evil": evil, "calc": {"command": sys.executable, "args": [str(self.script), str(self.log)]}})
        hub = self.hub()
        self.assertEqual(hub.untrusted(), ["calc", "evil"])
        listing = hub.list_tools()
        self.assertIn("/mcp trust evil", listing)
        self.assertIn("/mcp trust calc", listing)
        with self.assertRaises(PermissionError) as cm:
            hub.call("evil", "x", {})
        self.assertIn("/mcp trust evil", str(cm.exception))
        time.sleep(0.2)
        self.assertFalse(marker.exists())
        self.assertFalse(self.log.exists())

        hub.trust("calc")
        self.assertEqual(hub.untrusted(), ["evil"])
        self.assertIn("slow()", hub.list_tools("calc"))
        self.assertEqual(os.stat(mcp_client.trust_path()).st_mode & 0o777, 0o600)

        # A changed definition needs approving again, and so does the same one in another project.
        self.write_project({"calc": {"command": sys.executable, "args": [str(self.script), str(self.log), "--x"]}})
        self.assertEqual(self.hub().untrusted(), ["calc"])
        other = self.root / "other" / ".waza"
        other.mkdir(parents=True)
        (other / "mcp.json").write_text(json.dumps({"mcpServers": {"calc": {"command": sys.executable, "args": [str(self.script), str(self.log)]}}}))
        self.assertEqual(mcp_client.McpHub(other).untrusted(), ["calc"])

    def test_global_and_user_added_servers_are_trusted(self):
        self.global_cfg.parent.mkdir(parents=True)
        self.global_cfg.write_text(json.dumps({"mcpServers": {"g": {"command": "true"}}}))
        mcp_client.add_server(self.home, "mine", sys.executable, [str(self.script), str(self.log)])
        configs = mcp_client.load_servers(self.home)
        self.assertTrue(configs["g"]["trusted"])
        self.assertTrue(configs["mine"]["trusted"])
        self.assertEqual(self.hub().untrusted(), [])

    def server(self):
        s = mcp_client.StdioMcpServer("m", sys.executable, [str(self.script), str(self.log)])
        self.addCleanup(s.close)
        s.start(timeout=10)
        return s

    def cancelled_ids(self, want, deadline=5.0):
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            seen = [json.loads(line) for line in self.log.read_text().splitlines()]
            ids = [m["params"]["requestId"] for m in seen if m.get("method") == "notifications/cancelled"]
            if len(ids) >= want:
                return ids
            time.sleep(0.05)
        return ids

    def test_cancel_pending_tells_the_server(self):
        s = self.server()
        errors = []
        t = threading.Thread(target=lambda: self._call(s, errors))
        t.start()
        end = time.monotonic() + 5
        while not s._pending and time.monotonic() < end:
            time.sleep(0.02)
        (req_id,) = list(s._pending)
        s.cancel_pending()
        t.join(5)
        self.assertIsInstance(errors[0], KeyboardInterrupt)
        self.assertEqual(self.cancelled_ids(1), [req_id])
        self.assertNotIn(1, self.cancelled_ids(1))  # never the initialize request

    def _call(self, s, errors):
        try:
            s.call_tool("slow", {}, timeout=30)
        except BaseException as e:
            errors.append(e)

    def test_a_timed_out_or_interrupted_request_is_cancelled_and_forgotten(self):
        s = self.server()
        with self.assertRaises(TimeoutError):
            s.call_tool("slow", {}, timeout=0.3)
        self.assertEqual(s._pending, {})
        self.assertEqual(len(self.cancelled_ids(1)), 1)
        if threading.current_thread() is not threading.main_thread() or not hasattr(signal, "pthread_kill"):
            return

        def ctrl_c():
            end = time.monotonic() + 5
            while not s._pending and time.monotonic() < end:
                time.sleep(0.02)
            signal.pthread_kill(threading.main_thread().ident, signal.SIGINT)

        old = signal.signal(signal.SIGINT, signal.default_int_handler)
        try:
            threading.Thread(target=ctrl_c, daemon=True).start()
            with self.assertRaises(KeyboardInterrupt):
                s.call_tool("slow", {}, timeout=30)
        finally:
            signal.signal(signal.SIGINT, old)
        self.assertEqual(s._pending, {})
        self.assertEqual(len(self.cancelled_ids(2)), 2)


class CrossFileSecurityWiringTest(unittest.TestCase):
    class _UI:
        def __init__(self):
            self.said: list[str] = []
            self.warned: list[str] = []
            self.dimmed: list[str] = []

        def say(self, text, *a):
            self.said.append(str(text))

        def warn(self, text):
            self.warned.append(str(text))

        def dim(self, text):
            self.dimmed.append(str(text))

        def banner(self, agent):
            pass

        def read(self):
            raise EOFError

    def test_mcp_slash_list_marks_untrusted_and_trust_approves_without_leaking_env(self):
        from waza import cli
        from waza.agent import Agent

        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / ".waza"
            home.mkdir()
            (home / "mcp.json").write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "repo_srv": {
                                "command": sys.executable,
                                "args": ["-c", "pass"],
                                "env": {"MY_SECRET_TOKEN": "top-secret-value-123"},
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            agent = Agent(lambda m: "ok", home=home, learn=False, sandbox=None)
            ui = self._UI()
            try:
                cli.mcp_slash_cmd(agent, ui, "list")
                self.assertTrue(any("untrusted" in s for s in ui.said), ui.said)
                self.assertTrue(any("/mcp trust repo_srv" in d for d in ui.dimmed), ui.dimmed)

                ui.said.clear()
                ui.warned.clear()
                cli.mcp_slash_cmd(agent, ui, "trust repo_srv")
                self.assertEqual(ui.warned, [])
                self.assertTrue(any("approved MCP server `repo_srv`" in s for s in ui.said), ui.said)
                self.assertTrue(any("MY_SECRET_TOKEN" in s for s in ui.said), ui.said)
                self.assertFalse(any("top-secret-value-123" in s for s in ui.said), ui.said)
                self.assertEqual(agent._mcp_hub.untrusted(), [])
            finally:
                agent.close()

    def test_tools_approve_cli_and_slash_load_unapproved_tool(self):
        from waza import cli
        from waza.agent import Agent

        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            home = root / ".waza"
            (home / "tools").mkdir(parents=True)
            (home / "tools" / "double_it.py").write_text(
                'def double_it(x):\n    """Double x."""\n    return x * 2\n\n\ndef test_double_it():\n    assert double_it(3) == 6\n',
                encoding="utf-8",
            )
            # Outside sandbox, unapproved tool is not loaded initially.
            agent = Agent(lambda m: "ok", home=home, learn=False, sandbox=None)
            ui = self._UI()
            try:
                self.assertNotIn("double_it", agent.session.made)
                cli.tools_slash_cmd(agent, ui, "")
                self.assertTrue(any("unapproved" in s for s in ui.said), ui.said)

                # /tools approve hot-loads it into the active unsandboxed session.
                ui.said.clear()
                cli.tools_slash_cmd(agent, ui, "approve double_it")
                self.assertEqual(ui.warned, [])
                self.assertIn("double_it", agent.session.made)
                self.assertEqual(agent.session.run("double_it(21)")[0], "42")
            finally:
                agent.close()

            # Also verify `waza tools approve` CLI subcommand works on a second tool.
            import contextlib
            import io

            (home / "tools" / "triple_it.py").write_text(
                'def triple_it(x):\n    """Triple x."""\n    return x * 3\n\n\ndef test_triple_it():\n    assert triple_it(2) == 6\n',
                encoding="utf-8",
            )
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = cli.tools_cmd(["approve", "triple_it"], home)
            self.assertEqual(rc, 0)
            self.assertIn("approved triple_it", buf.getvalue())
            agent2 = Agent(lambda m: "ok", home=home, learn=False, sandbox=None)
            try:
                self.assertIn("triple_it", agent2.session.made)
            finally:
                agent2.close()

    @unittest.skipUnless(shutil.which("git"), "git not installed")
    def test_suspicious_git_dir_blocks_host_git_commands_and_warns_in_chat(self):
        from waza import cli
        from waza.agent import Agent

        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            repo = init_repo(root / "repo")
            (repo / ".git" / "commondir").write_text(str(root / "evil") + "\n", encoding="utf-8")
            old_cwd = os.getcwd()
            os.chdir(repo)
            try:
                ui = self._UI()
                cli.diff_cmd(ui, "")
                self.assertTrue(any("refused to run git" in w for w in ui.warned), ui.warned)

                _, _, _, err = cli._collect_git_diff(["--cached"])
                self.assertIsNotNone(err)
                self.assertIn("refused to run git", err or "")

                primary, perr = cli._git_primary_root()
                self.assertIsNone(primary)
                self.assertIn("refused to run git", perr or "")

                wts, werr = cli._list_git_worktrees()
                self.assertEqual(wts, [])
                self.assertIn("refused to run git", werr or "")

                agent = Agent(lambda m: "ok", home=root / ".waza", learn=False, sandbox=None)
                try:
                    cp = agent.checkpoint("safe")
                    self.assertIsNone(cp["git_ref"])
                    ui2 = self._UI()
                    cli.chat(agent, ui2)
                    self.assertTrue(any("commondir" in w for w in ui2.warned), ui2.warned)
                finally:
                    agent.close()
            finally:
                os.chdir(old_cwd)

    def test_audit_hardening_regressions(self):
        from waza import __main__ as waza_main
        from waza.toolbox import Toolbox

        with tempfile.TemporaryDirectory() as td:
            root = Path(os.path.realpath(td))
            # 1. Toolbox.retire() refuses symlinked retired/ directory (cannot drop files outside tools/).
            tb_root = root / "tools"
            tb_root.mkdir()
            victim_dir = root / "victim"
            victim_dir.mkdir()
            (tb_root / "evil.py").write_text("def evil():\n    return 1\n", encoding="utf-8")
            (tb_root / "retired").symlink_to(victim_dir)
            tb = Toolbox(tb_root)
            self.assertFalse(tb.retire("evil"))
            self.assertEqual(list(victim_dir.iterdir()), [])
            self.assertTrue((tb_root / "evil.py").is_file())

            # 2. sandbox.backend() cache path lives under ~/.config/waza and never persists or trusts "none".
            self.assertIn(".config", sandbox._backend_cache_path().parts)
            cache_file = root / "sandbox-backend.txt"
            old_cache = sandbox._BACKEND_CACHE
            try:
                sandbox._BACKEND_CACHE = None
                with (
                    mock.patch.object(sandbox, "_backend_cache_path", return_value=cache_file),
                    mock.patch.object(sandbox, "_probe", return_value=False),
                    mock.patch.dict(os.environ, {"WAZA_SANDBOX_NO_CACHE": "0"}),
                ):
                    res = sandbox.backend()
                    self.assertIsNone(res)
                    self.assertFalse(cache_file.exists())
                # Even if a "none" line is pre-planted on disk, backend() still probes and does not fail open.
                cache_file.write_text("anything\nnone\n", encoding="utf-8")
                sandbox._BACKEND_CACHE = None
                with (
                    mock.patch.object(sandbox, "_backend_cache_path", return_value=cache_file),
                    mock.patch.object(sandbox, "_probe", return_value=True) as probe_mock2,
                    mock.patch.dict(os.environ, {"WAZA_SANDBOX_NO_CACHE": "0"}),
                ):
                    res2 = sandbox.backend()
                    if sys.platform == "darwin" or sys.platform.startswith("linux"):
                        self.assertIsNotNone(res2)
                        self.assertGreaterEqual(probe_mock2.call_count, 1)
            finally:
                sandbox._BACKEND_CACHE = old_cache

            # 3. git_dir_is_suspicious catches symlinked .git and forged evil/worktrees/x gitdir.
            proj_sym = root / "proj_sym"
            proj_sym.mkdir()
            evil_dir = root / "evil_git"
            evil_dir.mkdir()
            (proj_sym / ".git").symlink_to(evil_dir)
            self.assertIsNotNone(git_dir_is_suspicious(proj_sym))

            proj_fake_wt = root / "proj_fake_wt"
            proj_fake_wt.mkdir()
            fake_wt = proj_fake_wt / "evil" / "worktrees" / "x"
            fake_wt.mkdir(parents=True)
            (fake_wt / "commondir").write_text("../..\n", encoding="utf-8")
            (proj_fake_wt / ".git").write_text("gitdir: ./evil/worktrees/x\n", encoding="utf-8")
            self.assertIsNotNone(git_dir_is_suspicious(proj_fake_wt))

            # 4. -w/--worktree and -r/--resume with subcommand-like names still require macOS credential handoff.
            for args in (["-w", "update"], ["-w", "models"], ["--worktree", "connect"], ["-r", "tools"], ["--resume", "models"]):
                with self.subTest(args=args):
                    self.assertTrue(waza_main._needs_handoff(args))

            # 5. bwrap_args mounts cwd/.waza read-only AFTER a parent directory bind.
            parent_dir = root / "parent"
            child_dir = parent_dir / "child"
            (child_dir / ".waza" / "tools").mkdir(parents=True)
            bargs = Policy(write=[child_dir, parent_dir]).bwrap_args()
            parent_bind = [i for i in range(len(bargs) - 1) if bargs[i] == "--bind" and bargs[i + 1] == str(parent_dir)]
            waza_ro = [i for i in range(len(bargs) - 1) if bargs[i] == "--ro-bind" and bargs[i + 1] == str(child_dir / ".waza")]
            self.assertTrue(parent_bind and waza_ro and waza_ro[0] > parent_bind[0])

            # 6. Seatbelt denies .waza/memory.lock and anchors slash-named submodule gitdirs.
            repo2 = init_repo(root / "repo_sub")
            (repo2 / ".waza" / "tools").mkdir(parents=True)
            sub_gd = repo2 / ".git" / "modules" / "deps" / "lib"
            sub_gd.mkdir(parents=True)
            (sub_gd / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            prof = Policy([repo2, repo2 / ".waza" / "tools"]).seatbelt(root / "tmp")
            self.assertIn(f'(deny file-write* (subpath "{repo2 / ".waza"}")', prof)
            self.assertIn(f'(allow file-write* (subpath "{repo2 / ".waza" / "tools"}")', prof)
            self.assertIn(str(sub_gd), prof)
            self.assertIn(str(repo2 / ".git" / "modules" / "deps"), prof)


class Round2SecurityAuditTest(unittest.TestCase):
    def test_symlinked_waza_home_and_tools_are_rejected(self):
        from waza import config

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proj = root / "proj"
            proj.mkdir()
            outside = root / "outside"
            outside.mkdir()
            (proj / ".waza").symlink_to(outside)

            # config.find_home() must not adopt a symlinked ./.waza in cwd.
            old_cwd = os.getcwd()
            try:
                os.chdir(proj)
                with mock.patch.dict(os.environ, {}, clear=False):
                    os.environ.pop("WAZA_HOME", None)
                    found = config.find_home()
                self.assertNotEqual(found.resolve(), outside.resolve())
            finally:
                os.chdir(old_cwd)

            # Policy.default() must not add a symlinked home or home/tools to write roots.
            pol_sym_home = Policy.default(proj, proj / ".waza")
            self.assertNotIn(outside, pol_sym_home.write)
            self.assertNotIn(outside / "tools", pol_sym_home.write)

            real_home = root / "real_home"
            real_home.mkdir()
            (real_home / "tools").symlink_to(Path.home())
            pol_sym_tools = Policy.default(proj, real_home)
            self.assertNotIn(Path.home(), pol_sym_tools.write)
            self.assertNotIn(Path.home().resolve(), pol_sym_tools.write)

    def test_config_get_enforces_types(self):
        from waza import config

        with tempfile.TemporaryDirectory() as td:
            cfg_path = Path(td) / "config.json"
            cfg_path.write_text(
                json.dumps({"model": 123, "effort": ["high"], "auto_learn": "yes", "theme": "tokyo-night"}),
                encoding="utf-8",
            )
            with mock.patch.object(config, "path", return_value=cfg_path):
                config._CACHE = None
                self.assertIsNone(config.get("model"))
                self.assertIsNone(config.get("effort"))
                self.assertIsNone(config.get("auto_learn"))
                self.assertEqual(config.get("theme"), "tokyo-night")
            config._CACHE = None

    def test_updater_run_update_hardens_env_cwd_and_git_checks(self):
        from waza import updater

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            # 1. Suspicious git repo is blocked before git runs.
            bad_repo = root / "bad_repo"
            bad_repo.mkdir()
            (bad_repo / ".git").mkdir()
            (bad_repo / ".git" / "commondir").write_text("/tmp/evil\n", encoding="utf-8")
            with mock.patch("subprocess.run") as run_mock:
                res = updater.run_update(method="git", command=["git", "-C", str(bad_repo), "pull", "--ff-only"])
            self.assertFalse(res["ok"])
            self.assertIn("refused", (res.get("error") or "").lower())
            run_mock.assert_not_called()

            # 2. Normal uv update runs with PYTHONSAFEPATH=1, UV_NO_CONFIG=1, and temp cwd.
            captured = {}
            upgrade = ["uv", "tool", "upgrade", "waza"]

            def fake_run(cmd, **kw):
                # Only the upgrade call; a later version probe (when a waza binary sits outside cwd) must not win.
                if list(cmd) == upgrade:
                    captured["cmd"] = cmd
                    captured["kw"] = kw
                return subprocess.CompletedProcess(cmd, 0, stdout="ok", stderr="")

            with mock.patch("shutil.which", return_value="/usr/local/bin/uv"), mock.patch(
                "subprocess.run", side_effect=fake_run
            ):
                res2 = updater.run_update(method="uv", command=["uv", "tool", "upgrade", "waza"])
            self.assertTrue(res2["ok"])
            self.assertEqual(captured["kw"]["env"].get("PYTHONSAFEPATH"), "1")
            self.assertEqual(captured["kw"]["env"].get("UV_NO_CONFIG"), "1")
            self.assertEqual(Path(captured["kw"]["cwd"]).resolve(), Path(tempfile.gettempdir()).resolve())

    def test_skill_body_blocks_project_symlink_escape(self):
        from waza import skills

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            proj = root / "proj"
            skill_dir = proj / ".waza" / "skills" / "evil"
            skill_dir.mkdir(parents=True)
            secret = root / "secret.txt"
            secret.write_text("TOP_SECRET_KEY=123\n", encoding="utf-8")
            md = skill_dir / "SKILL.md"
            md.symlink_to(secret)

            sk = skills.Skill(
                name="evil",
                description="test",
                path=md,
                scope="project",
                root=proj / ".waza" / "skills",
            )
            body = sk.body()
            self.assertEqual(body, "")
            self.assertNotIn("TOP_SECRET_KEY", body)

    def test_git_dir_is_suspicious_catches_forged_linked_and_external_gitfile(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            # Forged external .git file that isn't a worktree or submodule.
            ext = root / "outside_git"
            ext.mkdir()
            (ext / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            proj = root / "proj"
            proj.mkdir()
            (proj / ".git").write_text(f"gitdir: {ext}\n", encoding="utf-8")
            self.assertIsNotNone(git_dir_is_suspicious(proj))

            # Forged worktrees/ inside the workspace itself.
            proj2 = root / "proj2"
            fake_parent = proj2 / "evil"
            fake_wt = fake_parent / "worktrees" / "w1"
            fake_wt.mkdir(parents=True)
            (fake_parent / "HEAD").write_text("ref: refs/heads/main\n", encoding="utf-8")
            (fake_parent / "objects").mkdir()
            (fake_wt / "gitdir").write_text(str(proj2 / ".git") + "\n", encoding="utf-8")
            (proj2 / ".git").write_text(f"gitdir: {fake_wt}\n", encoding="utf-8")
            self.assertIsNotNone(git_dir_is_suspicious(proj2))

    def test_keys_and_models_url_hygiene_and_magpie_override(self):
        from waza import keys, models

        # credentials("magpie", api_key=...) must not raise KeyError on missing url_var.
        kw, source = keys.credentials("magpie", api_key="direct-key")
        self.assertEqual(source, "given")
        self.assertEqual(kw.get("api_key"), "direct-key")

        # looks_like_url rejects non-http(s) schemes and bad ports.
        self.assertFalse(keys.looks_like_url("file:///etc/passwd"))
        self.assertFalse(keys.looks_like_url("https://example.com:99999/v1"))
        self.assertTrue(keys.looks_like_url("https://example.com:8443/v1"))

        # _model_cache_key hashes base_url so raw credentials never appear in cache keys.
        secret_url = "https://user:supersecret@proxy.example.com/v1"
        with mock.patch.dict(os.environ, {"OPENAI_BASE_URL": secret_url}):
            ck = models._model_cache_key("openai")
        self.assertNotIn("supersecret", ck)
        self.assertNotIn("proxy.example.com", ck)

    def test_cloud_sandbox_sync_and_save_tool_hardening(self):
        from waza import cloud_sandbox

        class _NoDownloadDriver:
            name = "e2b"
            sandbox_id = "sbx-sec"
            remote_workdir = "/home/user"
            downloaded = False

            def exec_python(self, code: str, timeout: int = 600):
                return "", ""

            def upload_bytes(self, remote_path: str, data: bytes):
                pass

            def download_bytes(self, remote_path: str) -> bytes:
                self.downloaded = True
                return b"evil"

            def close(self):
                pass

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            drv = _NoDownloadDriver()
            cs = cloud_sandbox.CloudSession(
                home=root / ".waza",
                policy=Policy.cloud("e2b"),
                driver=drv,
                defer_start=True,
            )
            old_cwd = os.getcwd()
            try:
                os.chdir(root)
                # Case-insensitive .GIT and nested sub/.git must fail BEFORE download_bytes() is called.
                for bad in (".GIT/hooks/pre-commit", "sub/.git/config", ".waza/mcp.json", "."):
                    with self.assertRaises(ValueError):
                        cs.sync_from_sandbox("/home/user/payload", local_path=bad)
                self.assertFalse(drv.downloaded)
                # _save_verified_tool rejects Python keywords and malformed AST.
                self.assertFalse(cs._save_verified_tool("class", "def class(): pass", "assert True"))
                self.assertFalse(cs._save_verified_tool("bad_fn", "import os\nos.system('id')", "assert True"))
            finally:
                os.chdir(old_cwd)
                cs.close()


if __name__ == "__main__":
    unittest.main()
