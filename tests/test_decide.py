"""Decision layer: jev against a local mock server (no real network), posterior math, denylist, privacy."""
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

from _path import ENV
from repo_index import decide, engine, jev, mcp_server, stats, workers

KEY = "unit-test-key-value"
DAY = 86400


class MockJev(BaseHTTPRequestHandler):
    requests: list = []
    reply = None  # (status, body bytes | callable(payload), delay seconds)

    def do_POST(self):
        payload = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        type(self).requests.append((self.path, self.headers.get("Authorization"), payload))
        status, body, delay = type(self).reply
        time.sleep(delay)
        if callable(body):
            body = json.dumps(body(payload)).encode()
        try:
            self.send_response(status)
            if status == 302:
                self.send_header("Location", "/elsewhere")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass

    def log_message(self, *args):
        pass


def probs(**by_name):
    """noul answers by file name."""
    def build(payload):
        out = {}
        for qid, q in payload["questions"].items():
            out[qid] = {"noul": next((p for name, p in by_name.items() if f"'{name}.py'" in q["instructions"]), 0.0)}
        return {"answers": out}
    return build


class Base(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        server = ThreadingHTTPServer(("127.0.0.1", 0), MockJev)
        server.daemon_threads = True
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        MockJev.requests, MockJev.reply = [], (500, b"", 0)
        env = mock.patch.dict(os.environ, {jev.KEY_ENV: KEY,
                                           jev.URL_ENV: f"http://127.0.0.1:{server.server_port}/v1/systemone"})
        env.start()
        self.addCleanup(env.stop)

    def config(self, **decision):
        body = "".join(f"  {k}: {json.dumps(v)}\n" for k, v in decision.items())
        (self.root / ".repo-index.yaml").write_text("decision:\n" + (body or "  {}\n"), encoding="utf-8")

    def decisions(self):
        path = self.root / decide.DECISIONS_REL
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class RerankTests(Base):
    def setUp(self):
        super().setUp()
        for name in ("alpha", "beta", "gamma"):
            (self.root / f"{name}.py").write_text(f"def zebra_{name}():\n    return 'zebra'\n", encoding="utf-8")

    def find(self, **kw):
        return engine.find_context(self.root, "zebra", goal="repair the zebra", **kw)

    def paths(self, res):
        return [h["path"] for h in res["hits"]]

    def test_filters_and_reorders_in_one_request(self):
        self.config(jev_enabled=True)
        MockJev.reply = (200, probs(alpha=0.6, beta=0.1, gamma=0.9), 0)
        res = self.find(rerank="jev")
        self.assertEqual(self.paths(res), ["gamma.py", "alpha.py"])
        self.assertEqual(res["warnings"], [])
        (path, auth, payload), = MockJev.requests
        self.assertEqual((path, auth, payload["model"]), ("/v1/systemone", f"Bearer {KEY}", "jev-latest"))
        self.assertEqual({q["type"] for q in payload["questions"].values()}, {"noul"})
        self.assertEqual(len(payload["questions"]), 3)
        self.assertIn("repair the zebra", payload["state"])
        entry, = self.decisions()
        self.assertEqual((entry["backend"], entry["fallback_reason"], entry["confidence"]), ("jev", "", 0.9))
        self.assertEqual(entry["chosen"], ["gamma.py", "alpha.py"])
        log = (self.root / decide.DECISIONS_REL).read_text(encoding="utf-8")
        self.assertNotIn(KEY, log)
        self.assertNotIn("repair", log)

    def test_rerank_before_packing(self):
        self.config(jev_enabled=True)
        MockJev.reply = (200, probs(beta=0.9), 0)
        res = self.find(rerank="jev", budget_kb=4)
        self.assertIn("zebra_beta", res["text"])
        self.assertNotIn("zebra_alpha", res["text"])

    def test_off_unless_enabled_and_keyed(self):
        local = self.paths(self.find())
        self.assertFalse((self.root / decide.DECISIONS_REL).exists())  # plain find makes no decision
        res = self.find(rerank="jev")  # no config
        self.assertEqual(self.paths(res), local)
        self.assertIn("not_enabled", res["warnings"][0])
        self.config(jev_enabled=True)
        with mock.patch.dict(os.environ, {jev.KEY_ENV: ""}):
            self.assertIn("no_key", self.find(rerank="jev")["warnings"][0])
        self.assertEqual(self.paths(self.find(rerank="local")), local)
        self.assertEqual(MockJev.requests, [])
        self.assertEqual([d["fallback_reason"] for d in self.decisions()], ["not_enabled", "no_key", ""])

    def test_failures_fall_back_once_with_reason(self):
        self.config(jev_enabled=True, jev_timeout_s=0.3)
        local = self.paths(self.find())
        cases = [((500, b"", 0), "http_500"), ((302, b"", 0), "http_302"), ((200, b"nope", 0), "bad_response"),
                 ((200, b'{"answers": {}}', 0), "bad_response"), ((200, probs(), 0), "all_filtered"),
                 ((200, probs(alpha=1.0), 1.0), "timeout")]
        for reply, reason in cases:
            MockJev.requests, MockJev.reply = [], reply
            res = self.find(rerank="jev")
            self.assertEqual(self.paths(res), local, reason)
            self.assertIn(reason, res["warnings"][0])
            self.assertEqual(len(MockJev.requests), 1, reason)  # no retries, no redirect
            self.assertEqual(self.decisions()[-1]["fallback_reason"], reason)

    def test_bad_key_and_endpoint_never_leak(self):
        self.config(jev_enabled=True)
        with mock.patch.dict(os.environ, {jev.KEY_ENV: "bad\nkey-value"}):
            res = self.find(rerank="jev")
        self.assertNotIn("key-value", res["warnings"][0] + json.dumps(self.decisions()))
        with mock.patch.dict(os.environ, {jev.URL_ENV: "http://example.com/x"}):
            self.assertIn("insecure_url", self.find(rerank="jev")["warnings"][0])

    def test_secret_in_goal_is_not_sent(self):
        self.config(jev_enabled=True)
        res = engine.find_context(self.root, "zebra", goal="rotate " + "AKIA" + "A" * 16, rerank="jev")
        self.assertIn("secret_in_text", res["warnings"][0])
        self.assertEqual(MockJev.requests, [])


CANDIDATES = """\
candidates:
  - {agent: claude, model: big-1, cost: high, use: hard refactors, avoid: trivial edits}
  - {agent: claude, model: small-1, cost: low, use: small fixes}
  - {agent: other, model: banned-9, cost: low}
  - {agent: other, model: docs-1, cost: low, kinds: [docs/*]}
"""


class WorkerTests(Base):
    def setUp(self):
        super().setUp()
        self.file = self.root / "candidates.yaml"
        self.file.write_text(CANDIDATES, encoding="utf-8")
        self.now = 1_800_000_000.0

    def outcome(self, model, verdict, age_days=0.0, kind="core/bug", **kw):
        kw.setdefault("task", f"task-{model}-{age_days}")
        return workers.record(self.root, agent="claude", model=model, kind=kind, verdict=verdict,
                              now=self.now - age_days * DAY, **kw)

    def choose(self, **kw):
        return workers.choose(self.root, kind="core/bug", candidates=self.file, now=self.now, **kw)

    def by_id(self, res):
        return {c["id"]: c for c in res["candidates"]}

    def test_posterior_and_decay(self):
        self.assertEqual(workers.decay(0, 30), 1.0)
        self.assertEqual(workers.decay(30 * DAY, 30), 0.5)
        self.assertEqual(workers.decay(60 * DAY, 30), 0.25)
        rows = [{"t": self.now, "verdict": "approve"}, {"t": self.now - 30 * DAY, "verdict": "fail"}]
        got = workers.posterior(rows, now=self.now, half_life_days=30, strength=6, mean=0.5)
        self.assertAlmostEqual(got["mean"], (3 + 1) / (6 + 1.5))
        empty = workers.posterior([], now=self.now, half_life_days=30, strength=6, mean=0.7)
        self.assertAlmostEqual(empty["mean"], 0.7)

    def test_history_beats_cost_and_old_history_fades(self):
        self.assertEqual(self.choose()["chosen"], "claude/small-1")  # same prior: the cheaper one
        for n in range(6):
            self.outcome("big-1", "approve", task=f"a{n}")
            self.outcome("small-1", "request_changes", task=f"b{n}")
        self.assertEqual(self.choose()["chosen"], "claude/big-1")
        later = workers.choose(self.root, kind="core/bug", candidates=self.file, now=self.now + 3000 * DAY)
        self.assertEqual(later["chosen"], "claude/small-1")

    def test_only_verdicts_count(self):
        with self.assertRaises(ValueError):
            self.outcome("big-1", "done")
        path = self.root / workers.OUTCOMES_REL
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"t": self.now, "model": "big-1", "kind": "core/bug", "verdict": "done"}) + "\n{x\n")
        self.assertEqual(workers.load(self.root), [])

    def test_denylist_and_explain(self):
        self.config(denylist=["BANNED-*"])
        for n in range(20):
            self.outcome("banned-9", "approve", task=str(n))
        res = self.choose()
        rows = self.by_id(res)
        self.assertNotEqual(res["chosen"], "other/banned-9")
        self.assertFalse(rows["other/banned-9"]["eligible"])
        self.assertIn("denylisted", rows["other/banned-9"]["reason"])
        self.assertFalse(rows["other/docs-1"]["eligible"])
        self.assertIn("kinds", rows["other/docs-1"]["reason"])
        text = workers.format_choice(res, explain=True)
        for part in ("chosen: claude/small-1", "INELIGIBLE", "denylisted", "posterior", "cost tier", "jev +0",
                     "use: small fixes"):
            self.assertIn(part, text)
        self.config(denylist=["*"])
        self.assertIsNone(self.choose()["chosen"])

    def test_jev_bonus_and_denylist_after_backend(self):
        self.config(jev_enabled=True, denylist="banned-9")
        MockJev.reply = (200, lambda p: {"answers": {"worker": {"choice": "c0", "confidence": 0.8}}}, 0)
        res = self.choose(backend="jev", goal="split the parser")
        self.assertEqual((res["chosen"], res["backend"]), ("claude/big-1", "jev"))
        self.assertEqual(self.by_id(res)["claude/big-1"]["parts"]["jev"], 0.24)
        question = MockJev.requests[0][2]["questions"]["worker"]
        self.assertEqual(question["type"], "choice")
        self.assertNotIn("banned-9", json.dumps(MockJev.requests[0][2]))
        MockJev.reply = (200, lambda p: {"answers": {"worker": {"choice": "c99"}}}, 0)
        res = self.choose(backend="jev")
        self.assertEqual((res["chosen"], res["backend"]), ("claude/small-1", "local"))
        self.assertIn("bad_response", res["warning"])

    def test_privacy_and_knn(self):
        goal = "repair the tokenizer quoting for person" + "@" + "corp.test invoice 4411"
        row = self.outcome("big-1", "approve", goal=goal, task="secret-task-name")
        stored = (self.root / workers.OUTCOMES_REL).read_text(encoding="utf-8")
        for word in ("tokenizer", "corp", "secret-task-name", "keywords"):
            self.assertNotIn(word, stored)
        self.assertEqual(len(row["task"]), 12)
        with self.assertRaises(ValueError):
            self.outcome("big-1", "fail", kind="a sentence of task text")
        self.assertIsNone(self.by_id(self.choose(goal=goal))["claude/big-1"]["parts"]["knn"])

        self.config(store_goal_keywords=True)
        row = self.outcome("big-1", "approve", kind="core/parser", goal=goal, task="t2")
        self.assertIn("tokenizer", row["keywords"])
        self.assertFalse({"corp", "person", "4411", "redacted"} & set(row["keywords"]))
        for n in range(3):
            self.outcome("small-1", "fail", kind="docs/typo", goal="fix readme spelling", task=f"d{n}")
        parts = self.by_id(self.choose(goal="tokenizer quoting broken"))["claude/big-1"]["parts"]
        self.assertEqual(parts["neighbours"], 1)
        self.assertGreater(parts["knn"], 0.5)

    def test_stats_decisions_section(self):
        self.outcome("big-1", "approve")
        self.outcome("big-1", "fail", task="x")
        workers.choose(self.root, kind="core/bug", candidates=self.file, backend="jev")
        workers.choose(self.root, kind="core/bug", candidates=self.file)
        res = stats.report(self.root)
        d = res["decisions"]
        self.assertEqual((d["calls"], d["jev_requested"], d["fallback_rate_pct"]), (2, 1, 100.0))
        self.assertEqual(d["win_rate_by_model"]["big-1"]["win_pct"], 50.0)
        self.assertIn("Decisions", stats.format_report(res))

    def test_mcp_and_cli(self):
        def call(name, args):
            reply = mcp_server.handle(self.root, {"jsonrpc": "2.0", "id": 1, "method": "tools/call",
                                                  "params": {"name": name, "arguments": args}})
            return reply["result"]["isError"], reply["result"]["content"][0]["text"]

        for task in ("1", "3", "4"):
            err, text = call("record_outcome", {"task": task, "agent": "claude", "model": "big-1", "kind": "core/bug",
                                                "verdict": "approve"})
            self.assertFalse(err, text)
        err, text = call("choose_worker", {"kind": "core/bug", "candidates": "candidates.yaml", "explain": True})
        self.assertFalse(err, text)
        self.assertIn("chosen: claude/big-1", text)
        self.assertTrue(call("choose_worker", {"kind": "core/bug", "candidates": "../candidates.yaml"})[0])

        def cli(*args):
            return subprocess.run([sys.executable, "-m", "repo_index", "--root", str(self.root), *args], env=ENV,
                                  capture_output=True, text=True, encoding="utf-8", timeout=60)

        res = cli("outcome", "record", "--task", "2", "--agent", "claude", "--model", "small-1", "--kind", "core/bug",
                  "--verdict", "timeout", "--files-opened", "3", "--tokens", "100")
        self.assertEqual(res.returncode, 0, res.stderr)
        res = cli("choose-worker", "--kind", "core/bug", "--candidates", str(self.file), "--json")
        self.assertEqual(json.loads(res.stdout)["chosen"], "claude/big-1")
        res = cli("find", "zebra", "--rerank", "jev")
        self.assertNotIn("Traceback", res.stderr)


if __name__ == "__main__":
    unittest.main()
