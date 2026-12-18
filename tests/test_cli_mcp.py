"""CLI, MCP stdio server and git hooks, end to end."""
import json
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from _path import ENV


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / "app.py").write_text("def zebra_handler():\n    return 'ngựa vằn'\n", encoding="utf-8")

    def cli(self, *args, stdin=""):
        return subprocess.run([sys.executable, "-m", "repo_index", "--root", str(self.root), *args], env=ENV,
                              input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=60)


class CliTests(Base):
    def test_commands(self):
        self.assertEqual(self.cli("init").returncode, 0)
        self.assertTrue((self.root / ".repo-index.yaml").is_file())
        self.assertEqual(json.loads(self.cli("build").stdout)["status"], "full")
        self.assertIn("app.py:1", self.cli("find", "zebra", "handler").stdout)
        data = json.loads(self.cli("find", "zebra_handler", "--json").stdout)
        self.assertEqual(data["hits"][0]["path"], "app.py")
        self.assertEqual(self.cli("find", "qqqqqq").returncode, 1)
        self.assertFalse(json.loads(self.cli("status", "--json").stdout)["stale"])
        (self.root / "cases.yaml").write_text("cases:\n  - {q: zebra_handler, expect: [app.py]}\n", encoding="utf-8")
        res = self.cli("eval", str(self.root / "cases.yaml"), "--min-top3", "100")
        self.assertEqual(res.returncode, 0, res.stdout + res.stderr)
        payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "app.py"}, "cwd": str(self.root)})
        res = self.cli("read-guard", stdin=payload)
        self.assertEqual((res.returncode, res.stdout), (0, ""))
        res = self.cli("eval", str(self.root / "missing.yaml"))
        self.assertEqual(res.returncode, 2)
        self.assertNotIn("Traceback", res.stderr)

    def test_mcp(self):
        def call(rid, name, args):
            return {"jsonrpc": "2.0", "id": rid, "method": "tools/call", "params": {"name": name, "arguments": args}}

        msgs = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            call(3, "find", {"query": "zebra"}),
            call(4, "status", {}),
            call(5, "refresh", {}),
            call(6, "find", {}),
            {"jsonrpc": "2.0", "id": 7, "method": "nope"},
        ]
        res = self.cli("mcp", stdin="".join(json.dumps(m) + "\n" for m in msgs) + "{bad\n")
        replies = [json.loads(line) for line in res.stdout.splitlines()]
        self.assertEqual([r["id"] for r in replies], [1, 2, 3, 4, 5, 6, 7, None])
        self.assertEqual(replies[0]["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual({t["name"] for t in replies[1]["result"]["tools"]}, {"find", "outline", "status", "refresh", "stats",
                                                                        "choose_worker", "record_outcome"})
        self.assertIn("ngựa vằn", replies[2]["result"]["content"][0]["text"])
        self.assertTrue(replies[5]["result"]["isError"])
        self.assertEqual(replies[6]["error"]["code"], -32601)
        self.assertEqual(replies[7]["error"]["code"], -32700)

        batches = "[]\n" + json.dumps([msgs[0], msgs[2]]) + "\n"
        replies = [json.loads(line) for line in self.cli("mcp", stdin=batches).stdout.splitlines()]
        self.assertEqual([(r["id"], r["error"]["code"]) for r in replies], [(None, -32600)] * 2)


@unittest.skipUnless(shutil.which("git"), "git unavailable")
class HookTests(Base):
    def git(self, *args):
        subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "core.autocrlf=false",
                        *args], cwd=self.root, env=ENV, check=True, capture_output=True, timeout=60)

    def test_hooks_install_and_refresh_on_checkout(self):
        self.git("init", "-q")
        self.git("config", "core.hooksPath", ".git/hooks")
        self.git("add", "app.py")
        self.git("commit", "-qm", "one")
        existing = self.root / ".git" / "hooks" / "post-merge"
        existing.write_text("#!/bin/sh\necho mine\nexit 0\n", encoding="utf-8")
        for _ in range(2):  # idempotent
            self.assertEqual(self.cli("install-git-hooks").returncode, 0)
        text = existing.read_text(encoding="utf-8")
        self.assertEqual(text.count(">>> repo-index >>>"), 1)
        self.assertLess(text.index("repo_index"), text.index("echo mine"))
        self.cli("build")
        state = self.root / ".repo-index" / "state.json"
        (self.root / "new.py").write_text("def okapi():\n    pass\n", encoding="utf-8")
        self.git("checkout", "-qb", "other")
        deadline = time.time() + 30
        while time.time() < deadline and "new.py" not in state.read_text(encoding="utf-8"):
            time.sleep(0.2)
        self.assertIn("new.py", state.read_text(encoding="utf-8"))
        time.sleep(0.5)  # let the background refresh release its files


if __name__ == "__main__":
    unittest.main()
