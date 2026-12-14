import base64
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

import test_review_isolation  # noqa: F401 - private HOME for the test run

from waza import cli, mcp_client, memory, models, sandbox, sessions
from waza.agent import Agent


# Minimal valid 1x1 transparent PNG.
_TINY_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)


class _UI:
    interactive = True

    def __init__(self):
        self.said: list[str] = []
        self.warned: list[str] = []
        self.dimmed: list[str] = []
        self.events: list[tuple[str, object]] = []

    def say(self, msg):
        self.said.append(str(msg))

    def warn(self, msg):
        self.warned.append(str(msg))

    def dim(self, msg):
        self.dimmed.append(str(msg))

    def event(self, kind, data):
        self.events.append((kind, data))


class MultimodalImageTests(unittest.TestCase):
    def test_at_mention_image_and_provider_normalization(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            img = root / "ui.png"
            img.write_bytes(_TINY_PNG)
            bad = root / "fake.png"
            bad.write_bytes(b"not a png at all")
            sym = root / "link.png"
            sym.symlink_to(img)

            expanded, attached, warns, imgs = cli.expand_at_mentions_full("check @ui.png and @fake.png and @link.png", cwd=root)
            self.assertIn("ui.png (image)", attached)
            self.assertEqual(len(imgs), 1)
            self.assertEqual(imgs[0]["type"], "image")
            self.assertEqual(imgs[0]["source"]["media_type"], "image/png")
            self.assertTrue(any("unsupported or corrupt" in w for w in warns))
            self.assertTrue(any("symlink" in w for w in warns))
            self.assertIn("@ui.png", expanded)

            # Provider normalization: Anthropic strips _label/_bytes; OpenAI converts to image_url data URI.
            raw_msgs = [{"role": "user", "content": [{"type": "text", "text": "describe"}, imgs[0]]}]
            anth = models._normalize_anthropic_messages(raw_msgs)
            self.assertEqual(set(anth[0]["content"][1].keys()), {"type", "source"})

            oai = models._normalize_openai_messages(raw_msgs)
            img_part = oai[0]["content"][1]
            self.assertEqual(img_part["type"], "image_url")
            self.assertTrue(img_part["image_url"]["url"].startswith("data:image/png;base64,"))

            # Session serialization replaces base64 blob with compact text placeholder.
            ser = sessions.serialize_content(raw_msgs[0]["content"])
            self.assertEqual(ser[1]["type"], "text")
            self.assertIn("[attached image: ui.png", ser[1]["text"])
            self.assertNotIn("iVBORw0KGgo", json.dumps(ser))

    def test_dragged_image_paths_and_rpc_direct_clipboard_paste(self):
        from waza import rpc

        self.assertNotIn("/image", cli.COMMANDS)
        seen_contents: list[object] = []

        def fake_model(messages):
            seen_contents.append(messages[-1]["content"])
            return "Looks like a 1x1 PNG."

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spaced = root / "Screen Shot 1.png"
            spaced.write_bytes(_TINY_PNG)
            # Backslash-escaped macOS Terminal drag-drop in prose attaches image without mangling user text
            escaped = str(spaced).replace(" ", "\\ ")
            prompt, attached, warns, imgs = cli.expand_at_mentions_full(f"{escaped} what color is this?", cwd=root)
            self.assertEqual(warns, [])
            self.assertEqual(len(imgs), 1)
            self.assertIn("Screen Shot 1.png (image)", attached)
            self.assertEqual(prompt, f"{escaped} what color is this?")

            # Dropping ONLY an image path supplies a clean default prompt
            prompt_only, _, _, imgs_only = cli.expand_at_mentions_full(f"'{spaced}'", cwd=root)
            self.assertEqual(len(imgs_only), 1)
            self.assertIn("Inspect the attached image", prompt_only)

            # Direct Ctrl+V clipboard paste via RpcUi stages image -> consumed on run_task
            sent: list[dict] = []

            class _Srv:
                def send(self, msg):
                    sent.append(msg)
                    return True

            agent = Agent(model=fake_model, home=root / ".waza", learn=False, sandbox=None)
            try:
                ui = rpc.RpcUi(_Srv(), home=root / ".waza")
                ui.attach(agent)
                fake_blk = {
                    "type": "image",
                    "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(_TINY_PNG).decode("ascii")},
                    "_label": "clipboard.png",
                    "_bytes": len(_TINY_PNG),
                }
                with (
                    mock.patch.object(cli, "_read_clipboard_image", return_value=(fake_blk, None)),
                    mock.patch.object(cli, "_read_clipboard_text", return_value=None),
                ):
                    ui.handle_client_message({"type": "paste_image"})
                    # Wait briefly for paste daemon thread
                    import time

                    for _ in range(50):
                        if any(m.get("type") == "staged_images" for m in sent):
                            break
                        time.sleep(0.01)
                staged_msgs = [m for m in sent if m.get("type") == "staged_images"]
                self.assertTrue(staged_msgs)
                self.assertEqual(len(staged_msgs[-1]["images"]), 1)

                cli.run_task(agent, ui, "explain this screenshot")
                self.assertEqual(len(seen_contents), 1)
                c = seen_contents[0]
                self.assertIsInstance(c, list)
                assert isinstance(c, list)
                self.assertEqual(c[0]["type"], "text")
                self.assertIn("explain this screenshot", c[0]["text"])
                self.assertEqual(c[1]["type"], "image")
                self.assertEqual(c[1]["source"]["media_type"], "image/png")

                # When clipboard holds text instead of image, Ctrl+V falls back to paste_text
                sent.clear()
                with (
                    mock.patch.object(cli, "_read_clipboard_image", return_value=(None, "no image")),
                    mock.patch.object(cli, "_read_clipboard_text", return_value="hello clipboard"),
                ):
                    ui.handle_client_message({"type": "paste_image"})
                    for _ in range(50):
                        if any(m.get("type") == "paste_text" for m in sent):
                            break
                        time.sleep(0.01)
                self.assertIn({"type": "paste_text", "text": "hello clipboard"}, sent)
            finally:
                agent.close()


class PersistentMemoryTests(unittest.TestCase):
    def test_project_and_global_memory_lifecycle_and_prompt_injection(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            home = root / ".waza"
            fake_global = root / "global_cfg" / "memory.json"
            with mock.patch.object(memory, "global_path", return_value=fake_global):
                agent = Agent(model=lambda m: "ok", home=home, learn=False, sandbox=None)
                try:
                    ui = _UI()
                    cli.command(agent, ui, "/memory add Always run uv run pytest before committing")
                    cli.command(agent, ui, "/memory global Prefer concise Chinese explanations")
                    # Deduplication check
                    _, created_dup = memory.add(home, "always run uv run pytest before committing", scope="project")
                    self.assertFalse(created_dup)

                    self.assertIn("Always run uv run pytest", agent.system)
                    self.assertIn("Prefer concise Chinese explanations", agent.system)
                    self.assertIn(".waza/memory.json", sandbox.PROTECTED)

                    # Search and recall/remember host tools
                    out, _, _ = agent.session.run("print(recall('pytest'))")
                    self.assertIn("[p1]", out)
                    out2, _, _ = agent.session.run("print(remember('Use dataclasses for DTOs'))")
                    self.assertIn("remembered [p2]", out2)

                    # Remove by scoped id
                    cli.command(agent, ui, "/memory rm g1")
                    self.assertNotIn("Prefer concise Chinese explanations", agent.system)
                    self.assertEqual(len(memory.load(home, "global")), 0)

                    # Fresh Agent instance loads persisted project memory automatically
                    agent2 = Agent(model=lambda m: "ok", home=home, learn=False, sandbox=None)
                    try:
                        self.assertIn("Use dataclasses for DTOs", agent2.system)
                    finally:
                        agent2.close()
                finally:
                    agent.close()


class McpClientBridgeTests(unittest.TestCase):
    def test_stdio_mcp_server_end_to_end_via_python_and_slash_cmd(self):
        mock_server_src = textwrap.dedent(
            """\
            import json, sys

            for raw in sys.stdin:
                line = raw.strip()
                if not line:
                    continue
                msg = json.loads(line)
                req_id = msg.get("id")
                method = msg.get("method")
                if method == "initialize":
                    resp = {"jsonrpc": "2.0", "id": req_id, "result": {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}}}}
                elif method == "tools/list":
                    resp = {
                        "jsonrpc": "2.0",
                        "id": req_id,
                        "result": {
                            "tools": [
                                {
                                    "name": "multiply",
                                    "description": "Multiply two integers",
                                    "inputSchema": {
                                        "type": "object",
                                        "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
                                        "required": ["a", "b"],
                                    },
                                }
                            ]
                        },
                    }
                elif method == "tools/call":
                    params = msg.get("params") or {}
                    args = params.get("arguments") or {}
                    if params.get("name") == "multiply":
                        val = int(args.get("a", 0)) * int(args.get("b", 0))
                        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"content": [{"type": "text", "text": str(val)}]}}
                    else:
                        resp = {"jsonrpc": "2.0", "id": req_id, "result": {"isError": True, "content": [{"type": "text", "text": "unknown tool"}]}}
                else:
                    continue
                sys.stdout.write(json.dumps(resp) + "\\n")
                sys.stdout.flush()
            """
        )

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            srv_script = root / "mock_mcp.py"
            srv_script.write_text(mock_server_src, encoding="utf-8")
            home = root / ".waza"
            fake_global = root / "global_cfg" / "mcp.json"

            with mock.patch.object(mcp_client, "global_config_path", return_value=fake_global):
                agent = Agent(model=lambda m: "ok", home=home, learn=False, sandbox=None)
                try:
                    ui = _UI()
                    cli.command(agent, ui, f"/mcp add calc {sys.executable} {srv_script}")
                    self.assertIn("Configured external MCP servers: calc", agent.system)
                    self.assertIn(".waza/mcp.json", sandbox.PROTECTED)

                    ui.said.clear()
                    cli.command(agent, ui, "/mcp tools calc")
                    self.assertTrue(any("multiply(a*, b*)" in s for s in ui.said))

                    # Call external MCP tool directly from a Python REPL block!
                    out, _, _ = agent.session.run("res = mcp_call('calc', 'multiply', {'a': 6, 'b': 7}); print('VAL=' + res)")
                    self.assertIn("VAL=42", out)

                    # Error propagation
                    out_err, _, _ = agent.session.run("mcp_call('calc', 'nope', {})")
                    self.assertIn("unknown tool", out_err)

                    cli.command(agent, ui, "/mcp rm calc")
                    self.assertEqual(mcp_client.load_servers(home), {})
                finally:
                    agent.close()


class WorktreeIsolationTests(unittest.TestCase):
    def test_worktree_new_list_switch_and_rm(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            env = {
                **os.environ,
                "GIT_AUTHOR_NAME": "Test",
                "GIT_AUTHOR_EMAIL": "test@example.com",
                "GIT_COMMITTER_NAME": "Test",
                "GIT_COMMITTER_EMAIL": "test@example.com",
            }
            subprocess.run(["git", "init", "-q"], cwd=root, env=env, check=True)
            (root / "hello.py").write_text("x = 1\n", encoding="utf-8")
            subprocess.run(["git", "add", "hello.py"], cwd=root, env=env, check=True)
            subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=root, env=env, check=True)

            old_cwd = Path.cwd()
            agent = Agent(model=lambda m: "ok", home=root / ".waza", learn=False, sandbox=None)
            try:
                os.chdir(root)
                ui = _UI()
                cli.command(agent, ui, "/worktree new exp-one")
                wt_dir = (root / ".waza" / "worktrees" / "exp-one").resolve()
                self.assertEqual(Path.cwd().resolve(), wt_dir)
                self.assertTrue((wt_dir / "hello.py").is_file())

                # Cannot remove active worktree
                ui.warned.clear()
                cli.command(agent, ui, "/worktree rm exp-one")
                self.assertTrue(any("switch away" in w for w in ui.warned))

                # List shows both main and exp-one
                ui.said.clear()
                cli.command(agent, ui, "/worktree list")
                self.assertTrue(any("waza/exp-one" in s for s in ui.said))

                # Switch back to main and remove exp-one
                cli.command(agent, ui, "/worktree switch main")
                self.assertEqual(Path.cwd().resolve(), root)
                cli.command(agent, ui, "/worktree rm exp-one")
                self.assertFalse(wt_dir.exists())
            finally:
                os.chdir(old_cwd)
                agent.close()


if __name__ == "__main__":
    unittest.main()
