"""Code-aware rerank, git-history priors, stale-hit flag and eval metrics."""
import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
from repo_index import engine, evaluate, fts_index, history, rank
from repo_index.config import load_config

WHO = ["-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false"]


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def commit(root: Path, *rels: str) -> None:
    for rel in rels:
        with (root / rel).open("a", encoding="utf-8") as fh:
            fh.write("\n# touched\n")
    subprocess.run(["git", "add", "-A"], cwd=root, check=True, capture_output=True)
    subprocess.run(["git", *WHO, "commit", "-qm", "change"], cwd=root, check=True, capture_output=True)


class RuleTests(unittest.TestCase):
    def test_identifier_spellings(self):
        self.assertEqual(rank.split_identifier("parseHTTPConfig_v2"), ["parse", "http", "config", "v", "2"])
        self.assertIn("parseconfig", rank.query_variants("parse config", ["parse", "config"]))
        self.assertIn("parse_config", rank.query_variants("parseConfig", ["parseconfig"]))

    def test_definition_beats_reference_and_penalties(self):
        r = rank.Reranker("parse config", ["parse", "config"], {"definition_boost": 1, "test_penalty": 0.5,
                                                               "legacy_penalty": 0.5})
        for code in ("def parse_config(p):", "export function parseConfig(p) {", "func (s *S) ParseConfig() {"):
            self.assertGreater(r.factor("a.py", [code]), r.factor("a.py", ["x = parse_config(p)"]), code)
        self.assertEqual(r.factor("legacy/a.py", ["x"]), 0.5)
        self.assertEqual(r.factor("tests/test_a.py", ["x"]), 0.5)
        asks = rank.Reranker("tests for parse config", ["parse", "config"], {"test_penalty": 0.5})
        self.assertEqual(asks.factor("tests/test_a.py", ["x"]), 1.0)

    def test_paired_files(self):
        paths = ["src/pkg/engine.py", "tests/test_engine.py", "web/app.ts", "web/__tests__/app.test.tsx",
                 "a/run.go", "a/run_test.go", "b/run_test.go", "java/Foo.java", "javatest/FooTest.java"]
        for seed, partner in (("src/pkg/engine.py", "tests/test_engine.py"),
                              ("tests/test_engine.py", "src/pkg/engine.py"),
                              ("web/app.ts", "web/__tests__/app.test.tsx"), ("a/run.go", "a/run_test.go"),
                              ("java/Foo.java", "javatest/FooTest.java")):
            self.assertEqual(rank.paired_files([seed], paths), [(seed, partner)])

    def test_priors(self):
        commits = [[200, ["a.py", "b.py"]], [100, ["a.py", "b.py"]], [50, ["a.py", "c.py"]]]
        paths = ["a.py", "b.py", "c.py", "d.py"]
        scores, why = rank.apply_priors({"a.py": 1.0, "d.py": 0.9}, paths, commits, {"cochange": 0.5})
        self.assertGreater(scores["b.py"], 0)
        self.assertEqual(why["b.py"], ["co-change"])
        self.assertNotIn("c.py", scores)  # one shared commit is noise
        hot, _ = rank.apply_priors({"a.py": 1.0, "d.py": 1.0}, paths, commits, {"hot": 0.2})
        self.assertGreater(hot["a.py"], hot["d.py"])
        self.assertEqual(rank.apply_priors({"a.py": 1.0}, paths, commits, {})[0], {"a.py": 1.0})

    def test_metrics(self):
        got = evaluate.metrics(["x", "src/a.py", "y"], ["src/*", "missing"], (1, 3))
        self.assertEqual((got["recall@1"], got["recall@3"], got["mrr"]), (0.0, 0.5, 0.5))
        self.assertAlmostEqual(got["precision@3"], 1 / 3)


@unittest.skipUnless(fts_index.fts5_available(), "SQLite FTS5 unavailable")
class RepoTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        if subprocess.run(["git", "init", "-q"], cwd=self.root, capture_output=True).returncode:
            self.skipTest("git unavailable")
        write(self.root, "src/ledger.py", "def reconcile_ledger():\n    pass\n")
        write(self.root, "src/rates.py", "RATE = 3\n")
        write(self.root, "tests/test_ledger.py", "import unittest\n")
        commit(self.root, "src/ledger.py", "src/rates.py")
        commit(self.root, "src/ledger.py", "src/rates.py")

    def paths(self, query="reconcile ledger", **kwargs):
        return {h["path"]: h for h in engine.find(self.root, query, **kwargs)[1]}

    def test_priors_surface_files_the_query_does_not_name(self):
        hits = self.paths()
        self.assertEqual(hits["src/rates.py"]["why"], ["co-change"])
        self.assertTrue(hits["src/rates.py"]["snippets"])
        self.assertIn("tests/test_ledger.py", hits)
        off = self.paths(overrides={"priors": {"cochange": 0, "paired_test": 0, "hot": 0}})
        self.assertNotIn("src/rates.py", off)

    def test_history_is_cached_and_extended(self):
        cfg = load_config(self.root)["priors"]
        self.assertEqual(len(history.load(self.root, cfg)), 2)
        commit(self.root, "src/rates.py")
        with mock.patch.object(history, "_log", wraps=history._log) as log:
            self.assertEqual(history.load(self.root, cfg)[0][1], ["src/rates.py"])
            self.assertIn("..", log.call_args.args[1])
            history.load(self.root, cfg)
            self.assertEqual(log.call_count, 1)
        self.assertEqual(history.load(self.root, {"max_commits": 0}), [])

    def test_rank_settings_do_not_force_a_rebuild(self):
        engine.refresh(self.root)
        write(self.root, ".repo-index.yaml", json.dumps({"priors": {"hot": 0}}))
        self.assertNotEqual(engine.refresh(self.root)["status"], "full")

    def test_stale_hits_are_flagged(self):
        engine.refresh(self.root)
        self.assertFalse(self.paths()["src/ledger.py"]["stale"])
        write(self.root, "src/ledger.py", "def reconcile_ledger():\n    return 12345\n")
        name, hits = engine.find(self.root, "reconcile ledger", auto_refresh=False)
        flags = {h["path"]: h["stale"] for h in hits}
        self.assertTrue(flags["src/ledger.py"])
        self.assertFalse(flags["src/rates.py"])
        self.assertIn("STALE", engine.format_hits(hits))


if __name__ == "__main__":
    unittest.main()
