"""Retrieval quality of `find` on a cases file: `cases: [{goal: "...", expect: ["path or glob", ...]}]`.

recall@k    share of the `expect` entries matched by the first k files
precision@k share of the first k places that hold an expected file
MRR         mean of 1 / rank of the first expected file (0 when absent from the first max(k))
top1 / top3 share of cases with an expected file first / in the first three
"""
from __future__ import annotations

import datetime as dt
import fnmatch
from pathlib import Path
from typing import Any

import yaml

from repo_index import engine
from repo_index.util import data_dir

DEFAULT_CASES = ".repo-index-eval.yaml"


def load_cases(path: Path) -> list[dict[str, Any]]:
    """`q` and `goal` are the same key."""
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list) or not all(
        isinstance(c, dict) and (c.get("q") or c.get("goal")) and isinstance(c.get("expect"), list) for c in cases
    ):
        raise ValueError("cases file needs `cases: [{goal, expect: [glob, ...]}]`")
    return [{**c, "q": c.get("q") or c["goal"]} for c in cases]


def hit_rank(paths: list[str], expected: list[str]) -> int | None:
    for i, path in enumerate(paths, 1):
        if any(fnmatch.fnmatchcase(path, pat) for pat in expected):
            return i
    return None


def metrics(paths: list[str], expected: list[str], ks: tuple[int, ...]) -> dict[str, float]:
    out: dict[str, float] = {}
    for k in ks:
        top = paths[:k]
        found = sum(any(fnmatch.fnmatchcase(p, pat) for p in top) for pat in expected)
        out[f"recall@{k}"] = found / (len(expected) or 1)
        out[f"precision@{k}"] = sum(any(fnmatch.fnmatchcase(p, pat) for pat in expected) for p in top) / k
    rank = hit_rank(paths[: max(ks)], expected)
    out["mrr"] = 1 / rank if rank else 0.0
    return out


def evaluate(root: Path, cases: list[dict[str, Any]], ks: tuple[int, ...] = (3, 5, 10),
             overrides: dict[str, Any] | None = None, save: bool = True) -> dict[str, Any]:
    engine.refresh(root)
    rows: list[dict[str, Any]] = []
    scores: list[dict[str, float]] = []
    name = "fts5"
    for case in cases:
        name, hits = engine.find(root, str(case["q"]), limit=max(*ks, 3), auto_refresh=False, overrides=overrides)
        paths = [h["path"] for h in hits]
        rows.append({"q": case["q"], "rank": hit_rank(paths, case["expect"]), "got": paths})
        scores.append(metrics(paths, case["expect"], ks))
    n = len(rows) or 1
    res = {
        "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "engine": name,
        "queries": len(rows),
        "top1_pct": round(100 * sum(r["rank"] == 1 for r in rows) / n, 1),
        "top3_pct": round(100 * sum((r["rank"] or 99) <= 3 for r in rows) / n, 1),
        "metrics": {key: round(sum(s[key] for s in scores) / n, 3) for key in (scores[0] if scores else {})},
        "cases": rows,
    }
    if save:
        data_dir(root)
        engine.write_json(root / engine.LAST_EVAL_REL, res)
    return res
