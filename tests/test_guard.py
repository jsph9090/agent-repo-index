"""Big-read guard."""
import json
import tempfile
import unittest
from pathlib import Path

import _path  # noqa: F401
from repo_index.guard import guard_decide, guard_handle


class ReadGuardTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "big.py").write_text("x = 1\n" * 4000, encoding="utf-8")  # 24KB
        (self.root / "small.md").write_text("# hi\n", encoding="utf-8")
        (self.root / "pic.png").write_bytes(b"\x89PNG" + b"\x00" * 30000)
        (self.root / "blob.dat").write_bytes(b"ab\x00" * 10000)
        (self.root / "sub").mkdir()
        (self.root / "sub" / "big.py").write_text("x = 1\n" * 4000, encoding="utf-8")

    def decide(self, tool, tool_input, env=None):
        return guard_decide({"tool_name": tool, "tool_input": tool_input, "cwd": str(self.root)}, environ=env or {})

    def test_reads(self):
        for tool, key in (("Read", "file_path"), ("read_file", "absolute_path")):
            self.assertIn("repo-index find 'big'", self.decide(tool, {key: str(self.root / "big.py")}))
        for ti in ({"file_path": "big.py", "offset": 1}, {"file_path": "big.py", "start_line": 1},
                   {"file_path": "small.md"}, {"file_path": "pic.png"}, {"file_path": "blob.dat"},
                   {"file_path": "missing.txt"}):
            self.assertIsNone(self.decide("Read", ti), ti)
        self.assertIsNone(self.decide("Edit", {"file_path": "big.py"}))

    def test_shell(self):
        for tool, cmd in (
            ("Bash", "cat big.py"), ("Bash", "git status && cat big.py"), ("Bash", "cat big.py 2>&1"),
            ("Bash", "cat sub/big.py"), ("Bash", "type sub\\big.py"), ("PowerShell", "Get-Content sub\\big.py"),
            ("PowerShell", "gc -Path big.py -Encoding utf8"), ("run_shell_command", "cat big.py"),
        ):
            self.assertIsNotNone(self.decide(tool, {"command": cmd}), cmd)
        for cmd in ("cat big.py | head -50", "head -n 100 big.py", "cat big.py > out.txt", "echo 'cat big.py'",
                    "cat $FILE", "Get-Content big.py -TotalCount 50", "cat 'big.py"):
            self.assertIsNone(self.decide("Bash", {"command": cmd}), cmd)

    def test_bypasses(self):
        for cmd in ("/bin/cat big.py", "cat <big.py", "cat < big.py", "command cat big.py", "builtin cat big.py",
                    "sudo -u root cat big.py", "env A=1 cat big.py", "less big.py", "head -c 999999 big.py",
                    "tail -c999999 big.py", "head --bytes=1M big.py", "tail -c +1 big.py"):
            self.assertIsNotNone(self.decide("Bash", {"command": cmd}), cmd)
        for cmd in ("head -c 100 big.py", "tail -c 2k big.py", "tail -n 5 big.py", "command -v cat",
                    "cat <<EOF", "cat <<< big.py", "head -c 999999 small.md"):
            self.assertIsNone(self.decide("Bash", {"command": cmd}), cmd)
        for limit in (0, -1, "0"):
            self.assertIsNotNone(self.decide("Read", {"file_path": "big.py", "limit": limit}), limit)
        self.assertIsNone(self.decide("Read", {"file_path": "big.py", "limit": 10}))

    def test_com_suffix_and_antigravity_payload(self):
        self.assertIsNotNone(self.decide("Bash", {"command": "C:/Windows/System32/more.com big.py"}))

        def run(name, args):
            payload = {"toolCall": {"name": name, "args": args}, "cwd": "", "workspacePaths": [str(self.root)]}
            code, out, _ = guard_handle(json.dumps(payload), "antigravity", environ={})
            self.assertEqual(code, 0)
            return json.loads(out).get("decision")

        self.assertEqual(run("read_file", {"Path": "big.py"}), "deny")
        self.assertEqual(run("run_command", {"CommandLine": "cat big.py"}), "deny")
        self.assertIsNone(run("read_file", {"Path": "big.py", "StartLine": 1, "EndLine": 40}))
        self.assertIsNone(run("read_file", {"Path": "small.md"}))

    def test_config_limit_env_and_formats(self):
        payload = json.dumps({"tool_name": "Read", "tool_input": {"file_path": "big.py"}, "cwd": str(self.root)})
        code, out, _ = guard_handle(payload, environ={})
        self.assertEqual((code, json.loads(out)["hookSpecificOutput"]["permissionDecision"]), (0, "deny"))
        self.assertEqual(json.loads(guard_handle(payload, "generic", environ={})[1])["decision"], "deny")
        code, out, err = guard_handle(payload, "exit-code", environ={})
        self.assertEqual((code, out), (2, ""))
        self.assertIn("read guard", err)
        self.assertEqual(guard_handle("not json"), (0, "", ""))
        self.assertIsNone(self.decide("Read", {"file_path": "big.py"}, env={"REPO_INDEX_READ_GUARD": "0"}))
        (self.root / ".repo-index.yaml").write_text("read_guard: {max_whole_read_kb: 64}\n", encoding="utf-8")
        self.assertIsNone(self.decide("Read", {"file_path": "big.py"}))


if __name__ == "__main__":
    unittest.main()
