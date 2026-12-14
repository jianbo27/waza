import os
import stat
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import keys

VARS = [v for spec in keys.PROVIDERS.values() for v in spec["env"]]


class Isolated(unittest.TestCase):
    """A home directory of its own, no provider variables and no SDK login."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        env = mock.patch.dict(os.environ, {"HOME": self.dir.name})
        env.start()
        self.addCleanup(env.stop)
        for v in VARS:
            os.environ.pop(v, None)
        login = mock.patch.object(keys, "logged_in", return_value=False)
        login.start()
        self.addCleanup(login.stop)


class KeysTest(Isolated):
    def test_saved_privately_outside_any_project(self):
        keys.save("openai", "sk-saved-0123456789", "http://127.0.0.1:9/v1")
        path = Path(self.dir.name) / ".config" / "waza" / "keys.json"
        self.assertEqual(keys.path(), path)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertEqual(stat.S_IMODE(path.parent.stat().st_mode), 0o700)
        self.assertEqual(keys.saved("openai"), {"key": "sk-saved-0123456789", "base_url": "http://127.0.0.1:9/v1"})
        self.assertTrue(keys.remove("openai"))
        self.assertFalse(keys.remove("openai"))
        self.assertIsNone(keys.saved("openai"))

    def test_a_damaged_file_reads_as_empty(self):
        keys.path().parent.mkdir(parents=True)
        keys.path().write_text("{not json")
        self.assertEqual(keys.load(), {})
        for bad in ("mock", "Not A Name", ""):
            with self.assertRaises(ValueError):
                keys.save(bad, "k")

    def test_key_and_endpoint_come_from_one_place(self):
        self.assertEqual(keys.credentials("openai"), ({}, None))
        keys.save("openai", "sk-saved-0123456789", "http://saved/v1")
        self.assertEqual(keys.credentials("openai"), ({"api_key": "sk-saved-0123456789", "base_url": "http://saved/v1"}, "saved"))
        # A variable in the environment wins, and the saved key never goes to an endpoint it didn't come with.
        with mock.patch.dict(os.environ, {"OPENAI_BASE_URL": "http://env/v1"}):
            self.assertEqual(keys.credentials("openai"), ({}, "environment"))
        with mock.patch.dict(os.environ, {"OPENAI_API_KEY": "sk-env"}):
            self.assertEqual(keys.credentials("openai"), ({}, "environment"))
        self.assertEqual(keys.credentials("openai", api_key="sk-given"), ({"api_key": "sk-given"}, "given"))

    def test_missing_and_status(self):
        self.assertTrue(keys.missing("openai"))
        self.assertIn("openai: not connected; /connect openai", keys.status("openai"))
        keys.save("anthropic", "sk-ant-api03-abcdefghijklmnop")
        self.assertFalse(keys.missing("anthropic"))
        line = keys.status("anthropic")
        self.assertIn("sk-…op", line)  # enough to tell keys apart, never much of one
        self.assertNotIn("abcdefghijkl", line)
        self.assertIn("https://api.anthropic.com", line)
        with mock.patch.dict(os.environ, {"ANTHROPIC_API_KEY": "sk-ant-env-0123456789"}):
            line = keys.status("anthropic")
            self.assertIn("from the environment (ANTHROPIC_API_KEY)", line)
            self.assertIn("the saved key is not used", line)
        self.assertFalse(keys.missing("mock"))

    def test_presets_and_providers_of_your_own(self):
        self.assertTrue(keys.missing("deepseek"))
        self.assertEqual(keys.credentials("deepseek"), ({}, None))
        keys.save("deepseek", "sk-ds-0123456789abcdef")
        self.assertEqual(
            keys.credentials("deepseek"), ({"api_key": "sk-ds-0123456789abcdef", "base_url": "https://api.deepseek.com"}, "saved")
        )
        with mock.patch.dict(os.environ, {"DEEPSEEK_API_KEY": "sk-env"}):
            self.assertEqual(keys.credentials("deepseek")[0]["api_key"], "sk-env")
        # A server on this computer takes no key; a provider of your own needs its URL.
        self.assertEqual(keys.credentials("ollama"), ({"api_key": "local", "base_url": "http://localhost:11434/v1"}, "preset"))
        self.assertTrue(keys.missing("myllm"))
        keys.save("myllm", None, "http://127.0.0.1:9/v1")
        self.assertEqual(keys.credentials("myllm"), ({"api_key": "local", "base_url": "http://127.0.0.1:9/v1"}, "saved"))
        self.assertEqual(keys.connected(), ["deepseek", "myllm"])
        self.assertEqual(keys.key_var("my-llm.v2"), "MY_LLM_V2_API_KEY")

    def test_a_damaged_file_is_kept_and_a_symlink_refused(self):
        keys.path().parent.mkdir(parents=True)
        keys.path().write_text("{not json")
        keys.save("deepseek", "sk-ds-0123456789abcdef")
        kept = list(keys.path().parent.glob("keys.json.damaged-*"))
        self.assertEqual([p.read_text() for p in kept], ["{not json"])
        self.assertEqual(keys.saved("deepseek")["key"], "sk-ds-0123456789abcdef")
        keys.path().unlink()
        keys.path().symlink_to(Path(self.dir.name) / "elsewhere.json")
        with self.assertRaises(OSError):
            keys.save("deepseek", "sk-x-0123456789abcdef")
        self.assertFalse((Path(self.dir.name) / "elsewhere.json").exists())

    def test_an_environment_key_goes_only_to_its_preset_s_own_url(self):
        with mock.patch.dict(os.environ, {"OPENROUTER_API_KEY": "sk-env-0123456789abcdef", "MYLLM_API_KEY": "sk-env-x"}):
            self.assertEqual(keys.credentials("openrouter")[0]["base_url"], "https://openrouter.ai/api/v1")
            keys.save("openrouter", "sk-saved-0123456789abcd", "https://gateway.example/v1")  # its own URL now
            self.assertEqual(keys.credentials("openrouter")[0]["api_key"], "sk-saved-0123456789abcd")
            keys.save("myllm", None, "http://127.0.0.1:9/v1")  # a provider you named reads no environment
            self.assertEqual(keys.credentials("myllm")[0]["api_key"], "local")

    def test_sub_agents_get_the_key_through_their_environment(self):
        env = keys.child_env("openai", {"api_key": "sk-x", "base_url": "http://e/v1"})
        self.assertEqual(env, {"OPENAI_API_KEY": "sk-x", "OPENAI_BASE_URL": "http://e/v1"})
        self.assertEqual(keys.child_env("anthropic", {}), {})

    def test_empty_anthropic_config_dir_skips_sdk_import(self):
        (Path(self.dir.name) / ".config" / "anthropic").mkdir(parents=True)
        with mock.patch.dict(os.environ, {v: "" for v in keys._ANTHROPIC_LOGIN_ENV}):
            self.assertIsNone(keys._anthropic_config_sig())


try:
    import openai
except ImportError:
    openai = None


class AdapterKeysTest(Isolated):
    def test_anthropic_uses_a_saved_key(self):
        from waza.models import Anthropic

        keys.save("anthropic", "sk-ant-saved-0123456789", "http://127.0.0.1:9")
        model = Anthropic("claude-opus-5-5")
        self.assertEqual(model.client.api_key, "sk-ant-saved-0123456789")
        self.assertEqual(str(model.client.base_url).rstrip("/"), "http://127.0.0.1:9")
        self.assertEqual(model.env(), {})  # sub-agents read keys.json themselves; a saved key never goes in an environment

    @unittest.skipIf(openai is None, "the openai extra is not installed")
    def test_openai_takes_a_key_in_python_or_the_saved_one(self):
        from waza.models import OpenAI

        keys.save("openai", "sk-saved-0123456789", "http://127.0.0.1:9/v1")
        model = OpenAI("m")
        self.assertEqual((model.client.api_key, str(model.client.base_url)), ("sk-saved-0123456789", "http://127.0.0.1:9/v1/"))
        given = OpenAI("m", api_key="sk-given", base_url="http://127.0.0.1:8/v1")
        self.assertEqual((given.client.api_key, given.source), ("sk-given", "given"))
        self.assertEqual(given.env(), {"OPENAI_API_KEY": "sk-given", "OPENAI_BASE_URL": "http://127.0.0.1:8/v1"})


if __name__ == "__main__":
    unittest.main()
