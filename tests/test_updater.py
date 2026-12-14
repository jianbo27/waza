"""Tests for waza.updater, /update, `waza update`, and timely TUI update notifications."""

from __future__ import annotations

import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import cli, rpc, tui, updater


class _FakeUi:
    def __init__(self, lines=None, interactive=True):
        self.lines = list(lines or [])
        self.interactive = interactive
        self.messages: list[tuple[str, str]] = []
        self.notified: list[tuple[dict | None, bool]] = []
        self.busy_calls: list[bool] = []

    def say(self, text):
        self.messages.append(("say", str(text)))

    def dim(self, text):
        self.messages.append(("dim", str(text)))

    def warn(self, text):
        self.messages.append(("warn", str(text)))

    def line(self, prompt):
        return self.lines.pop(0) if self.lines else ""

    def set_busy(self, busy):
        self.busy_calls.append(bool(busy))

    def event(self, kind, data):
        pass

    def notify_update(self, info, *, silent=False):
        self.notified.append((info, silent))


class _FakeWsServer:
    def __init__(self):
        self.sent: list[dict] = []

    def send(self, obj):
        self.sent.append(obj)
        return True


class UpdaterTests(unittest.TestCase):
    def test_version_parsing_and_comparison(self):
        self.assertEqual(updater.parse_version("0.8.0"), (0, 8, 0, 0, 4, 0, 0))
        self.assertEqual(updater.parse_version("v0.0.1"), (0, 0, 1, 0, 4, 0, 0))
        self.assertEqual(updater.parse_version("v0.0.1.1"), (0, 0, 1, 1, 4, 0, 0))
        self.assertEqual(updater.parse_version("0.0.1.1.post1"), (0, 0, 1, 1, 4, 0, 1))
        self.assertTrue(updater.is_newer("0.0.1.post1", "0.0.1"))
        self.assertTrue(updater.is_newer("0.0.1.1", "0.0.1.post1"))
        self.assertTrue(updater.is_newer("0.0.1.1.post1", "0.0.1.1"))
        self.assertTrue(updater.is_newer("0.0.1.2", "0.0.1.1.post1"))
        self.assertTrue(updater.is_newer("0.0.2", "0.0.1.9"))
        self.assertTrue(updater.is_newer("0.1.0.1", "0.1.0"))
        self.assertFalse(updater.is_prerelease("0.0.1.post1"))
        self.assertTrue(updater.is_prerelease("0.0.2rc1"))
        self.assertTrue(updater.is_newer("0.9.0", "0.8.0"))
        self.assertTrue(updater.is_newer("0.9.0", "0.9.0rc1"))
        self.assertTrue(updater.is_newer("0.9.0rc2", "0.9.0b1"))
        self.assertFalse(updater.is_newer("0.0.1.1", "0.0.1.1"))
        self.assertFalse(updater.is_newer("0.0.1", "0.0.1.1"))
        self.assertFalse(updater.is_newer("0.8.0", "0.8.0"))
        self.assertFalse(updater.is_newer("0.7.9", "0.8.0"))
        self.assertTrue(updater.is_ahead("0.8.0", "0.9.0"))
        self.assertIsNone(updater.parse_version("not-a-version"))
        self.assertFalse(updater.is_newer("bad", "0.8.0"))

    def test_detect_install_methods(self):
        self.assertEqual(
            updater.detect_install("/opt/homebrew/Cellar/waza/0.8.0/libexec/bin/python", "/opt/homebrew/Cellar/waza/0.8.0/lib/waza/updater.py")[:2],
            ("homebrew", ["brew", "upgrade", "waza"]),
        )
        self.assertEqual(
            updater.detect_install("/Users/me/.local/share/uv/tools/waza/bin/python", "/Users/me/.local/share/uv/tools/waza/lib/waza/updater.py")[:2],
            ("uv", ["uv", "tool", "upgrade", "waza"]),
        )
        self.assertEqual(
            updater.detect_install("/Users/me/.local/pipx/venvs/waza/bin/python", "/Users/me/.local/pipx/venvs/waza/lib/waza/updater.py")[:2],
            ("pipx", ["pipx", "upgrade", "waza"]),
        )
        # Current repo checkout detects as git
        method, cmd, _ = updater.detect_install("/usr/bin/python3", str(Path(updater.__file__).resolve()))
        self.assertEqual(method, "git")
        self.assertEqual(cmd[:2], ["git", "-C"])

    def test_check_latest_caches_and_respects_github_fallback(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": d}, clear=False):
                os.environ.pop("WAZA_NO_UPDATE_CHECK", None)
                with (
                    mock.patch.object(updater, "_fetch_from_pypi", side_effect=OSError("pypi down")),
                    mock.patch.object(
                        updater,
                        "_fetch_from_github",
                        return_value={
                            "latest": "9.9.9",
                            "release_url": "https://github.com/jianbo27/waza/releases/tag/v9.9.9",
                            "source": "github",
                            "notes": "Major speed boost",
                        },
                    ) as gh_mock,
                ):
                    r1 = updater.check_latest(force=False, current="0.8.0")
                    self.assertTrue(r1["has_update"])
                    self.assertEqual(r1["latest"], "9.9.9")
                    self.assertEqual(r1["source"], "github")
                    self.assertFalse(r1["from_cache"])
                    self.assertEqual(gh_mock.call_count, 1)

                    # Second call hits disk cache without network
                    r2 = updater.check_latest(force=False, current="0.8.0")
                    self.assertTrue(r2["from_cache"])
                    self.assertEqual(r2["latest"], "9.9.9")
                    self.assertEqual(gh_mock.call_count, 1)

                    # Instant cache-only lookup finds it
                    c = updater.cached_update(current="0.8.0")
                    self.assertIsNotNone(c)
                    assert c is not None
                    self.assertEqual(c["latest"], "9.9.9")

                    # Opt-out disables cached_update
                    with mock.patch.dict(os.environ, {"WAZA_NO_UPDATE_CHECK": "1"}):
                        self.assertIsNone(updater.cached_update(current="0.8.0"))

    def test_pypi_skips_prerelease_for_stable_users(self):
        payload = {
            "info": {"version": "1.0.0rc1", "release_url": "https://pypi.org/project/waza/1.0.0rc1/"},
            "releases": {
                "0.8.0": [{"yanked": False}],
                "0.9.0": [{"yanked": False}],
                "0.9.5": [{"yanked": True}],
                "1.0.0rc1": [{"yanked": False}],
            },
        }
        with mock.patch.object(updater, "_http_json", return_value=payload):
            out = updater._fetch_from_pypi(include_pre=False)
            self.assertEqual(out["latest"], "0.9.0")
            out_pre = updater._fetch_from_pypi(include_pre=True)
            self.assertEqual(out_pre["latest"], "1.0.0rc1")

    def test_check_async_notifies_without_duplicates(self):
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.dict(os.environ, {"XDG_CACHE_HOME": d}, clear=False):
                os.environ.pop("WAZA_NO_UPDATE_CHECK", None)
                got: list[dict] = []
                ev = threading.Event()

                def _cb(info):
                    got.append(info)
                    ev.set()

                with mock.patch.object(
                    updater,
                    "_fetch_latest",
                    return_value={"latest": "9.1.0", "release_url": "https://example.com", "source": "pypi", "notes": ""},
                ):
                    t = updater.check_async(_cb, current="0.8.0")
                    self.assertIsNotNone(t)
                    self.assertTrue(ev.wait(timeout=3.0))
                    if t is not None:
                        t.join(timeout=3.0)
                self.assertEqual([g["latest"] for g in got], ["9.1.0"])

                # Fresh cache triggers immediate sync notification and spawns no thread
                got2: list[dict] = []
                t2 = updater.check_async(got2.append, current="0.8.0")
                self.assertIsNone(t2)
                self.assertEqual([g["latest"] for g in got2], ["9.1.0"])
                self.assertTrue(got2[0]["from_cache"])

    def test_run_update_guards_dirty_git_checkout(self):
        with tempfile.TemporaryDirectory() as d:
            repo = Path(d)
            fake_dirty = subprocess.CompletedProcess(["git"], 0, stdout=" M foo.py\n", stderr="")
            with mock.patch("subprocess.run", return_value=fake_dirty):
                res = updater.run_update(method="git", command=["git", "-C", str(repo), "pull", "--ff-only"])
            self.assertFalse(res["ok"])
            self.assertIn("uncommitted changes", res["error"] or "")

    def test_update_cmd_check_cancel_and_now(self):
        fake_check = {
            "current": "0.8.0",
            "latest": "0.9.0",
            "has_update": True,
            "ahead": False,
            "release_url": "https://github.com/jianbo27/waza/releases/tag/v0.9.0",
            "source": "pypi",
            "notes": "Faster startup",
            "error": None,
            "from_cache": False,
            "method": "homebrew",
            "command": ["brew", "upgrade", "waza"],
            "command_display": "brew upgrade waza",
        }
        with mock.patch.object(updater, "check_latest", return_value=fake_check):
            # /update check does not run_update
            ui_check = _FakeUi()
            with mock.patch.object(updater, "run_update") as run_mock:
                rc = cli.update_cmd(ui_check, "check")
            self.assertEqual(rc, 0)
            run_mock.assert_not_called()
            self.assertTrue(any("0.8.0 → 0.9.0" in m for _, m in ui_check.messages))

            # /update interactive cancel on "n"
            ui_cancel = _FakeUi(lines=["n"], interactive=True)
            with mock.patch.object(updater, "run_update") as run_mock:
                rc = cli.update_cmd(ui_cancel, "")
            self.assertEqual(rc, 0)
            run_mock.assert_not_called()
            self.assertTrue(any("cancelled" in m for _, m in ui_cancel.messages))

            # /update now installs immediately and clears notification badge
            ui_now = _FakeUi(interactive=True)
            with mock.patch.object(
                updater,
                "run_update",
                return_value={"ok": True, "method": "homebrew", "command": "brew upgrade waza", "output": "", "new_version": "0.9.0", "error": None},
            ) as run_mock:
                rc = cli.update_cmd(ui_now, "now")
            self.assertEqual(rc, 0)
            run_mock.assert_called_once()
            self.assertTrue(any("updated waza to 0.9.0" in m for _, m in ui_now.messages))
            self.assertEqual(ui_now.notified[-1][0], None)

    def test_rpc_ui_and_classic_tui_update_notifications(self):
        # RpcUi pushes updateLatest, updateCommand, and updateNotes in status + toast when non-silent
        srv = _FakeWsServer()
        rui = rpc.RpcUi(srv)
        rui.notify_update(
            {
                "latest": "9.2.0",
                "current": "0.8.0",
                "command_display": "brew upgrade waza",
                "notes": "Faster startup and live welcome update banner",
            },
            silent=False,
        )
        self.assertEqual(rui._update_latest, "9.2.0")
        self.assertEqual(rui._update_command, "brew upgrade waza")
        self.assertEqual(rui._update_notes, "Faster startup and live welcome update banner")
        self.assertTrue(
            any(
                m.get("type") == "status"
                and m.get("updateLatest") == "9.2.0"
                and m.get("updateCommand") == "brew upgrade waza"
                and m.get("updateNotes") == "Faster startup and live welcome update banner"
                for m in srv.sent
            )
        )
        self.assertTrue(any(m.get("type") == "toast" and "9.2.0" in m.get("text", "") for m in srv.sent))

        # Clearing update clears all update status fields without firing a toast
        srv.sent.clear()
        rui.notify_update(None)
        self.assertEqual(rui._update_latest, "")
        self.assertEqual(rui._update_command, "")
        self.assertEqual(rui._update_notes, "")
        self.assertTrue(
            any(
                m.get("type") == "status"
                and m.get("updateLatest") == ""
                and m.get("updateCommand") == ""
                and m.get("updateNotes") == ""
                for m in srv.sent
            )
        )
        self.assertFalse(any(m.get("type") == "toast" for m in srv.sent))

        # Classic TUI: cold-cache update prints once on welcome screen, deduplicates repeats,
        # stays quiet when silent=True or once conversation has messages, and updates toolbar.
        with tempfile.TemporaryDirectory() as d:
            from prompt_toolkit.input import DummyInput
            from prompt_toolkit.output import DummyOutput
            from waza.agent import Agent

            a = Agent(model=lambda *_, **__: "ok", home=Path(d), sandbox=False)
            try:
                classic = tui.Tui(Path(d), input=DummyInput(), output=DummyOutput())
                classic.attach(a)
                classic._term_width = 140
                with mock.patch.object(classic, "_print_update_notice") as notice_mock:
                    classic.notify_update(
                        {"latest": "9.2.0", "current": "0.8.0", "command_display": "brew upgrade waza"},
                        silent=False,
                    )
                    self.assertEqual(notice_mock.call_count, 1)
                    notice_mock.assert_called_with("9.2.0", "brew upgrade waza")

                    # Duplicate notification for same version does not re-print
                    classic.notify_update(
                        {"latest": "9.2.0", "current": "0.8.0", "command_display": "brew upgrade waza"},
                        silent=False,
                    )
                    self.assertEqual(notice_mock.call_count, 1)

                    # silent=True (already rendered in banner) does not print a second notice
                    classic.notify_update({"latest": "9.3.0", "current": "0.8.0"}, silent=True)
                    self.assertEqual(notice_mock.call_count, 1)

                    # Once user has started chatting, do not print welcome notice mid-chat
                    a.messages.append({"role": "user", "content": "hi"})
                    classic.notify_update({"latest": "9.4.0", "current": "0.8.0"}, silent=False)
                    self.assertEqual(notice_mock.call_count, 1)

                bar_txt = "".join(txt for _, txt in classic.toolbar())
                self.assertIn("9.4.0", bar_txt)
                self.assertIn("/update", bar_txt)

                # Clearing resets state
                classic.notify_update(None)
                self.assertEqual(classic._update_latest, "")
                self.assertEqual(classic._update_command, "")
                self.assertEqual(classic._update_announced, "")
            finally:
                a.close()

    def test_cli_main_update_check_subcommand(self):
        import contextlib
        import io

        fake_check = {
            "current": "0.8.0",
            "latest": "0.8.0",
            "has_update": False,
            "ahead": False,
            "release_url": updater.RELEASES_PAGE,
            "source": "pypi",
            "notes": "",
            "error": None,
            "from_cache": False,
            "method": "pip",
            "command": ["pip"],
            "command_display": "pip install -U waza",
        }
        buf = io.StringIO()
        with mock.patch.object(updater, "check_latest", return_value=fake_check), contextlib.redirect_stdout(buf):
            rc = cli.main(["update", "--check"])
        self.assertEqual(rc, 0)
        self.assertIn("up to date", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
