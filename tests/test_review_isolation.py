"""Keeps the test run off the developer's home directory and terminal.

Every test module imports this module before waza. On import it points HOME at a private temporary directory for the
whole process, drops the variables that would redirect waza to the real config or cache (XDG_CONFIG_HOME,
XDG_CACHE_HOME, WAZA_HOME, ...) or force colour output on (FORCE_COLOR, PYTHON_COLORS, CLICOLOR_FORCE; CI sets none of
them, and Python 3.14's argparse and unittest colour their output when they are set), and turns off automatic update
checks. `unittest discover -s tests` imports test
modules as top-level modules and never runs tests/__init__.py, so the import in each module is what makes this work.
"""

import atexit
import os
import pwd
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

_MARK = "WAZA_TEST_HOME"
_UNSET = (
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "WAZA_HOME",
    "WAZA_SKILLS_DIRS",
    "ANTHROPIC_CONFIG_DIR",
    "FORCE_COLOR",
    "PYTHON_COLORS",
    "CLICOLOR_FORCE",
)


def isolate_home() -> Path:
    """Point HOME at a private temporary directory for this process (once) and return it."""
    home = os.environ.get(_MARK)
    if home and os.environ.get("HOME") == home and os.path.isdir(home):
        return Path(home)
    home = tempfile.mkdtemp(prefix="waza-test-home-")
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    for key in _UNSET:
        os.environ.pop(key, None)
    os.environ.update({"HOME": home, _MARK: home, "WAZA_NO_UPDATE_CHECK": "1"})
    return Path(home)


HOME = isolate_home()
TESTS = Path(__file__).resolve().parent


class IsolationTest(unittest.TestCase):
    def test_waza_state_paths_resolve_inside_the_private_home(self):
        from waza import config, models, nsh_host, sandbox, updater

        home = Path.home().resolve()
        self.assertEqual(home, HOME.resolve())
        self.assertNotEqual(home, Path(pwd.getpwuid(os.getuid()).pw_dir).resolve())
        self.assertTrue(updater.disabled())
        for p in (
            config.path(),
            updater.cache_path(),
            models._model_cache_path(),
            sandbox._backend_cache_path(),
            nsh_host._compat_marker(Path(sys.executable), "incompatible"),
        ):
            self.assertTrue(p.resolve().is_relative_to(home), p)

    def test_leaky_tests_leave_home_and_terminal_alone(self):
        # Each module runs alone in a fresh process whose HOME stands in for the developer's: nothing may be written
        # there, and nothing may reach the terminal (the update notice, the classic welcome panel, prompt_toolkit's
        # "Input is not a terminal" warning).
        cases = {
            "test_production_hardening.py": "test_classic_tui_toolbar_fits_80_columns_with_update_and_cached_tokens",
            "test_perf_optimizations.py": "test_classic_tui_streaming_appends_in_place_and_warms_model",
            "test_v060_async_connect_audit.py": "test_nsh_glibc_incompatibility_cached_silently_after_first_warning",
            "test_goal_and_output_fixes.py": "test_wave1_smoothness_regressions",
        }
        with tempfile.TemporaryDirectory() as d:
            procs = {}
            for module, name in cases.items():
                home = Path(d) / module
                home.mkdir()
                env = {k: v for k, v in os.environ.items() if k not in (_MARK, "WAZA_NO_UPDATE_CHECK")}
                env["HOME"] = str(home)
                argv = [sys.executable, "-m", "unittest", "discover", "-s", str(TESTS), "-p", module, "-k", name]
                procs[module] = (
                    home,
                    subprocess.Popen(
                        argv,
                        cwd=TESTS.parent,
                        env=env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                        text=True,
                    ),
                )
            for module, (home, p) in procs.items():
                out, err = p.communicate(timeout=120)
                with self.subTest(module=module):
                    self.assertEqual(p.returncode, 0, err)
                    self.assertIn("Ran 1 test", err)
                    self.assertEqual(out, "")
                    self.assertNotIn("not a terminal", err)
                    self.assertEqual(sorted(str(f.relative_to(home)) for f in home.rglob("*")), [])


if __name__ == "__main__":
    unittest.main()
