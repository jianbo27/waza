"""Regression tests for startup, streaming, RPC coalescing, worker, toolbox, and skills optimizations."""

from __future__ import annotations

import contextlib
import io
import math
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import __main__ as waza_main
from waza import __version__, handoff, rpc, skills, toolbox, tui, worker
from waza.agent import _StreamFilter


class _FakeWsServer:
    def __init__(self):
        self.sent: list[dict] = []
        self._lock = threading.Lock()

    def send(self, obj):
        with self._lock:
            self.sent.append(dict(obj))
        return True


class PerfOptimizationTests(unittest.TestCase):
    def test_entry_version_and_help_fast_paths(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = waza_main.main(["--version"])
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), f"waza {__version__}")

        # CLI startup with a secret env var should skip restart_clean on `--help` and `--version`.
        env = {k: v for k, v in os.environ.items() if not handoff.SECRET.search(k)}
        env["ANTHROPIC_API_KEY"] = "sk-ant-test-0123456789"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        p = subprocess.run([sys.executable, "-m", "waza", "--help"], env=env, capture_output=True, text=True, check=True)
        self.assertIn("usage: waza", p.stdout.lower())

    def test_handoff_has_no_sandbox_import_dependency(self):
        p = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, waza.handoff; print('waza.sandbox' in sys.modules)",
            ],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p.stdout.strip(), "False")

    def test_cli_lazy_imports_magpie(self):
        p = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, waza.cli; print('waza.magpie' in sys.modules, callable(waza.cli.magpie.installed))",
            ],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p.stdout.strip(), "False True")

    def test_worker_module_skips_host_only_imports(self):
        p = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, waza.worker; print('concurrent.futures' in sys.modules, 'logging' in sys.modules, 'subprocess' in sys.modules, 'base64' in sys.modules, 'pickle' in sys.modules)",
            ],
            env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p.stdout.strip(), "False False False False False")

    def test_worker_jsonable_fast_paths_and_edge_cases(self):
        self.assertIsNone(worker.jsonable(None))
        self.assertIs(worker.jsonable(True), True)
        self.assertEqual(worker.jsonable(42), 42)
        self.assertEqual(worker.jsonable("hello"), "hello")
        self.assertEqual(worker.jsonable(3.25), 3.25)
        self.assertEqual(worker.jsonable(math.nan), "nan")
        self.assertEqual(worker.jsonable(math.inf), "inf")
        self.assertEqual(worker.jsonable({"a": [1, 2]}), {"a": [1, 2]})
        self.assertIsInstance(worker.jsonable({1, 2, 3}), str)

    def test_stream_filter_fast_path_matches_split_chunk_semantics(self):
        full = (
            "\n\nHello world!\nSecond line with `inline` code and <tag> text.\n"
            "  ```notpython\nstill prose\n```\n"
            "  ```python\n"
            "x = 1\n"
            "y = 2\n"
            "print(x + y)\n"
            "```\n"
        )
        for step in (1, 2, 3, 5, 13, 64):
            events: list[tuple[str, object]] = []
            sf = _StreamFilter(lambda k, d, ev=events: ev.append((k, d)))
            for i in range(0, len(full), step):
                sf(full[i : i + step])
            sf.finish()
            prose = "".join(str(d) for k, d in events if k == "stream")
            self.assertEqual(
                prose,
                "Hello world!\nSecond line with `inline` code and <tag> text.\n  ```notpython\nstill prose\n```\n",
                f"mismatch for chunk size {step}",
            )
            code_lines = [d["lines"] for k, d in events if k == "stream_code" and isinstance(d, dict)]
            self.assertTrue(code_lines and code_lines[-1] >= 4, f"code_lines={code_lines} for step={step}")
            self.assertEqual(events[-1][0], "stream_end")

    def test_stream_filter_tool_call_detection_across_chunks(self):
        events: list[tuple[str, object]] = []
        sf = _StreamFilter(lambda k, d: events.append((k, d)))
        for ch in ("Thinking\n", "  <to", "ol_c", "all>{\"a\":1}\n</tool_call>\n"):
            sf(ch)
        sf.finish()
        prose = "".join(str(d) for k, d in events if k == "stream")
        self.assertEqual(prose, "Thinking\n")
        self.assertTrue(any(k == "stream_code" for k, _ in events))

    def test_rpc_single_reusable_stream_flush_thread(self):
        srv = _FakeWsServer()
        rui = rpc.RpcUi(srv)
        try:
            # First chunk goes out synchronously (0ms TTFT) without spawning the coalescing worker yet.
            rui.event("stream", "first ")
            self.assertEqual(len(srv.sent), 1)
            self.assertEqual(srv.sent[0], {"type": "stream", "text": "first "})
            self.assertIsNone(rui._stream_worker)

            # Subsequent chunks spawn at most ONE reusable flush thread across multiple windows.
            rui.event("stream", "second ")
            rui.event("stream", "third")
            worker_thread = rui._stream_worker
            self.assertIsNotNone(worker_thread)
            time.sleep(0.06)
            rui.event("stream", " fourth")
            self.assertIs(rui._stream_worker, worker_thread)
            rui._flush_stream(clear=False)
            combined = "".join(m["text"] for m in srv.sent if m.get("type") == "stream")
            self.assertEqual(combined, "first second third fourth")
        finally:
            rui.handle_client_message({"type": "disconnected"})
            if rui._stream_worker is not None:
                rui._stream_worker.join(timeout=1.0)
                self.assertFalse(rui._stream_worker.is_alive())

    def test_classic_tui_streaming_appends_in_place_and_warms_model(self):
        from prompt_toolkit.input import DummyInput
        from prompt_toolkit.output import DummyOutput
        from rich.console import Console
        from waza.agent import Agent
        from waza.models import Mock

        warmed = threading.Event()

        class _WarmModel(Mock):
            def warm(self):
                warmed.set()

        with tempfile.TemporaryDirectory() as d:
            a = Agent(model=_WarmModel(["ok"]), home=Path(d), sandbox=False)
            try:
                classic = tui.Tui(Path(d), input=DummyInput(), output=DummyOutput(), console=Console(file=io.StringIO()))
                classic.banner(a)
                self.assertTrue(warmed.wait(timeout=1.0))

                classic.event("stream", "hello ")
                first_text = classic._stream_text
                self.assertIsNotNone(first_text)
                assert first_text is not None
                classic.event("stream", "world")
                # Same Rich Text instance mutated in place (no O(N^2) rebuild).
                self.assertIs(classic._stream_text, first_text)
                self.assertEqual(first_text.plain, "hello world")
                classic._stop_stream()
                self.assertIsNone(classic._stream_text)
            finally:
                a.close()

    def test_toolbox_stats_returns_isolated_copy(self):
        with tempfile.TemporaryDirectory() as d:
            tb = toolbox.Toolbox(Path(d))
            tb._update(lambda s: s.update({"alpha": {"uses": 3, "fails": 0}, "_seen": [{"task": "t", "marks": ["a"]}]}))
            s1 = tb.stats()
            s1["alpha"]["uses"] = 999
            s1["_seen"][0]["task"] = "mutated"
            s2 = tb.stats()
            self.assertEqual(s2["alpha"]["uses"], 3)
            self.assertEqual(s2["_seen"][0]["task"], "t")

    def test_skills_single_pass_discover_and_symlink_protection(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            proj_skills = root / "proj" / ".waza" / "skills"
            (proj_skills / "good").mkdir(parents=True)
            (proj_skills / "good" / "SKILL.md").write_text("---\nname: good\ndescription: Good skill\n---\nBody")
            outside = root / "secret.md"
            outside.write_text("---\nname: escaped\ndescription: Outside\n---\nSecret")
            (proj_skills / "escape.md").symlink_to(outside)

            found = skills.discover(cwd=root / "proj", home=root / "empty-home")
            names = [s.name for s in found]
            self.assertIn("good", names)
            self.assertNotIn("escaped", names)

    def test_lazy_imports_nsh_host_cli_and_worker_session_boundary(self):
        env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
        # 1. Importing waza.nsh_host must not pull in urllib.request, tarfile, or waza.sandbox.
        p1 = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, waza.nsh_host; print('urllib.request' in sys.modules, 'tarfile' in sys.modules, 'waza.sandbox' in sys.modules)",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p1.stdout.strip(), "False False False")

        # 2. Importing waza.cli must not eagerly pull in waza.agent or waza.toolbox, while lazy attrs still resolve.
        p2 = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, waza.cli; pre = ('waza.agent' in sys.modules, 'waza.toolbox' in sys.modules); "
                "ok = callable(waza.cli.Agent) and callable(waza.cli.Toolbox) and callable(waza.cli.extract); "
                "print(pre, ok)",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p2.stdout.strip(), "(False, False) True")

        # 3. Worker subprocess imports waza.worker + waza._session without loading waza.agent.
        p3 = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys, waza.worker; from waza._session import BUILTIN, Session; "
                "print('waza.agent' in sys.modules, 'sh' in BUILTIN, callable(Session))",
            ],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(p3.stdout.strip(), "False True True")

    def test_entry_needs_handoff_skips_non_worker_commands(self):
        self.assertFalse(waza_main._needs_handoff(["--help"]))
        self.assertFalse(waza_main._needs_handoff(["-h"]))
        self.assertFalse(waza_main._needs_handoff(["models"]))
        self.assertFalse(waza_main._needs_handoff(["update", "--check"]))
        self.assertFalse(waza_main._needs_handoff(["connect"]))
        self.assertFalse(waza_main._needs_handoff(["disconnect", "openai"]))
        self.assertFalse(waza_main._needs_handoff(["tools"]))
        self.assertFalse(waza_main._needs_handoff(["tools", "show", "foo"]))
        self.assertFalse(waza_main._needs_handoff(["--home", "/tmp/h", "tools"]))
        # Code-executing invocations must still hand off credentials cleanly.
        self.assertTrue(waza_main._needs_handoff([]))
        self.assertTrue(waza_main._needs_handoff(["-p", "hi"]))
        self.assertTrue(waza_main._needs_handoff(["tools", "test"]))
        self.assertTrue(waza_main._needs_handoff(["mcp"]))

    def test_scan_workspace_files_fast_gitignore_and_fallback(self):
        from unittest import mock
        from waza import _ignore, cli

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".git").mkdir()
            (root / ".git" / "index").write_bytes(b"DIRC")
            (root / ".gitignore").write_text("*.log\n/ignored_dir/\nbuild_out/\n", encoding="utf-8")
            (root / ".github" / "workflows").mkdir(parents=True)
            (root / ".github" / "workflows" / "ci.yml").write_text("name: ci\n", encoding="utf-8")
            (root / "keep.py").write_text("x = 1\n", encoding="utf-8")
            (root / "drop.log").write_text("noise\n", encoding="utf-8")
            (root / "ignored_dir").mkdir()
            (root / "ignored_dir" / "a.py").write_text("x = 2\n", encoding="utf-8")
            (root / "sub" / "build_out").mkdir(parents=True)
            (root / "sub" / "build_out" / "gen.py").write_text("x = 3\n", encoding="utf-8")
            (root / "sub" / "ok.py").write_text("x = 4\n", encoding="utf-8")

            cli._SCAN_FILES_CACHE.clear()
            _ignore._MATCHER_CACHE.clear()
            with mock.patch("waza.cli.subprocess.run", side_effect=AssertionError("git subprocess should not run")):
                found = cli._scan_workspace_files(root, force=True)
            self.assertIn(".gitignore", found)
            self.assertIn(".github/workflows/ci.yml", found)
            self.assertIn("keep.py", found)
            self.assertIn("sub/ok.py", found)
            self.assertNotIn("drop.log", found)
            self.assertNotIn("ignored_dir/a.py", found)
            self.assertNotIn("sub/build_out/gen.py", found)

            # Negation rule bails cleanly to git fallback (load_matcher returns None).
            old_st = os.stat(root / ".gitignore")
            (root / ".gitignore").write_text("*.log\n!keep.log\n", encoding="utf-8")
            os.utime(root / ".gitignore", ns=(old_st.st_atime_ns, old_st.st_mtime_ns + 2_000_000))
            self.assertIsNone(_ignore.load_matcher(str(root)))

            # Nested .gitignore triggers fallback (_scan_files_fast returns None).
            (root / ".gitignore").write_text("*.log\n", encoding="utf-8")
            os.utime(root / ".gitignore", ns=(old_st.st_atime_ns, old_st.st_mtime_ns + 4_000_000))
            (root / "sub" / ".gitignore").write_text("*.tmp\n", encoding="utf-8")
            m = _ignore.load_matcher(str(root))
            self.assertIsNotNone(m)
            self.assertIsNone(cli._scan_files_fast(str(root), 800, include_dotfiles=True, matcher=m))

    def test_grep_in_process_fast_path_skips_rg_subprocess(self):
        from unittest import mock
        from waza.agent import grep

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".gitignore").write_text("ignored.py\n", encoding="utf-8")
            (root / "alpha.py").write_text("first = 1\ndef target_fn():\n    return 'target_fn'\n", encoding="utf-8")
            (root / "ignored.py").write_text("def target_fn(): pass\n", encoding="utf-8")
            (root / "bin.dat").write_bytes(b"\x00target_fn\x00")

            with mock.patch("subprocess.run", side_effect=AssertionError("rg subprocess should not run for small trees")):
                # Directory fast path respects .gitignore and skips binaries, emits each matching line once.
                res = str(grep("target_fn", path=root))
                self.assertIn("alpha.py:2:def target_fn():", res)
                self.assertIn("alpha.py:3:    return 'target_fn'", res)
                self.assertNotIn("ignored.py", res)
                self.assertNotIn("bin.dat", res)

                # Single-file fast path + case-insensitive + context lines.
                res_file = str(grep("TARGET_FN", path=root / "alpha.py", ignore_case=True, context=1))
                self.assertIn(":2:def target_fn():", res_file)
                self.assertIn("-1-first = 1", res_file)

    def test_save_session_skips_redundant_disk_reads_when_namespace_cached(self):
        from unittest import mock
        from waza import sessions
        from waza.agent import Agent
        from waza.models import Mock

        with tempfile.TemporaryDirectory() as d:
            home = Path(d)
            ag = Agent(model=Mock(["ok"]), home=home, sandbox=False)
            try:
                ag.messages = [{"role": "user", "content": "hello"}, {"role": "assistant", "content": "hi"}]
                ag.save_session(include_namespace=False)
                # Subsequent saves without namespace snapshot must NOT re-read the session JSON from disk.
                with mock.patch("waza.sessions.load", wraps=sessions.load) as spy:
                    ag.save_session(include_namespace=False)
                    ag.save_session(include_namespace=False)
                    self.assertEqual(spy.call_count, 0)
            finally:
                ag.close()

    def test_ws_recv_fast_path_single_masked_and_fragmented_frames(self):
        import socket
        import struct

        s1, s2 = socket.socketpair()
        try:
            # 1. Unmasked single frame (server -> client hot path)
            rpc._ws_send(s1, "hello fast path")
            self.assertEqual(rpc._ws_recv(s2), "hello fast path")

            # 2. Masked client -> server frame (>= 8 bytes and < 8 bytes)
            for msg in ("hi!", '{"type":"key","text":"abcdef0123456789"}'):
                raw = msg.encode("utf-8")
                mask = b"\x37\xfa\x21\x3d"
                masked = bytes(raw[i] ^ mask[i & 3] for i in range(len(raw)))
                hdr = struct.pack("!BB", 0x81, 0x80 | len(raw)) + mask
                s1.sendall(hdr + masked)
                self.assertEqual(rpc._ws_recv(s2), msg)

            # 3. Fragmented 2-frame message
            p1, p2 = b"part-one-", b"part-two"
            s1.sendall(struct.pack("!BB", 0x01, len(p1)) + p1)
            s1.sendall(struct.pack("!BB", 0x80, len(p2)) + p2)
            self.assertEqual(rpc._ws_recv(s2), "part-one-part-two")
        finally:
            s1.close()
            s2.close()

    def test_find_files_fast_paths_and_gitignore(self):
        from waza.agent import find_files

        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            (root / ".gitignore").write_text("ignored_dir/\n*.tmp\n", encoding="utf-8")
            (root / "a.py").write_text("1", encoding="utf-8")
            (root / "notes.md").write_text("hi", encoding="utf-8")
            (root / "drop.tmp").write_text("x", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "b.py").write_text("2", encoding="utf-8")
            (root / "ignored_dir").mkdir()
            (root / "ignored_dir" / "c.py").write_text("3", encoding="utf-8")

            py_files = str(find_files("*.py", path=root))
            self.assertEqual(py_files.splitlines(), ["a.py", "sub/b.py"])

            all_files = str(find_files("*", path=root))
            self.assertIn("notes.md", all_files)
            self.assertNotIn("drop.tmp", all_files)
            self.assertNotIn("ignored_dir", all_files)

            sub_files = str(find_files("sub/*.py", path=root))
            self.assertEqual(sub_files, "sub/b.py")

    def test_clean_output_cr_folding_and_repeat_compression(self):
        from waza.agent import clean_output

        raw = "\x1b[32mstep 1\x1b[0m\r\x1b[32mdone 1\x1b[0m\r\n" + "same\n" * 5 + "a\rb\r\r\n\r\r\nend"
        cleaned = clean_output(raw)
        self.assertEqual(cleaned.splitlines(), ["done 1", "same", "… (repeated 4 more times)", "b", "", "end"])

    def test_repl_defers_linecache_until_def_or_error(self):
        import linecache
        from waza.repl import Repl

        linecache.cache.pop("<block 1>", None)
        r = Repl(timeout=5)
        try:
            r.run("x = 1 + 2")
            self.assertNotIn("<block 1>", linecache.cache)
            # Errors still populate linecache so tracebacks show source lines.
            out = r.run("1 / 0")
            self.assertIn("ZeroDivisionError", out)
            self.assertIn("<block 2>", linecache.cache)
            # Function defs populate linecache so inspect.getsource works.
            r.run("def helper(n):\n    return n * 2")
            self.assertIn("<block 3>", linecache.cache)
        finally:
            r.close()

    def test_compact_inventory_fast_peek_matches_expected_format(self):
        from waza import compact

        ns = {
            "__name__": "__waza__",
            "count": 42,
            "ratio": 0.5,
            "flag": True,
            "short": "hello",
            "long_s": "a" * 100,
            "nums": [1, 2, 3, 4, 5, 6],
            "mapping": {"k1": 1, "k2": 2},
        }
        inv = compact.inventory(ns, skip=set())
        self.assertIn("count: int = 42", inv)
        self.assertIn("short: str, 5 chars = 'hello'", inv)
        self.assertIn("long_s: str, 100 chars =", inv)
        self.assertIn("nums: list, 6 items =", inv)
        self.assertIn("mapping: dict, 2 items =", inv)

    def test_worker_persistent_spawner_runs_on_reusable_daemon_thread(self):
        # Regression test for Linux bwrap --die-with-parent (PR_SET_PDEATHSIG binds to spawning OS thread).
        t1 = worker._spawn_on_persistent_thread(threading.current_thread)
        t2 = worker._spawn_on_persistent_thread(threading.current_thread)
        self.assertIs(t1, t2)
        self.assertTrue(t1.daemon)
        self.assertTrue(t1.is_alive())
        self.assertIsNot(t1, threading.current_thread())
        with self.assertRaises(RuntimeError):
            worker._spawn_on_persistent_thread(lambda: (_ for _ in ()).throw(RuntimeError("boom")))


if __name__ == "__main__":
    unittest.main()
