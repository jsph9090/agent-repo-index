"""Goal personalization, packing under a byte budget, outline and session dedup."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import _path
from repo_index import engine, fts_index, mcp_server, pack, rank

PY = '''"""Ledger module."""
import os

LIMIT = 3


# settles the books
def reconcile_ledger(rows):
    return sum(rows)


class Ledger:
    """A ledger."""

    @property
    def total(self):
        return 1

    def post_entry(self, amount):
        return amount
'''
BIG = "def reconcile_huge(rows):\n" + "".join(f"    step_{i} = rows\n" for i in range(400))


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


class UnitTests(unittest.TestCase):
    def test_python_outline_and_units(self):
        lines = PY.splitlines()
        got = [(s, e, d, label) for s, e, d, label in pack.outline_entries(lines, ".py")]
        self.assertEqual([g[3] for g in got],
                         ["def reconcile_ledger(rows)", "class Ledger", "def total(self)", "def post_entry(self, amount)"])
        self.assertEqual((got[2][0], got[2][2]), (15, 1))  # starts at the decorator, nested
        units = pack.split_units(lines, ".py")
        self.assertIn((7, 9, "def reconcile_ledger(rows)"), units)  # leading comment included

    def test_other_languages(self):
        js = ["export function parseConfig(p) {", "  return p", "}", "", "class A {", "  run(x) {", "    if (x) {", "    }",
              "  }", "}"]
        self.assertEqual([e[0] for e in pack.outline_entries(js, ".js")], [1, 5, 6])
        md = ["# One", "```", "# not a heading", "```", "## Two", "text"]
        self.assertEqual([(e[0], e[1]) for e in pack.outline_entries(md, ".md")], [(1, 6), (5, 6)])
        self.assertGreater(len(pack.split_units(["word " * 100, ""] * 40, ".txt")), 1)

    def test_goal_names(self):
        self.assertEqual(rank.goal_identifiers("fix `refresh` and parse_config in loadRows of a.py"),
                         ["refresh", "parse_config", "loadrows"])
        got = rank.mentioned_files("change engine.py and the mcp server",
                                   ["src/engine.py", "src/mcp_server.py", "src/index.py"])
        self.assertEqual(got, {"src/engine.py": 3.0, "src/mcp_server.py": 1.5})

    def test_session_ttl_and_cap(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            first = pack.Session(root, "s")
            for i in range(pack.SESSION_MAX_ENTRIES + 5):
                first.add("a.py", i, i, "x")
            first.save()
            again = pack.Session(root, "s")
            self.assertEqual(len(again.sent), pack.SESSION_MAX_ENTRIES)
            self.assertFalse(pack.Session(root, "other").seen("a.py", 9, 9, "x"))
            self.assertTrue(again.seen("a.py", 9, 9, "x"))
            self.assertFalse(again.seen("a.py", 9, 9, "changed"))


@unittest.skipUnless(fts_index.fts5_available(), "SQLite FTS5 unavailable")
class PackTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        write(self.root, "src/ledger.py", PY)
        write(self.root, "src/huge.py", BIG)
        write(self.root, "src/notes.py", "password = 'hunter2hunter2'\n\ndef reconcile_notes():\n    return password\n")
        write(self.root, "src/unrelated_helper.py", "def zzz():\n    pass\n")
        engine.refresh(self.root)

    def test_budget_is_respected_and_blocks_are_whole(self):
        for kb in (0.5, 1, 2, 8):
            text = engine.find_context(self.root, "reconcile ledger", budget_kb=kb)["text"]
            self.assertLessEqual(len(text.encode("utf-8")), int(kb * 1024), text)
        text = engine.find_context(self.root, "reconcile ledger", budget_kb=2)["text"]
        self.assertIn("def reconcile_ledger(rows):\n    return sum(rows)", text)
        self.assertIn("src/huge.py", text)
        self.assertIn("outline (block does not fit", text)  # the 400-line function
        self.assertNotIn("step_200", text)
        self.assertNotIn("hunter2", text)  # same secret filter as the index
        self.assertRaises(ValueError, engine.find_context, self.root, "x", budget_kb=0)

    def test_goal_surfaces_a_named_file(self):
        hits = engine.find(self.root, "reconcile", goal="reconcile, also change unrelated_helper.py")[1]
        by_path = {h["path"]: h for h in hits}
        self.assertEqual(by_path["src/unrelated_helper.py"]["why"], ["goal"])

    def test_session_replaces_repeats(self):
        first = engine.find_context(self.root, "reconcile ledger", budget_kb=4, session="a")["text"]
        second = engine.find_context(self.root, "reconcile ledger", budget_kb=4, session="a")["text"]
        self.assertIn("return sum(rows)", first)
        self.assertNotIn("return sum(rows)", second)
        self.assertIn("already sent in this session", second)
        write(self.root, "src/ledger.py", PY.replace("sum(rows)", "max(rows)"))
        self.assertIn("max(rows)", engine.find_context(self.root, "reconcile ledger", budget_kb=4, session="a")["text"])
        engine.find_context(self.root, "reconcile ledger", session="b")
        self.assertIn("[already sent in this session]",
                      engine.find_context(self.root, "reconcile ledger", session="b")["text"])

    def test_outline_refuses_outside_and_secrets(self):
        self.assertIn("8-9  def reconcile_ledger(rows)", engine.outline(self.root, "src/ledger.py"))
        write(self.root, ".env", "A=1\n")
        for bad in ("../x.py", ".env", "src/missing.py", "external/none/a.py"):
            self.assertRaises(ValueError, engine.outline, self.root, bad)

    def test_cli_and_mcp(self):
        def cli(*args):
            return subprocess.run([sys.executable, "-m", "repo_index", "--root", str(self.root), *args],
                                  env=_path.ENV, capture_output=True, text=True, encoding="utf-8", timeout=60)

        res = cli("find", "--goal", "reconcile the ledger", "--budget-kb", "4", "--session", "c")
        self.assertIn("return sum(rows)", res.stdout, res.stderr)
        self.assertIn("def post_entry", cli("outline", "src/ledger.py").stdout)
        self.assertEqual(cli("find").returncode, 2)

        def call(client, name, args):
            msg = {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": name, "arguments": args}}
            return mcp_server.handle(self.root, msg, client)["result"]["content"][0]["text"]

        args = {"goal": "reconcile ledger", "budget_kb": 4}
        one, two = {"session": "m1"}, {"session": "m2"}
        self.assertIn("return sum(rows)", call(one, "find", args))
        self.assertNotIn("return sum(rows)", call(one, "find", args))
        self.assertIn("return sum(rows)", call(two, "find", args))
        self.assertIn("class Ledger", call(one, "outline", {"file": "src/ledger.py"}))


if __name__ == "__main__":
    unittest.main()
