"""Usage statistics and the `observe` hook."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from _path import ENV
from repo_index import observe, stats
from repo_index.guard import guard_handle

ENV.pop("REPO_INDEX_STATS", None)
SECRET_CONTENT, SECRET_QUERY = "quokkacontent", "platypusquery"


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        (self.root / ".repo-index").mkdir()
        for name in ("a.py", "b.py", "c.py"):
            (self.root / name).write_text(f"# {SECRET_CONTENT}\n", encoding="utf-8")
        (self.root / "big.py").write_text("x = 1\n" * 4000, encoding="utf-8")
        env = mock.patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ("REPO_INDEX_STATS", "REPO_INDEX_READ_GUARD"):
            os.environ.pop(key, None)

    def events(self):
        return stats.load_events(self.root)

    def raw(self):
        return (self.root / stats.STATS_REL).read_text(encoding="utf-8")

    def see(self, tool, tool_input, sid="s1", **extra):
        observe.handle(json.dumps({"hook_event_name": "PostToolUse", "tool_name": tool, "tool_input": tool_input,
                                   "cwd": str(self.root), "session_id": sid, **extra}))


class RecordingTests(Base):
    def test_disabled_by_env_and_config(self):
        os.environ["REPO_INDEX_STATS"] = "0"
        stats.record(self.root, {"ev": "claim"})
        self.see("Read", {"file_path": "a.py"})
        del os.environ["REPO_INDEX_STATS"]
        for text in ("stats:\n  enabled: false\n", "stats: {enabled: false}\n", "stats: [broken\n"):
            (self.root / ".repo-index.yaml").write_text(text, encoding="utf-8")
            stats.record(self.root, {"ev": "claim"})
            self.see("Read", {"file_path": "a.py"})
        self.assertFalse((self.root / stats.STATS_REL).exists())

    def test_settings_from_init_template(self):
        from repo_index.config import TEMPLATE

        (self.root / ".repo-index.yaml").write_text(TEMPLATE.replace("enabled: true\n  max_kb", "enabled: false\n  max_kb"),
                                                    encoding="utf-8")
        self.assertFalse(stats.enabled(stats.settings(self.root)))

    def test_rotation_stays_within_cap(self):
        cfg = {**stats.DEFAULTS, "max_kb": 2}
        for i in range(200):
            stats.record(self.root, {"ev": "claim", "sid": str(i)}, cfg)
        log = self.root / stats.STATS_REL
        backup = log.with_name(log.name + ".1")
        self.assertTrue(backup.is_file())
        self.assertLessEqual(log.stat().st_size + backup.stat().st_size, 2048)
        self.assertEqual(self.events()[-1]["sid"], "199")

    def test_rotation_concurrency_no_clobber(self):
        cfg = {**stats.DEFAULTS, "max_kb": 2}
        errors: list[Exception] = []
        barrier = threading.Barrier(8)

        def worker(tid: int) -> None:
            try:
                barrier.wait(timeout=5)
                for i in range(40):
                    stats.record(self.root, {"ev": "claim", "sid": f"{tid}-{i}"}, cfg)
            except Exception as exc:  # noqa: BLE001
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(t,)) for t in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=30)

        self.assertEqual(errors, [])
        log = self.root / stats.STATS_REL
        backup = log.with_name(log.name + ".1")
        self.assertTrue(backup.is_file())
        self.assertLessEqual(log.stat().st_size + backup.stat().st_size, 2048)
        # No double-rotation race overwriting .1 with a tiny single-line file
        self.assertGreaterEqual(backup.stat().st_size, 700)
        for path in (backup, log):
            for line in path.read_text(encoding="utf-8").splitlines():
                ev = json.loads(line)
                self.assertEqual(ev["ev"], "claim")

    def test_no_content_query_or_outside_path_is_written(self):
        outside = tempfile.NamedTemporaryFile(delete=False, suffix=".py")
        outside.close()
        self.addCleanup(os.unlink, outside.name)
        stats.record_find(self.root, SECRET_QUERY + " two", [{"path": "a.py", "snippets": [{"text": SECRET_CONTENT}]}],
                          tool="cli")
        self.see("Read", {"file_path": "a.py"}, tool_response={"content": SECRET_CONTENT})
        self.see("Grep", {"pattern": SECRET_QUERY, "path": str(self.root)})
        self.see("Bash", {"command": f"grep {SECRET_QUERY} a.py '{SECRET_CONTENT}'"})
        self.see("Read", {"file_path": outside.name})
        self.see("Edit", {"file_path": "a.py", "new_string": SECRET_CONTENT})
        text = self.raw()
        for word in (SECRET_CONTENT, SECRET_QUERY, Path(outside.name).name, self.root.name, '"s1"'):
            self.assertNotIn(word, text)
        find = self.events()[0]
        self.assertEqual((find["qlen"], find["qtok"]), (len(SECRET_QUERY) + 4, 2))
        self.assertEqual(find["file_bytes"], (self.root / "a.py").stat().st_size)

    def test_block_is_recorded(self):
        payload = {"tool_name": "Read", "tool_input": {"file_path": "big.py"}, "cwd": str(self.root),
                   "hook_event_name": "PreToolUse", "session_id": "s1"}
        self.assertIn("deny", guard_handle(json.dumps(payload))[1])
        (event,) = self.events()
        self.assertEqual((event["ev"], event["path"], event["agent"], event["bytes"]),
                         ("block", "big.py", "claude", (self.root / "big.py").stat().st_size))


class ObserverTests(Base):
    def test_payload_formats(self):
        cwd = str(self.root)
        for payload, agent in (
            ({"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {"file_path": "a.py"},
              "cwd": cwd, "session_id": "x"}, "claude"),
            ({"hook_event_name": "AfterTool", "tool_name": "read_file", "tool_input": {"absolute_path": "a.py"},
              "cwd": cwd, "session_id": "x"}, "gemini"),
            ({"toolCall": {"name": "view_file", "args": {"Path": "a.py"}}, "workspacePaths": [cwd],
              "conversationId": "x", "error": ""}, "antigravity"),
            ({"tool_name": "read", "args": {"path": "a.py"}, "cwd": cwd}, "generic"),
        ):
            observe.handle(json.dumps(payload))
            last = self.events()[-1]
            self.assertEqual((last["agent"], last["tool"], last["paths"], last["ranged"]),
                             (agent, "read", ["a.py"], False))
        self.see("Read", {"file_path": "a.py", "offset": 1})
        self.assertTrue(self.events()[-1]["ranged"])

    def test_shell_and_find_calls(self):
        self.see("Bash", {"command": "cat a.py && sed -n 1,5p b.py; sed -i s/x/y/ c.py; git status"})
        got = [(e["tool"], e["paths"], e.get("ranged")) for e in self.events()]
        self.assertEqual(got, [("read", ["a.py"], False), ("read", ["b.py"], True), ("edit", ["c.py"], None)])
        self.see("Bash", {"command": "repo-index find parse config"})
        self.see("mcp__plugin_repo-index_repo-index__find", {"query": "x"})
        observe.handle(json.dumps({"toolCall": {"name": "call_mcp_tool",
                                                "args": {"ServerName": "repo-index", "ToolName": "find"}},
                                   "workspacePaths": [str(self.root)]}))
        self.assertEqual([e["ev"] for e in self.events()[3:]], ["claim"] * 3)

    def test_observe_find_tool_namespaces(self):
        for name in (
            "find",
            "repo-index__find",
            "repo_index__find",
            "repo-index_find",
            "repo-index:find",
            "repo-index.find",
            "repo-index/find",
            "mcp__repo-index__find",
            "mcp_repo-index_find",
            "mcp__plugin_repo-index_repo-index__find",
            "agent-repo-index__find",
        ):
            self.assertTrue(observe.is_find_tool(name, {}), name)
        self.assertTrue(observe.is_find_tool("call_mcp_tool", {"server_name": "repo-index", "tool_name": "find"}))
        for bad in ("repo-index__status", "repo-index__find_files", "myrepo-index__find", "other__find"):
            self.assertFalse(observe.is_find_tool(bad, {}), bad)

    def test_fails_open(self):
        for raw in ("", "{bad", "[]", "null", '{"tool_name": 5}', '{"toolCall": {"name": "view_file", "args": 1}}',
                    '{"tool_name": "Bash", "tool_input": {"command": "cat \'"}}', "[" * 100000):
            observe.handle(raw, self.root)
        res = subprocess.run([sys.executable, "-m", "repo_index", "observe"], env=ENV, input="{bad",
                             capture_output=True, text=True, timeout=60, cwd=self.root)
        self.assertEqual((res.returncode, res.stdout, res.stderr), (0, "{}", ""))

    def test_unused_repo_is_left_alone(self):
        (self.root / ".repo-index").rmdir()
        self.see("Read", {"file_path": "a.py"})
        self.assertFalse((self.root / ".repo-index").exists())

    def test_fast_path_skips_heavy_modules(self):
        code = ("import sys; from repo_index.cli import main; main(['observe']); "
                "print([m for m in ('yaml', 'sqlite3', 'argparse', 'repo_index.engine') if m in sys.modules])")
        res = subprocess.run([sys.executable, "-c", code], env=ENV, input="{}", capture_output=True, text=True,
                             timeout=60, cwd=self.root)
        self.assertEqual(res.stdout.strip(), "{}[]", res.stderr)


class MetricTests(Base):
    def log(self, *events):
        path = self.root / stats.STATS_REL
        path.write_text("".join(json.dumps(e) + "\n" for e in events) + "broken{\n", encoding="utf-8")

    def test_metrics_on_fixture(self):
        t = 1_000_000
        use = {"ev": "use", "agent": "claude", "sid": "s", "tool": "read", "ranged": True}
        self.log(
            {"t": t, "ev": "find", "agent": "unknown", "tool": "mcp", "sid": "", "hits": ["a.py", "b.py"],
             "ret_bytes": 400, "file_bytes": 4400},
            {"t": t + 1, "ev": "claim", "agent": "claude", "sid": "s"},
            {"t": t + 2, "ev": "block", "agent": "claude", "sid": "s", "tool": "read", "path": "a.py", "bytes": 800},
            {"t": t + 3, **use, "paths": ["a.py"]},
            {"t": t + 4, **use, "paths": ["c.py"], "tool": "edit"},
            {"t": t + 5, **use, "paths": ["c.py"]},
            {"t": t + 6, "ev": "use", "agent": "claude", "sid": "s", "tool": "search", "paths": []},
            {"t": t + 7, "ev": "find", "agent": "claude", "tool": "cli", "sid": "", "hits": ["b.py"],
             "ret_bytes": 0, "file_bytes": 0},
            {"t": t + 8, "ev": "claim", "agent": "claude", "sid": "s"},
            {"t": t + 9000, **use, "paths": ["b.py"]},  # outside the window: neither used nor missed
        )
        res = stats.report(self.root, by="agent", now=t + 9001)
        want = {"finds": 2, "blocks": 1, "returned_bytes": 400, "file_bytes": 4400, "est_tokens_avoided": 1200,
                "hits_observed": 3, "hits_used": 1, "opened": 2, "missed": 1, "miss_pct": 50.0,
                "hit_used_pct": 33.3, "ranged_after_block": 1, "whole_after_block": 0, "tasks": 1,
                "followups": 2, "followups_per_task": 2.0}
        self.assertEqual({k: res[k] for k in want}, want)
        self.assertEqual(res["top_missed"], [{"path": "c.py", "count": 1}])
        self.assertEqual(list(res["groups"]), ["claude"])
        self.assertIn("overstate", stats.format_report(res))
        self.assertIn("read", stats.report(self.root, by="tool")["groups"])
        self.assertEqual(stats.report(self.root, since="1d", now=t + 200_000)["finds"], 0)
        self.assertRaises(ValueError, stats.report, self.root, since="week")

    def test_find_without_hooks_is_not_counted_as_unused(self):
        self.log({"t": 5, "ev": "find", "hits": ["a.py"], "ret_bytes": 1, "file_bytes": 2})
        self.assertIsNone(stats.report(self.root)["hit_used_pct"])

    def test_parallel_sessions_do_not_mix(self):
        find = {"ev": "find", "hits": ["a.py"], "sid": ""}
        self.log({"t": 1, **find}, {"t": 2, "ev": "claim", "sid": "one"},
                 {"t": 3, "ev": "use", "sid": "two", "tool": "read", "paths": ["c.py"]})
        res = stats.report(self.root)
        self.assertEqual((res["opened"], res["missed"], res["hits_used"]), (0, 0, 0))


class EndToEndTests(Base):
    def test_cli_and_mcp(self):
        def cli(*args, stdin=""):
            return subprocess.run([sys.executable, "-m", "repo_index", "--root", str(self.root), *args], env=ENV,
                                  input=stdin, capture_output=True, text=True, encoding="utf-8", timeout=60)

        self.assertEqual(cli("find", SECRET_CONTENT).returncode, 0)
        self.see("Read", {"file_path": "a.py"})
        res = json.loads(cli("stats", "--json", "--since", "7d", "--by", "day").stdout)
        self.assertEqual((res["finds"], res["hits_used"]), (1, 1))
        self.assertIn("Caveat", cli("stats").stdout)
        msgs = [{"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"clientInfo": {"name": "cursor"}}},
                {"jsonrpc": "2.0", "id": 2, "method": "tools/call",
                 "params": {"name": "find", "arguments": {"query": SECRET_CONTENT}}},
                {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "stats", "arguments": {}}}]
        out = cli("mcp", stdin="".join(json.dumps(m) + "\n" for m in msgs)).stdout.splitlines()
        self.assertIn("find calls:                2", json.loads(out[2])["result"]["content"][0]["text"])
        self.assertEqual((self.events()[-1]["agent"], self.events()[-1]["tool"]), ("cursor", "mcp"))
        self.assertNotIn(SECRET_CONTENT, self.raw())


if __name__ == "__main__":
    unittest.main()
