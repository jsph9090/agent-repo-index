"""Chunking, discovery, secret filter, refresh, search, eval."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

import _path  # noqa: F401
from repo_index import engine, evaluate, fts_index, sources
from repo_index.config import load_config, write_config
from repo_index.secrets import is_secret_path

# assembled at runtime so that no token-looking string is committed
FAKE_TOKEN = "EAA" + "b" * 30
FAKE_GH = "ghp_" + "c" * 36
FAKE_EMAIL = "someone" + "@" + "corp.test"


def write(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def fixture(root: Path) -> None:
    body = "\n".join(f"Budget pacing note {i} for the creative laboratory." for i in range(200))
    write(root, "README.md", "# Rules\nUse the search tool.\n")
    write(root, "docs/guide.md", f"# Guide\nIntro.\n\n## Budget pacing\n{body}\n\n## Tracking\nPublishes drafts only.\n")
    write(root, "src/pkg/engine.py",
          '"""Engine."""\n\n\ndef compute_spend_velocity(rows):\n    return sum(rows)\n\n\nclass Ledger:\n    pass\n')
    write(root, "notes/report.md", f"# Report\nContact {FAKE_EMAIL} approved the snowbox rollout.\n")
    write(root, "notes/kiến-trúc.md", "# Kiến trúc\nCông thức tất định.\n")
    write(root, ".env", "SECRETWORD=hunter\n")
    write(root, "docs/api_tokens.yaml", "tokenvalue: hunter\n")
    write(root, "docs/leak.md", f"# Leak\nhunter {FAKE_TOKEN}\n")
    write(root, "docs/leak2.md", f"# Leak\nhunter {FAKE_GH}\n")


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()


def link_dir(link: Path, target: Path) -> None:
    """A junction on Windows (no privilege needed), a symlink elsewhere; skips when neither can be made."""
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        if os.name == "nt":
            import _winapi

            _winapi.CreateJunction(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)
    except (ImportError, AttributeError, OSError) as exc:
        raise unittest.SkipTest(f"cannot create a directory link: {exc}")


class LinkContainmentTests(Base):
    def setUp(self):
        super().setUp()
        top = self.root
        self.root, self.ext, self.outside = top / "repo", top / "ext", top / "outside"
        write(self.outside, "leak.md", "# Outsidemarker\nzebraoutside notes.\n")
        write(self.root, "real/inner.md", "# Inner\ngiraffeinside notes.\n")
        write(self.ext, "own/kept.md", "# Kept\notterexternal notes.\n")
        write(self.root, ".repo-index.yaml", json.dumps({
            "sources": [{"path": ".", "category": "docs"}],
            "external_sources": [{"path": str(self.ext), "name": "ext", "category": "ext"}],
        }))

    def assert_contained(self):
        engine.refresh(self.root, full=True)
        entries, _ = sources.scan(self.root, load_config(self.root))
        rels = {e.rel for e in entries}
        self.assertTrue({"real/inner.md", "external/ext/own/kept.md"} <= rels, rels)
        self.assertFalse([r for r in rels if "leak" in r])
        for path in (self.root / ".repo-index").iterdir():
            if path.is_file():
                self.assertNotIn(b"zebraoutside", path.read_bytes(), path.name)
        self.assertEqual(engine.find(self.root, "zebraoutside")[1], [])
        return rels

    def test_directory_links_leaving_the_root_are_skipped(self):
        link_dir(self.root / "out", self.outside)
        link_dir(self.ext / "out", self.outside)
        link_dir(self.ext / "torepo", self.root / "real")  # the repo is outside the external source
        rels = self.assert_contained()
        self.assertFalse([r for r in rels if r.startswith("external/ext/torepo/")])

    def test_git_listing_skips_links_leaving_the_root(self):
        write(self.root, "swapped/leak.md", "# Placeholder\n")
        try:
            subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
            subprocess.run(["git", "add", "-A"], cwd=self.root, check=True, capture_output=True)
        except (OSError, subprocess.CalledProcessError) as exc:
            self.skipTest(f"git unavailable: {exc}")
        (self.root / "swapped" / "leak.md").unlink()
        (self.root / "swapped").rmdir()
        link_dir(self.root / "swapped", self.outside)  # tracked directory replaced by a link
        link_dir(self.root / "untracked", self.outside)
        self.assert_contained()

    def test_links_staying_inside_the_root_keep_working(self):
        link_dir(self.root / "alias", self.root / "real")
        link_dir(self.ext / "alias", self.ext / "own")
        rels = self.assert_contained()
        self.assertTrue(engine.find(self.root, "giraffeinside")[1])
        self.assertFalse([r for r in rels if "alias" in r])  # indexed once, under the real path

    def test_a_link_loop_is_walked_once(self):
        link_dir(self.root / "real" / "loop", self.root / "real")

        def check():
            rels = self.assert_contained()
            self.assertEqual([r for r in rels if r.endswith("inner.md")], ["real/inner.md"])

        check()  # directory walk
        try:
            subprocess.run(["git", "init", "-q"], cwd=self.root, check=True)
        except (OSError, subprocess.CalledProcessError):
            return
        check()  # git file listing

    def test_file_symlinks_leaving_the_root_are_skipped(self):
        try:
            (self.root / "leak.md").symlink_to(self.outside / "leak.md")
            (self.ext / "leak.md").symlink_to(self.outside / "leak.md")
        except OSError as exc:
            self.skipTest(f"cannot create a file symlink: {exc}")
        self.assert_contained()


@unittest.skipUnless(fts_index.fts5_available(), "SQLite FTS5 unavailable")
class SearchTests(Base):
    def setUp(self):
        super().setUp()
        fixture(self.root)
        engine.refresh(self.root)

    def indexed(self) -> set:
        con = sqlite3.connect(str(self.root / fts_index.DB_REL))
        try:
            return {r[0] for r in con.execute("SELECT path FROM files")}
        finally:
            con.close()

    def test_secrets_never_indexed_and_pii_redacted(self):
        indexed = self.indexed()
        for rel in (".env", "docs/api_tokens.yaml", "docs/leak.md", "docs/leak2.md"):
            self.assertNotIn(rel, indexed)
        for rel in (fts_index.DB_REL, Path(".repo-index/file_index.json")):
            blob = (self.root / rel).read_bytes()
            for needle in ("hunter", FAKE_TOKEN, FAKE_GH, FAKE_EMAIL):
                self.assertNotIn(needle.encode(), blob)
        self.assertIn(b"[REDACTED:email]", (self.root / fts_index.DB_REL).read_bytes())
        self.assertEqual(engine.find(self.root, "hunter")[1], [])

    def test_find_snippet_line_stemming_trigram_category(self):
        name, hits = engine.find(self.root, "compute spend velocity")
        self.assertEqual((name, hits[0]["path"]), ("fts5", "src/pkg/engine.py"))
        self.assertEqual(hits[0]["snippets"][0]["loc"], "src/pkg/engine.py:4")
        self.assertIn("src/pkg/engine.py:4", engine.format_hits(hits))
        self.assertEqual(engine.find(self.root, "publishing drafts")[1][0]["path"], "docs/guide.md")
        self.assertEqual(engine.find(self.root, "nowbox")[1][0]["path"], "notes/report.md")
        self.assertEqual(engine.find(self.root, "kien truc tat dinh")[1][0]["path"], "notes/kiến-trúc.md")
        self.assertEqual(engine.find(self.root, "snowbox", category="core")[1], [])
        for h in engine.find(self.root, "budget pacing")[1]:
            for s in h["snippets"]:
                self.assertLessEqual(len(s["text"].encode("utf-8")), 800)

    def test_incremental_refresh_and_status(self):
        self.assertEqual(engine.refresh(self.root)["status"], "fresh")
        self.assertFalse(engine.status(self.root)["stale"])
        write(self.root, "src/pkg/extra.py", "def quokka_counter():\n    pass\n")
        (self.root / "notes" / "report.md").unlink()
        self.assertEqual(engine.status(self.root)["stale"], "2 file(s) changed")
        res = engine.refresh(self.root)
        self.assertEqual((res["status"], res["changed"], res["removed"]), ("incremental", 1, 1))
        self.assertEqual(engine.find(self.root, "quokka_counter")[1][0]["path"], "src/pkg/extra.py")
        self.assertEqual(engine.find(self.root, "snowbox")[1], [])
        self.assertEqual((self.root / ".repo-index" / ".gitignore").read_text(), "*\n")

    def test_damaged_db_is_rebuilt_and_json_fallback(self):
        (self.root / fts_index.DB_REL).write_bytes(b"not a database")
        self.assertEqual(engine.find(self.root, "snowbox")[0], "fts5")
        with mock.patch.object(fts_index, "fts5_available", return_value=False):
            name, hits = engine.find(self.root, "engine")
        self.assertEqual(name, "json")
        self.assertIn("src/pkg/engine.py", [h["path"] for h in hits])

    def test_busy_lock(self):
        (self.root / engine.LOCK_REL).touch()
        self.assertEqual(engine.refresh(self.root, wait=0.1)["status"], "busy")

    def test_eval(self):
        cases = [{"q": "compute spend velocity", "expect": ["src/pkg/*"]}, {"q": "zzzz", "expect": ["x"]}]
        res = evaluate.evaluate(self.root, cases)
        self.assertEqual((res["queries"], res["top1_pct"], res["top3_pct"]), (2, 50.0, 50.0))
        self.assertEqual(engine.status(self.root)["last_eval"]["queries"], 2)


# (file, text, secret value); every value is assembled at runtime
def secret_cases():
    a, d = "Ab1" * 14, "Zq9" * 4
    skipped = {
        "stripe_live": "sk_" + "live_" + a, "stripe_restricted": "rk_" + "live_" + a,
        "stripe_test": "sk_" + "test_" + a, "aws_temp": "AS" + "IA" + "Q7" * 8, "hf": "hf" + "_" + a,
        "gitlab": "glpat" + "-" + a, "npm": "npm" + "_" + a[:36], "sendgrid": "SG" + "." + a[:22] + "." + a,
        "jwt": ".".join(["ey" + "J" + a[:20], "ey" + "J" + a[:20], a]),
    }
    cases = [(f"cfg/{k}.yaml", f"# marmot\nvalue {v}\n", v) for k, v in skipped.items()]
    names = ["password", "passwd", "pwd", "secret", "api_key", "apiKey", "access_key", "secret_key", "auth_token",
             "client_secret", "aws_secret_access_key", "DB_PASSWORD",
             "access_token", "refresh_token", "GITHUB_TOKEN", "TOKEN", "token", "private_key"]
    for i, name in enumerate(names):
        cases.append((f"cfg/a{i}.yaml", f"# marmot\n{name}: {d}{i}#tail\n", f"{d}{i}"))
    cases += [
        ("cfg/deploy.sh", f"# marmot\nexport DB_PASSWORD={d}sh\n", d),
        ("cfg/c.json", f'{{"marmot": 1, "Client_Secret": "{d} spaced words"}}\n', "spaced words"),
        ("cfg/s.py", f"# marmot\npassword: str = '{d}py'\n", d),
        ("cfg/e.py", f'# marmot\nos.environ["API_KEY"] = "{d}env"\n', d),
        ("cfg/p.ps1", f"# marmot\n$Password = '{d}ps'\n", d),
        ("cfg/g.sh", f"# marmot\nGITHUB_TOKEN={d}gh\n", d),
        ("cfg/h.txt", f"# marmot\nAuthorization: Bearer {a}\n", a),
        ("cfg/h.py", f'# marmot\nheaders = {{"Authorization": "Bearer {d}.opaque/{d}"}}\n', d),
    ]
    return cases


@unittest.skipUnless(fts_index.fts5_available(), "SQLite FTS5 unavailable")
class SecretFormatTests(Base):
    def test_find_never_returns_secret_values(self):
        cases = secret_cases()
        for rel, text, _ in cases:
            write(self.root, rel, text)
        engine.refresh(self.root)
        blobs = [(self.root / p).read_bytes() for p in (fts_index.DB_REL, Path(".repo-index/file_index.json"))]
        for rel, _, value in cases:
            with self.subTest(rel):
                for blob in blobs:
                    self.assertNotIn(value.encode(), blob)
                for query in (value, "marmot"):
                    self.assertNotIn(value, engine.format_hits(engine.find(self.root, query, limit=50)[1]))
        self.assertIn(b"[REDACTED:secret]", blobs[0])


class LockTests(Base):
    def setUp(self):
        super().setUp()
        engine.data_dir(self.root)
        self.path = self.root / engine.LOCK_REL

    def put(self, pid, age=0.0):
        self.path.write_text(json.dumps({"pid": pid, "host": engine._host(), "token": "other"}), encoding="utf-8")
        then = time.time() - age
        os.utime(self.path, (then, then))

    def dead_pid(self):
        proc = subprocess.Popen([sys.executable, "-c", ""])
        proc.wait()
        return proc.pid

    def held(self):
        with engine._lock(self.root, 0.2) as held:
            return held

    def test_takeover_only_when_dead_or_stale(self):
        self.put(os.getpid())
        self.assertFalse(self.held())
        self.put(os.getpid(), age=engine.LOCK_STALE_SEC + 5)
        self.assertTrue(self.held())
        self.put(self.dead_pid())
        self.assertTrue(self.held())
        self.assertFalse(self.path.exists())

    def test_heartbeat_and_foreign_lock_kept(self):
        with mock.patch.object(engine, "LOCK_HEARTBEAT_SEC", 0.05), engine._lock(self.root, 1) as held:
            self.assertTrue(held)
            self.assertEqual(json.loads(self.path.read_text())["pid"], os.getpid())
            os.utime(self.path, (0, 0))
            time.sleep(0.5)
            self.assertLess(time.time() - self.path.stat().st_mtime, 60)
            self.put(os.getpid())  # someone else took over
        self.assertTrue(self.path.exists())

    def test_one_holder_after_abandoned_lock(self):
        self.put(self.dead_pid())
        inside, peak, got = [], [], []

        def worker():
            with engine._lock(self.root, 20) as held:
                got.append(held)
                inside.append(1)
                peak.append(len(inside))
                time.sleep(0.02)
                inside.pop()

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual((got, max(peak)), ([True] * 8, 1))


class SourceTests(Base):
    def scan(self):
        return [e.rel for e in sources.scan(self.root, load_config(self.root))[0]]

    def test_config_options_terms_redaction_external(self):
        fixture(self.root)
        self.assertEqual(load_config(self.root)["external_sources"], [])
        self.assertEqual(load_config(self.root)["exclude_terms"]["terms"], [])
        with tempfile.TemporaryDirectory() as ext:
            write(Path(ext), "a.md", "# Outside\n")
            write(Path(ext), "token_dir/b.md", "# no\n")
            write(self.root, "drop_wombat.md", "# x\n")
            write(self.root, ".repo-index.yaml", json.dumps({
                "exclude_terms": {"terms": ["wombat"]},
                "redact_patterns": ["snow\\w+"],
                "external_sources": [{"path": ext, "name": "shared", "category": "external"}],
            }))
            cfg = load_config(self.root)
            entries = {e.rel: e for e in sources.scan(self.root, cfg)[0]}
            self.assertIn("external/shared/a.md", entries)
            self.assertNotIn("external/shared/token_dir/b.md", entries)
            self.assertNotIn("drop_wombat.md", entries)
            self.assertNotIn("snowbox", sources.Renderer(cfg)(entries["notes/report.md"])["text"])

    def test_gitignored_files_skipped(self):
        fixture(self.root)
        if subprocess.run(["git", "init", "-q"], cwd=self.root).returncode:
            self.skipTest("git unavailable")
        write(self.root, ".gitignore", "private/\n")
        write(self.root, "private/x.md", "# private\n")
        self.assertIn("src/pkg/engine.py", self.scan())
        self.assertNotIn("private/x.md", self.scan())
        write(self.root, ".repo-index.yaml", "respect_gitignore: false\n")
        self.assertIn("private/x.md", self.scan())

    def test_init_keeps_existing_config(self):
        self.assertTrue(write_config(self.root))
        self.assertFalse(write_config(self.root))

    def test_secret_path_rules(self):
        for rel in (".env", "a/.env.local", "x/service_account.json", "a/credentials/x.yaml", "k.pem",
                    "docs/api_tokens.yaml", "a/service-account-prod.json", "id_ecdsa", "id_dsa.pub", ".htpasswd",
                    ".pgpass", "p.tfvars", "p.tfstate", "p.tfstate.backup", "h/.docker/config.json",
                    ".docker/config.json", ".git-credentials", "ops/deploy_secrets.sh", "set-password.ps1"):
            self.assertTrue(is_secret_path(rel), rel)
        for rel in ("src/pkg/credentials.py", "src/pkg/secrets.py", "docs/guide.md", "docker/config.json"):
            self.assertFalse(is_secret_path(rel), rel)


class ChunkingTests(unittest.TestCase):
    def test_markdown_chunks_stay_within_one_heading_and_size(self):
        md = "# A\n" + ("alpha line text\n" * 600) + "## B\nbeta\n### C\n" + ("w" * 9000) + "\n"
        chunks = fts_index.chunk_text(md, ".md", 4096)
        for ch in chunks:
            self.assertLessEqual(len(ch["content"].encode("utf-8")), 4096)
        self.assertEqual({c["heading"] for c in chunks}, {"A", "B", "C"})

    def test_python_chunks_start_at_defs(self):
        py = "import os\n\n@dec\ndef a():\n    return 1\n\nclass B:\n    x = 1\n"
        chunks = fts_index.chunk_text(py, ".py", 4096)
        self.assertEqual([(c["heading"], c["start_line"]) for c in chunks], [("", 1), ("def a", 3), ("class B", 7)])

    def test_rrf(self):
        scores = fts_index.rrf([[1, 2], [2, 3]], k=60)
        self.assertAlmostEqual(scores[2], 1 / 62 + 1 / 61)
        self.assertGreater(scores[2], scores[1])


if __name__ == "__main__":
    unittest.main()
