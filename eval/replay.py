"""Ablation of the ranking rules. Works on a throwaway clone; the source repository is only read.

  python eval/replay.py REPO --cases eval/self_cases.yaml --rev e52cfe9   # fixed goals on one commit
  python eval/replay.py REPO --commits 60                                 # history replay

History replay: each non-merge commit that modified 2..8 files is one case. Goal = commit subject, expected =
the modified files, index and git history = the parent commit, so nothing from the answer is visible.
"""
from __future__ import annotations

import argparse
import re
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from repo_index import engine, evaluate, fts_index  # noqa: E402

OFF = {"rank": {"identifier_variants": False, "definition_boost": 0, "multi_hit": 0, "test_penalty": 1,
                "legacy_penalty": 1},
       "priors": {"cochange": 0, "hot": 0, "paired_test": 0}}
STEPS = [  # (name, section, values): each alone on top of v0.1
    ("identifier stems", "rank", {"identifier_variants": True}),
    ("definition boost", "rank", {"definition_boost": 0.5}),
    ("multi-hit", "rank", {"multi_hit": 0.05}),
    ("test penalty 0.7", "rank", {"test_penalty": 0.7}),
    ("legacy penalty", "rank", {"legacy_penalty": 0.5}),
    ("co-change", "priors", {"cochange": 0.4}),
    ("hot file", "priors", {"hot": 0.2}),
    ("paired test", "priors", {"paired_test": 0.3}),
]
KS = (5, 10)


def variants() -> list[tuple[str, dict]]:
    out = [("v0.1 baseline", OFF)]
    for name, section, values in STEPS:
        out.append((name, {**OFF, section: {**OFF[section], **values}}))
    out.append(("v0.2 defaults", {}))
    for name, section, values in STEPS:  # leave one out: the defaults with this rule off
        off = {key: OFF[section][key] for key in values}
        out.append((f"defaults without {name}", {section: off}))
    return out


def run_git(repo: Path, *args: str) -> str:
    return subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, encoding="utf-8",
                          errors="replace").stdout


def history_cases(repo: Path, wanted: int, exts: set[str]) -> list[tuple[str, dict]]:
    """[(parent, case)] oldest first."""
    out: list[tuple[str, dict]] = []
    log = run_git(repo, "log", "--no-merges", "--no-renames", "--name-status", "--pretty=format:%x01%P%x02%s")
    for block in log.split("\x01")[1:]:
        head, *rows = block.strip().split("\n")
        parent, _, subject = head.partition("\x02")
        files = [r.split("\t", 1)[1] for r in rows if r.startswith("M\t")]
        files = [f for f in files if Path(f).suffix.lower() in exts and not re.search(r"(?i)change(s|log)", f)]
        subject = re.sub(r"\s*\(#\d+\)$", "", subject)
        if parent and 2 <= len(files) <= 8 and len(subject) >= 20 and not subject.startswith("Merge"):
            out.append((parent.split()[0], {"q": subject, "expect": files}))
        if len(out) >= wanted:
            break
    return out[::-1]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("repo", type=Path)
    ap.add_argument("--cases", type=Path, help="fixed cases file instead of history replay")
    ap.add_argument("--rev", default="HEAD")
    ap.add_argument("--commits", type=int, default=60)
    args = ap.parse_args()
    exts = {".py", ".js", ".jsx", ".ts", ".tsx", ".go", ".rs", ".java", ".rb", ".c", ".h", ".md", ".toml",
            ".yaml", ".yml", ".json"}
    totals: dict[str, dict[str, float]] = {}
    count = 0
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        work = Path(tmp) / "repo"
        subprocess.run(["git", "clone", "-q", "--no-checkout", str(args.repo.resolve()), str(work)], check=True)
        if args.cases:
            groups = [(args.rev, evaluate.load_cases(args.cases))]
        else:
            groups = [(parent, [case]) for parent, case in history_cases(args.repo, args.commits, exts)]
        for rev, cases in groups:
            run_git(work, "checkout", "-q", "--force", rev)
            engine.refresh(work)
            if not fts_index.fts5_available():
                raise SystemExit("needs SQLite FTS5")
            for name, overrides in variants():
                res = evaluate.evaluate(work, cases, KS, overrides=overrides, save=False)
                row = totals.setdefault(name, {})
                for key, value in res["metrics"].items():
                    row[key] = row.get(key, 0.0) + value * len(cases)
            count += len(cases)
    keys = [f"recall@{k}" for k in KS] + [f"precision@{k}" for k in KS] + ["mrr"]
    print(f"cases={count}")
    print("| variant | " + " | ".join(keys) + " |")
    print("|---" * (len(keys) + 1) + "|")
    for name, row in totals.items():
        print(f"| {name} | " + " | ".join(f"{row[k] / count:.3f}" for k in keys) + " |")


if __name__ == "__main__":
    main()
