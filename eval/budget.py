"""Recall within a byte budget: packed blocks against the plain top-k snippet listing.

  python eval/budget.py REPO --cases eval/self_cases.yaml --rev e52cfe9
  python eval/budget.py REPO --commits 60 --rev HEAD        # history replay, as in replay.py

A truth file counts when the output holds content of it (snippet, block or outline), not merely its name in the
"cut" line. The snippet listing is cut at the budget (only whole lines that fit are read). Works on a throwaway clone.
"""
from __future__ import annotations

import argparse
import fnmatch
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from repo_index import engine, evaluate  # noqa: E402
from replay import history_cases, run_git  # noqa: E402

BUDGETS = (4, 8, 16)


def recall(paths: list[str], expected: list[str]) -> float:
    return sum(any(fnmatch.fnmatchcase(p, pat) for p in paths) for pat in expected) / (len(expected) or 1)


def size(text: str) -> int:
    return len(text.encode("utf-8"))


def listing(root: Path, query: str, budget: int) -> tuple[list[str], int]:
    """(files, bytes) of the snippet listing with default `find`, truncated to the budget."""
    hits = engine.find(root, query, auto_refresh=False)[1]
    paths: list[str] = []
    used = 0
    for hit in hits:
        lines = engine.format_hits([hit]).split("\n")
        for n, line in enumerate(lines):
            if used + size(line) + 1 > budget:
                return paths, used
            used += size(line) + 1
            body = n > 0 or not (hit.get("snippets") or hit.get("matched_sections"))
            if body and hit["path"] not in paths:
                paths.append(hit["path"])
    return paths, used


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo", type=Path)
    ap.add_argument("--cases", type=Path)
    ap.add_argument("--rev", default="HEAD")
    ap.add_argument("--commits", type=int, default=60)
    args = ap.parse_args()
    exts = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".rb", ".c", ".h", ".md", ".toml",
            ".yaml", ".yml", ".json"}
    totals: dict[tuple[int, str], list[float]] = {}
    count = over = 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        work = Path(tmp) / "repo"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(args.repo.resolve()), str(work)], check=True)
        run_git(work, "checkout", "-q", "--force", args.rev)
        if args.cases:
            groups = [(args.rev, evaluate.load_cases(args.cases))]
        else:
            groups = [(parent, [case]) for parent, case in history_cases(work, args.commits, exts)]
        for rev, cases in groups:
            run_git(work, "checkout", "-q", "--force", rev)
            engine.refresh(work)
            for case in cases:
                count += 1
                query = str(case["q"])
                for kb in BUDGETS:
                    budget = kb * 1024
                    rows = {"v0.2 snippets": listing(work, query, budget)}
                    for name, goal in (("packed", None), ("packed + goal", query)):
                        res = engine.find_context(work, query, goal=goal, budget_kb=kb, auto_refresh=False)
                        over += size(res["text"]) > budget
                        rows[name] = ([h["path"] for h in res["returned"]], size(res["text"]))
                    for name, (paths, used) in rows.items():
                        cell = totals.setdefault((kb, name), [0.0, 0.0])
                        cell[0] += recall(paths, case["expect"])
                        cell[1] += used
    print(f"cases={count} over_budget={over}")
    print("| budget | output | recall | mean bytes |")
    print("|---|---|---|---|")
    for (kb, name), (rec, used) in sorted(totals.items(), key=lambda t: t[0][0]):
        print(f"| {kb} KB | {name} | {rec / count:.3f} | {used / count:.0f} |")


if __name__ == "__main__":
    main()
