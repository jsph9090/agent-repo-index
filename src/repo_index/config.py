"""`.repo-index.yaml`: built-in defaults, loading and the template written by `repo-index init`."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

CONFIG_NAME = ".repo-index.yaml"

TEMPLATE = """\
# Configuration of `repo-index`. Every key is optional; a removed key falls back to its built-in default.
version: 1

# Skip files ignored by git (only applies inside a git work tree).
respect_gitignore: true

defaults:
  ext: [.py, .md, .yaml, .yml, .toml, .html, .js, .jsx, .ts, .tsx, .go, .rs, .java, .kt, .swift,
        .c, .h, .cpp, .hpp, .cs, .rb, .php, .sh, .ps1, .sql, .txt]
  max_kb: 512
  weight: 1.0

# Never indexed (glob on the repo-relative path, case-insensitive).
exclude:
  - "*.bak*"
  - "*.backup*"
  - "*_backup*"
  - "*/backup/*"
  - "*/backups/*"
  - "*.min.js"
  - "*/fixtures/*"
  - "*/golden/*"
  - "*/snapshots/*"
  - "*/vendor/*"
  - "*/dist/*"
  - "*/build/*"
  - "*/tmp/*"
  - ".repo-index-eval.yaml"

# Sources, first one that claims a file wins. Keys: path (file, directory or glob), category, weight, ext,
# max_kb, max_age_days, max_files, include (globs below the directory), format (text | tests),
# include_ignored (also read git-ignored files), recency (dated file names lose weight with age),
# family (cap near-identical numbered files in results), optional (no warning when absent).
sources:
  - {path: README.md, category: docs, weight: 1.2, optional: true}
  - {path: AGENTS.md, category: docs, weight: 1.2, optional: true}
  - {path: src, category: core, weight: 1.35, optional: true}
  - {path: docs, category: docs, weight: 1.15, optional: true}
  - {path: tests, category: test, weight: 0.8, format: tests, optional: true}
  - {path: ".", category: other}

# Read-only folders outside the repo (strict credential filter). Example:
#   - {path: "~/shared-notes", name: notes, category: external, ext: [.md]}
external_sources: []

# Files whose path or title holds a term are skipped, as are files where more than `max_line_share`
# of the lines hold one; other lines holding a term are blanked before indexing.
exclude_terms:
  terms: []
  max_line_share: 0.2

# Extra regular expressions to redact, on top of the built-in credential and personal-data rules.
redact_patterns: []

# `page.html` next to `page.md` is the same document: index only the `.md`.
collapse_html_twin: true

search:
  chunk_kb: 4
  snippet_bytes: 800
  rrf_k: 60

# Rerank on top of the rank fusion (query time, no rebuild needed). 0 / false / 1.0 penalty = off.
rank:
  identifier_variants: true   # parse config ~ parseConfig ~ parse_config
  definition_boost: 0.5       # files defining a name the query spells
  multi_hit: 0                # per extra matching chunk in a file (max 5); try 0.05
  test_penalty: 1.0           # score factor for test files unless the query mentions tests; try 0.7
  legacy_penalty: 1.0         # score factor for legacy / vendor / stub code; try 0.5

# Signals from git history and file names (query time). 0 = off; max_commits 0 reads no history.
priors:
  cochange: 0.4               # files that changed together with the top hits
  cochange_min: 2             # commits two files must share
  hot: 0.2                    # often and recently edited files
  hot_half_life_days: 30
  paired_test: 0.3            # test_x.py <-> x.py, x.test.ts <-> x.ts, x_test.go <-> x.go
  max_commits: 500
  max_commit_files: 30        # bigger commits are ignored

read_guard:
  enabled: true
  max_whole_read_kb: 16

# Local usage statistics in .repo-index/stats.jsonl (see `repo-index stats`). Paths, sizes and counts only,
# never file content or query text, never sent anywhere. REPO_INDEX_STATS=0 also turns recording off.
stats:
  enabled: true
  max_kb: 2048              # log plus one rotated backup
  window_minutes: 30        # activity counts for a `find` made at most this long before
  bytes_per_token: 4        # for the estimated tokens avoided

# Opt-in decision layer (context rerank, worker selection). See the README.
decision:
  jev_enabled: false        # true + TYPESAFE_API_KEY allows `--rerank jev` / `--backend jev` (sends text out)
  jev_timeout_s: 5
  jev_threshold: 0.5        # rerank: drop candidates below this probability
  jev_weight: 0.3           # choose-worker: bonus = weight * confidence for the chosen candidate
  denylist: []              # model, agent or agent/model globs that are never chosen
  half_life_days: 30        # an outcome this old counts half
  prior_strength: 6         # pseudo-observations behind the prior
  prior_mean: 0.5
  cost_weight: 0.1          # score penalty of the dearest candidate
  store_goal_keywords: false  # keep up to 12 goal words with an outcome, for similar-task (KNN) scoring
  knn_neighbors: 15
"""


def config_path(root: Path) -> Path:
    return root / CONFIG_NAME


def load_config(root: Path) -> dict[str, Any]:
    """Built-in defaults overridden by the repo's config (mappings merge one level, lists replace)."""
    import yaml  # on demand: `observe` has to start fast

    cfg: dict[str, Any] = yaml.safe_load(TEMPLATE)
    path = config_path(root)
    if not path.is_file():
        return cfg
    own = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(own, dict):
        raise ValueError(f"{CONFIG_NAME} must hold a mapping")
    out = copy.deepcopy(cfg)
    for key, value in own.items():
        if value is None:
            continue
        if isinstance(out.get(key), dict) and isinstance(value, dict):
            out[key].update(value)
        else:
            out[key] = value
    return out


def write_config(root: Path, *, force: bool = False) -> bool:
    path = config_path(root)
    if path.exists() and not force:
        return False
    path.write_text(TEMPLATE, encoding="utf-8")
    return True
