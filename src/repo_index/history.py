"""Recent commits and the files each touched, cached in `.repo-index/history.json` and extended incrementally."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from repo_index.util import DATA_DIR, data_dir, git, replace, temp_path

HISTORY_REL = Path(DATA_DIR) / "history.json"


def _log(root: Path, rev: str, limit: int, max_files: int) -> list[list[Any]] | None:
    """[[unix time, [paths below root]]] newest first; bulk commits (> max_files) carry no signal."""
    out = git(root, "-c", "core.quotepath=off", "log", "--no-merges", "--no-renames", "--relative", "--name-only",
              "--pretty=format:%x01%ct", "-n", str(limit), rev, "--")
    if out is None:
        return None
    commits: list[list[Any]] = []
    for block in out.split("\x01")[1:]:
        stamp, *files = block.strip().split("\n")
        files = [f for f in files if f]
        commits.append([int(stamp), files if len(files) <= max_files else []])
    return commits


def load(root: Path, cfg: dict[str, Any]) -> list[list[Any]]:
    """Commits for the priors; [] outside git, without commits, or with max_commits 0."""
    limit, max_files = int(cfg.get("max_commits") or 0), int(cfg.get("max_commit_files") or 30)
    head = (git(root, "rev-parse", "HEAD") or "").strip() if limit > 0 else ""
    if not head:
        return []
    path = root / HISTORY_REL
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
        commits, old = cache["commits"], str(cache["head"])
        usable = cache["limits"] == [limit, max_files]
    except (OSError, ValueError, KeyError, TypeError):
        commits, old, usable = [], "", False
    if usable and old == head:
        return commits
    new = None
    if usable and old and git(root, "merge-base", "--is-ancestor", old, head) is not None:
        new = _log(root, f"{old}..{head}", limit, max_files)
    if new is None:  # first run, rewritten history or a checkout of an older commit
        new, commits = _log(root, head, limit, max_files), []
        if new is None:
            return []
    commits = (new + commits)[:limit]
    try:
        data_dir(root)
        tmp = temp_path(path)
        tmp.write_text(json.dumps({"head": head, "limits": [limit, max_files], "commits": commits}),
                       encoding="utf-8")
        replace(tmp, path)
    except OSError:
        pass  # a cache only
    return commits
