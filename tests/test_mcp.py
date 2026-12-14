import json
import os
import subprocess
import sys
import tempfile
import unittest

import test_review_isolation  # noqa: F401 - private HOME for the test run


class McpTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        env = dict(os.environ, WAZA_HOME=self.dir.name)
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "waza", "mcp"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        self.next_id = 0

    def tearDown(self):
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        self.proc.stdout.close()
        self.proc.stderr.close()
        self.dir.cleanup()

    def request(self, method, params=None):
        """Send a request; return (result, notifications received before it)."""
        self.next_id += 1
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": self.next_id, "method": method, "params": params or {}}) + "\n")
        self.proc.stdin.flush()
        notes = []
        while True:
            msg = json.loads(self.proc.stdout.readline())
            if msg.get("id") == self.next_id:
                return msg.get("result", msg.get("error")), notes
            notes.append(msg)

    def call(self, name, args):
        result, notes = self.request("tools/call", {"name": name, "arguments": args})
        return result["content"][0]["text"], result["isError"], notes

    def test_python_tool_make_tool_and_serving_made_tools(self):
        init, _ = self.request("initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})
        self.assertEqual(init["serverInfo"]["name"], "waza")
        self.assertTrue(init["capabilities"]["tools"]["listChanged"])
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n")

        tools, _ = self.request("tools/list")
        self.assertEqual([t["name"] for t in tools["tools"]], ["python"])

        self.assertEqual(self.call("python", {"code": "x = 20"})[0], "(no output)")
        self.assertEqual(self.call("python", {"code": "x + 1"})[0], "21")  # the namespace persists

        text, is_error, _ = self.call("python", {"code": "1 / 0"})
        self.assertTrue(is_error)
        self.assertIn("ZeroDivisionError", text)

        text, _, _ = self.call("python", {"code": "import os\nos.system('echo from-a-child-process')\nprint('ok')"})
        self.assertIn("ok", text)  # the child's output went to stderr, not into the protocol stream

        source = 'def word_count(text: str, min_len: int = 1):\n    """Count words of at least min_len letters."""\n    return len([w for w in text.split() if len(w) >= min_len])'
        text, is_error, notes = self.call(
            "python", {"code": f"{source}\nmake_tool(word_count, 'assert word_count(\"a bb ccc\", 2) == 2')"}
        )
        self.assertFalse(is_error, text)
        self.assertIn("kept word_count", text)
        self.assertEqual(notes, [{"jsonrpc": "2.0", "method": "notifications/tools/list_changed"}])

        tools, _ = self.request("tools/list")
        made = {t["name"]: t for t in tools["tools"]}["word_count"]
        self.assertEqual(made["inputSchema"]["properties"], {"text": {"type": "string"}, "min_len": {"type": "integer"}})
        self.assertEqual(made["inputSchema"]["required"], ["text"])
        self.assertEqual(self.call("word_count", {"text": "one two three"})[0], "3")

    def test_unknown_method(self):
        error, _ = self.request("nope")
        self.assertEqual(error["code"], -32601)

    def test_code_that_reads_stdin_does_not_eat_requests(self):
        self.request("initialize")
        text, failed, _ = self.call("python", {"code": "import sys\nsys.stdin.read()"})
        self.assertFalse(failed, text)
        self.assertEqual(self.request("ping")[0], {})

    def test_a_request_that_is_not_an_object_gets_an_error(self):
        self.proc.stdin.write("[1, 2]\n")
        self.proc.stdin.flush()
        self.assertEqual(json.loads(self.proc.stdout.readline())["error"]["code"], -32600)
        self.assertEqual(self.request("ping")[0], {})


if __name__ == "__main__":
    unittest.main()
