"""Tests for the Level-3 A/B benchmark kit (`bench/run.py`), using a mock agent only."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from _path import REPO

sys.path.insert(0, str(REPO / "bench"))
import run as bench_run  # noqa: E402


MOCK_AGENT_SCRIPT = """\
import json
import os
import sys
from pathlib import Path

mode = sys.argv[1]
goal = sys.argv[2]
root = Path.cwd()

has_index = (root / ".repo-index").is_dir()
has_mcp = (root / ".mcp.json").is_file()
if mode == "on":
    assert has_index and has_mcp, f"expected installed repo-index in ON arm: {has_index=}, {has_mcp=}"
    # Fix the bug when repo-index is ON, and record an observe event
    (root / "calc.py").write_text("def add(a, b):\\n    return a + b\\n", encoding="utf-8")
    stats_file = root / ".repo-index" / "stats.jsonl"
    stats_file.write_text(
        json.dumps({"t": 1000.0, "ev": "find", "hits": ["calc.py"]}) + "\\n" +
        json.dumps({"t": 1001.0, "ev": "use", "tool": "read", "paths": ["calc.py"]}) + "\\n",
        encoding="utf-8",
    )
    print(json.dumps({"usage": {"input_tokens": 120, "output_tokens": 40}}))
else:
    assert not has_index and not has_mcp, f"expected clean OFF arm: {has_index=}, {has_mcp=}"
    print(json.dumps({
        "stats": {"models": {"gemini-mock": {"tokens": {"input": 300, "candidates": 80, "total": 380}}}},
        "files_read": ["calc.py", "test_calc.py"],
    }))
"""


class BenchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.repo = self.base / "sample_repo"
        self.repo.mkdir()
        (self.repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (self.repo / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n"
            "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        subprocess.run(["git", "init", "--quiet"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.name", "tester"], cwd=self.repo, check=True)
        subprocess.run(["git", "config", "user.email", "tester@example.com"], cwd=self.repo, check=True)
        subprocess.run(["git", "add", "."], cwd=self.repo, check=True)
        subprocess.run(["git", "commit", "--quiet", "-m", "init"], cwd=self.repo, check=True)

        self.agent_py = self.base / "mock_agent.py"
        self.agent_py.write_text(MOCK_AGENT_SCRIPT, encoding="utf-8")

        self.tasks_yaml = self.base / "tasks.yaml"
        self.tasks_yaml.write_text(
            "tasks:\n"
            "  - id: fix-add\n"
            '    goal: "Fix add() in calc.py"\n'
            f'    repo: "{self.repo.as_posix()}"\n'
            '    commit: "HEAD"\n'
            f'    success_cmd: \'"{Path(sys.executable).as_posix()}" -m unittest test_calc\'\n',
            encoding="utf-8",
        )

    def test_extract_tokens_formats(self):
        claude = json.dumps({"usage": {"input_tokens": 100, "cache_read_input_tokens": 50, "output_tokens": 25}})
        self.assertEqual(bench_run.extract_tokens(claude), {"input": 150, "output": 25, "total": 175})

        gemini = json.dumps({"stats": {"models": {"m1": {"tokens": {"input": 200, "candidates": 30, "total": 230}}}}})
        self.assertEqual(bench_run.extract_tokens(gemini), {"input": 200, "output": 30, "total": 230})

        usage_meta = json.dumps({"usageMetadata": {"promptTokenCount": 90, "candidatesTokenCount": 10, "totalTokenCount": 100}})
        self.assertEqual(bench_run.extract_tokens(usage_meta), {"input": 90, "output": 10, "total": 100})

        self.assertEqual(bench_run.extract_tokens("plain text without json"), {"input": None, "output": None, "total": None})

    def test_run_benchmark_with_mock_agent(self):
        home = self.base / "home"
        home.mkdir()
        out_md = self.base / "out" / "report.md"
        out_json = self.base / "out" / "report.json"
        cmd = f'"{Path(sys.executable).as_posix()}" "{self.agent_py.as_posix()}" {{mode}} "{{goal}}"'
        report = bench_run.run_benchmark(
            self.tasks_yaml,
            agent_cmd=cmd,
            client="claude",
            out_md=out_md,
            out_json=out_json,
            home=home,
        )
        task = report["tasks"][0]
        self.assertFalse(task["off"]["success"])
        self.assertTrue(task["on"]["success"])
        self.assertEqual(task["off"]["tokens"]["total"], 380)
        self.assertEqual(task["on"]["tokens"]["total"], 160)
        self.assertEqual(task["off"]["files_read"], 2)
        self.assertEqual(task["on"]["files_read"], 1)
        self.assertEqual(task["on"]["finds"], 1)
        self.assertIn("| fix-add | FAIL | PASS |", report["markdown"])
        self.assertTrue(out_md.is_file())
        self.assertTrue(out_json.is_file())

    def test_example_tasks_and_dry_run_cli(self):
        tasks = bench_run.load_tasks(REPO / "bench" / "tasks.example.yaml")
        self.assertTrue(tasks)
        proc = subprocess.run(
            [sys.executable, str(REPO / "bench" / "run.py"), str(REPO / "bench" / "tasks.example.yaml"), "--dry-run"],
            capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("Dry-run plan", proc.stdout)
        self.assertIn("claude -p", proc.stdout)


if __name__ == "__main__":
    unittest.main()
