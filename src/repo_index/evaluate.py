"""Top-1 / top-3 hit rate of `find` on a cases file: `cases: [{q: "...", expect: ["glob", ...]}]`."""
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
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    cases = data.get("cases") if isinstance(data, dict) else None
    if not isinstance(cases, list) or not all(
        isinstance(c, dict) and c.get("q") and isinstance(c.get("expect"), list) for c in cases
    ):
        raise ValueError("cases file needs `cases: [{q, expect: [glob, ...]}]`")
    return cases


def hit_rank(paths: list[str], expected: list[str]) -> int | None:
    for i, path in enumerate(paths, 1):
        if any(fnmatch.fnmatchcase(path, pat) for pat in expected):
            return i
    return None


def evaluate(root: Path, cases: list[dict[str, Any]]) -> dict[str, Any]:
    engine.refresh(root)
    rows: list[dict[str, Any]] = []
    name = "fts5"
    for case in cases:
        name, hits = engine.find(root, str(case["q"]), limit=3, auto_refresh=False)
        paths = [h["path"] for h in hits]
        rows.append({"q": case["q"], "rank": hit_rank(paths, case["expect"]), "got": paths})
    n = len(rows) or 1
    res = {
        "at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "engine": name,
        "queries": len(rows),
        "top1_pct": round(100 * sum(r["rank"] == 1 for r in rows) / n, 1),
        "top3_pct": round(100 * sum(r["rank"] is not None for r in rows) / n, 1),
        "cases": rows,
    }
    data_dir(root)
    engine.write_json(root / engine.LAST_EVAL_REL, res)
    return res
