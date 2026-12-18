"""`.repo-index.yaml`: built-in defaults, loading and the template written by `repo-index init`."""
from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import yaml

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

read_guard:
  enabled: true
  max_whole_read_kb: 16
"""


def config_path(root: Path) -> Path:
    return root / CONFIG_NAME


def load_config(root: Path) -> dict[str, Any]:
    """Built-in defaults overridden by the repo's config (mappings merge one level, lists replace)."""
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
