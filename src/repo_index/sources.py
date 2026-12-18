"""File discovery, filtering and rendering of the configured sources.

Discovery is stat-only (cheap enough to detect staleness); `Renderer` reads one file and returns the text that may
be indexed (secrets skipped or redacted, excluded terms removed).
"""
from __future__ import annotations

import ast
import fnmatch
import os
import re
import stat
import time
import unicodedata
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from repo_index.secrets import is_secret_path, sanitize_text
from repo_index.util import DATA_DIR, git

EXTERNAL_PREFIX = "external"
_PRUNE_DIRS = {".git", ".venv", "venv", "__pycache__", "node_modules", ".pytest_cache", DATA_DIR}
_SOURCE_KEYS = {
    "path", "category", "weight", "ext", "max_kb", "max_age_days", "max_files", "format", "include",
    "include_ignored", "recency", "family", "optional", "name",
}
_FORMATS = {"text", "tests"}


@dataclass(frozen=True)
class Entry:
    rel: str  # index path (repo-relative, or external/<name>/...)
    path: Path
    category: str
    weight: float
    fmt: str
    mtime_ns: int
    size: int

    @property
    def sig(self) -> list[int]:
        return [self.mtime_ns, self.size]


def resolve_inside(base: Path, path: str | Path) -> tuple[Path, str]:
    """(resolved `path`, its posix path below `base`, which must already be resolved).

    Raises PermissionError when `path` leads outside `base`, e.g. through a symlink or a Windows junction.
    """
    try:
        real = Path(path).resolve()
        return real, real.relative_to(base).as_posix()
    except (ValueError, RuntimeError):
        raise PermissionError(f"path leaves its source: {path}") from None


def _walk(base: Path) -> Iterator[tuple[str, str, os.stat_result]]:
    """(absolute path, path below base, stat) for every regular file.

    Symlinks are not followed. Other reparse points (Windows junctions) are followed only while they stay in `base`.
    Each real directory is walked once, under its own path when it has one, so link loops end.
    """
    real_base = base.resolve()

    def check(e: os.DirEntry) -> str | None:
        """Real path of a reparse point, None for a plain entry; raises when it leads outside."""
        attrs = getattr(e.stat(follow_symlinks=False), "st_file_attributes", 0)
        if attrs & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            return str(resolve_inside(real_base, e.path)[0])
        return None

    stack = [(str(base), "", str(real_base))]  # (path, prefix, real path)
    linked: list[tuple[str, str, str]] = []  # taken only when no plain directory is left
    seen: set[str] = set()
    while stack or linked:
        top, prefix, real = (stack or linked).pop()
        if os.path.normcase(real) in seen:
            continue
        seen.add(os.path.normcase(real))
        try:
            with os.scandir(top) as it:
                for e in it:
                    try:
                        if e.is_dir(follow_symlinks=False):
                            if e.name not in _PRUNE_DIRS:
                                target = check(e)
                                item = (e.path, f"{prefix}{e.name}/", target or os.path.join(real, e.name))
                                (linked if target else stack).append(item)
                        elif e.is_file(follow_symlinks=False):
                            check(e)
                            yield e.path, prefix + e.name, e.stat()
                    except OSError:
                        continue
        except OSError:
            continue


def _git_files(root: Path) -> list[tuple[str, str, os.stat_result]] | None:
    """Tracked + untracked-not-ignored files below `root`; None outside a git work tree."""
    out = git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard")
    if out is None:
        return None
    direct: list[tuple[str, str, os.stat_result]] = []
    linked: list[tuple[str, str, os.stat_result, str]] = []  # (..., real file path)
    real_root = root.resolve()
    real_dirs: dict[str, str | None] = {}  # git lists files below junctions and linked directories, loops included
    for rel in dict.fromkeys(out.split("\0")):
        if not rel or pruned(rel):
            continue
        full = os.path.join(str(root), rel)
        parent = os.path.dirname(full)
        if parent not in real_dirs:
            try:
                real_dirs[parent] = str(resolve_inside(real_root, parent)[0])
            except OSError:
                real_dirs[parent] = None
        real = real_dirs[parent]
        if real is None:
            continue
        try:
            st = os.lstat(full)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        own = os.path.normpath(os.path.join(str(real_root), os.path.dirname(rel)))
        if os.path.normcase(real) == os.path.normcase(own):
            direct.append((full, rel, st))
        else:
            linked.append((full, rel, st, os.path.join(real, os.path.basename(rel))))
    seen = {os.path.normcase(os.path.join(str(real_root), os.path.normpath(rel))) for _, rel, _ in direct}
    for full, rel, st, real in sorted(linked, key=lambda f: (f[1].count("/"), f[1])):
        if os.path.normcase(real) not in seen:
            seen.add(os.path.normcase(real))
            direct.append((full, rel, st))
    return direct


def _matches(value: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatchcase(value, p) for p in patterns)


def _under(rel: str, pattern: str) -> str | None:
    """Path of `rel` below the source `pattern` ('' for the file itself), or None."""
    pat = pattern.replace("\\", "/").strip("/")
    pat = pat[2:] if pat.startswith("./") else pat
    if pat in ("", "."):
        return rel
    parts = rel.split("/")
    depth = pat.count("/") + 1
    head = "/".join(parts[:depth])
    if len(parts) >= depth and (head == pat or fnmatch.fnmatchcase(head, pat)):
        return "/".join(parts[depth:])
    return None


def pruned(rel: str) -> bool:
    """True when a directory of `rel` is one that discovery never enters."""
    return any(part in _PRUNE_DIRS for part in rel.split("/")[:-1])


def path_excluded(cfg: dict[str, Any], rel: str, *, sub: str | None = None) -> bool:
    """True when the index path `rel` may not be read: `exclude` globs, secret names, `exclude_terms`.

    `sub` is the path below an external source (None for repo files); it gets the stricter secret filter.
    """
    low = rel.lower()
    excludes = [str(p).lower() for p in cfg.get("exclude") or []]
    if _matches(low, excludes) or _matches("/" + low, excludes):
        return True
    if is_secret_path(rel) or (sub is not None and is_secret_path(sub, external=True)):
        return True
    return any(str(t).lower() in low for t in (cfg.get("exclude_terms") or {}).get("terms") or [])


def scan(root: Path, cfg: dict[str, Any]) -> tuple[list[Entry], list[str]]:
    """(entries, warnings). Stat-only; unknown keys and missing paths warn, they never raise."""
    defaults = cfg.get("defaults") or {}
    warnings: list[str] = []
    out: dict[str, Entry] = {}
    claimed: set[str] = set()
    listing = _git_files(root) if cfg.get("respect_gitignore", True) else None
    walked: list[tuple[str, str, os.stat_result]] | None = None

    sources = [(raw, False) for raw in cfg.get("sources") or []]
    sources += [(raw, True) for raw in cfg.get("external_sources") or []]
    for raw, external in sources:
        if not isinstance(raw, dict) or not raw.get("path") or not raw.get("category"):
            warnings.append(f"invalid source skipped (needs path + category): {raw!r}"[:200])
            continue
        src = {**defaults, **raw}
        pattern = str(src["path"])
        unknown = sorted(set(raw) - _SOURCE_KEYS)
        if unknown:
            warnings.append(f"{pattern}: unknown keys {unknown}")
        fmt = str(src.get("format") or "text")
        if fmt not in _FORMATS:
            warnings.append(f"{pattern}: unknown format '{fmt}', indexed as text")
            fmt = "text"
        exts = {str(x).lower() for x in src.get("ext") or []}
        include = [str(p) for p in src.get("include") or []]
        max_bytes = int(float(src.get("max_kb") or 512) * 1024)
        max_age = src.get("max_age_days")
        cutoff = time.time() - float(max_age) * 86400 if max_age is not None else None

        candidates: list[tuple[str, str, str, os.stat_result]] = []  # (abs, index rel, below source, stat)
        if external:
            base = Path(pattern).expanduser()
            if base.is_dir():
                name = str(src.get("name") or base.name)
                candidates = [(f, f"{EXTERNAL_PREFIX}/{name}/{sub}", sub, st) for f, sub, st in _walk(base)]
        else:
            if listing is not None and not src.get("include_ignored"):
                files = listing
            else:
                if walked is None:
                    walked = list(_walk(root))
                files = walked
            for full, rel, st in files:
                sub = _under(rel, pattern)
                if sub is not None:
                    candidates.append((full, rel, sub, st))
        if not candidates:
            if not src.get("optional"):
                warnings.append(f"no files for source: {src.get('name') or pattern}")
            continue

        found: list[Entry] = []
        for full, rel, sub, st in candidates:
            low = rel.lower()
            if rel in claimed or (exts and os.path.splitext(low)[1] not in exts):
                continue
            if path_excluded(cfg, rel, sub=sub if external else None):
                continue
            if include and not _matches(sub, include):
                continue
            if st.st_size > max_bytes or (cutoff is not None and st.st_mtime < cutoff):
                continue
            found.append(Entry(rel, Path(full), str(src["category"]), float(src.get("weight") or 1.0), fmt,
                               st.st_mtime_ns, st.st_size))
        if src.get("max_files") is not None:
            found = sorted(found, key=lambda e: (-e.mtime_ns, e.rel))[: int(src["max_files"])]
        for e in found:
            claimed.add(e.rel)
            out[e.rel] = e

    if cfg.get("collapse_html_twin"):
        for rel in [r for r in out if r.lower().endswith(".html")]:
            if rel[: -len(".html")] + ".md" in out:
                del out[rel]
    return [out[r] for r in sorted(out)], warnings


# ---------------------------------------------------------------------------
# Titles and sections
# ---------------------------------------------------------------------------
_MD_HEADING_RE = re.compile(r"^(#{1,3})\s+(.+?)\s*$")
_YAML_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:")
_HTML_TITLE_RE = re.compile(r"<title>(.*?)</title>", re.IGNORECASE | re.DOTALL)
_HTML_H_RE = re.compile(r"<h[1-3][^>]*>(.*?)</h[1-3]>", re.IGNORECASE | re.DOTALL)
_TAG_STRIP_RE = re.compile(r"<[^>]+>")


def _extract_python(text: str) -> tuple[str, list[dict[str, Any]]]:
    title = ""
    sections: list[dict[str, Any]] = []
    try:
        tree = ast.parse(text)
        doc = ast.get_docstring(tree)
        if doc:
            title = doc.strip().splitlines()[0][:140]
        for node in tree.body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                if not node.name.startswith("_"):
                    sections.append({"line": node.lineno, "text": f"def {node.name}()"})
            elif isinstance(node, ast.ClassDef):
                sections.append({"line": node.lineno, "text": f"class {node.name}"})
    except (SyntaxError, ValueError, RecursionError):
        for i, line in enumerate(text.splitlines(), 1):
            s = line.strip()
            if s.startswith("def ") or s.startswith("class "):
                sections.append({"line": i, "text": s.split(":", 1)[0][:100]})
    return title, sections[:40]


def _extract_markdown(text: str) -> tuple[str, list[dict[str, Any]]]:
    title = ""
    sections: list[dict[str, Any]] = []
    for i, line in enumerate(text.splitlines(), 1):
        m = _MD_HEADING_RE.match(line)
        if m:
            heading = m.group(2).strip()[:120]
            title = title or heading
            sections.append({"line": i, "text": f"{m.group(1)} {heading}"})
    return title, sections[:40]


def _extract_yaml(text: str) -> tuple[str, list[dict[str, Any]]]:
    title = ""
    sections: list[dict[str, Any]] = []
    for i, line in enumerate(text.splitlines(), 1):
        if not title and line.startswith("#"):
            title = line.lstrip("#").strip()[:140]
        if line and not line[0].isspace() and not line.startswith("#"):
            m = _YAML_KEY_RE.match(line)
            if m:
                sections.append({"line": i, "text": m.group(1)})
    return title, sections[:40]


def _extract_html(text: str) -> tuple[str, list[dict[str, Any]]]:
    m = _HTML_TITLE_RE.search(text)
    title = _TAG_STRIP_RE.sub("", m.group(1)).strip()[:140] if m else ""
    sections: list[dict[str, Any]] = []
    for i, line in enumerate(text.splitlines(), 1):
        hm = _HTML_H_RE.search(line)
        if hm:
            clean = _TAG_STRIP_RE.sub("", hm.group(1)).strip()[:120]
            if clean:
                sections.append({"line": i, "text": clean})
    return title, sections[:30]


_EXTRACTORS = {
    ".py": _extract_python, ".md": _extract_markdown, ".yaml": _extract_yaml, ".yml": _extract_yaml,
    ".html": _extract_html,
}


def _chunk(line: int, heading: str, content: str, end: int) -> dict[str, Any]:
    return {"start_line": line, "end_line": end, "heading": heading, "content": content}


def _render_tests(text: str, rel: str) -> dict[str, Any]:
    """A Python test file reduced to its docstring and test names."""
    tree = ast.parse(text)
    doc = (ast.get_docstring(tree) or "").strip()
    name = Path(rel).name
    chunks = [_chunk(1, name, f"{name}\n{doc[:1500]}", 1)]
    sections: list[dict[str, Any]] = []
    for node in tree.body:
        members = node.body if isinstance(node, ast.ClassDef) else [node]
        names = [
            (m.lineno, m.name) for m in members
            if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)) and m.name.startswith("test")
        ]
        if not names:
            continue
        head = f"class {node.name}" if isinstance(node, ast.ClassDef) else names[0][1]
        sections.append({"line": node.lineno, "text": head})
        for i in range(0, len(names), 30):
            part = names[i : i + 30]
            chunks.append(_chunk(part[0][0], head, "\n".join([head] + [n for _, n in part]), part[-1][0]))
    if len(chunks) == 1:
        raise ValueError("no tests")  # helper module: index as plain text
    return {"title": doc.splitlines()[0][:140] if doc else name, "sections": sections[:40], "chunks": chunks}


class Renderer:
    """Turns an Entry into the indexable document, or None (unreadable, binary, live secret, excluded term)."""

    def __init__(self, cfg: dict[str, Any]):
        ex = cfg.get("exclude_terms") or {}
        self.terms = [str(t).lower() for t in ex.get("terms") or []]
        self.share = float(ex.get("max_line_share", 0.2))
        self.extra = [re.compile(str(p)) for p in cfg.get("redact_patterns") or []]

    def __call__(self, entry: Entry) -> dict[str, Any] | None:
        try:
            raw = entry.path.read_bytes()
        except OSError:
            return None
        if raw.startswith((b"\xff\xfe", b"\xfe\xff")):
            text = raw.decode("utf-16", "ignore")  # decode first: a token in UTF-16 must still be caught
        elif b"\x00" in raw[:8192]:
            return None
        else:
            text = raw.decode("utf-8-sig", "ignore")
        text = unicodedata.normalize("NFC", text.replace("\r\n", "\n"))
        n_lines = text.count("\n") + 1
        clean, redactions = sanitize_text(text, self.extra)
        if clean is None:
            return None
        if self.terms:
            lines = clean.split("\n")
            hit = [i for i, ln in enumerate(lines) if any(t in ln.lower() for t in self.terms)]
            if hit:
                if len(hit) / (sum(1 for ln in lines if ln.strip()) or 1) > self.share:
                    return None
                for i in hit:
                    lines[i] = ""
                clean = "\n".join(lines)
        ext = entry.path.suffix.lower()
        doc = None
        if entry.fmt == "tests" and ext == ".py":
            try:
                doc = {**_render_tests(clean, entry.rel), "text": clean}
            except (SyntaxError, ValueError, RecursionError):
                doc = None
        if doc is None:
            extract = _EXTRACTORS.get(ext)
            title, sections = extract(clean) if extract else ("", [])
            doc = {"title": title or entry.path.name, "sections": sections, "chunks": None, "text": clean}
        if any(t in doc["title"].lower() for t in self.terms):
            return None
        doc.update(ext=ext, lines=n_lines, redactions=redactions)
        return doc
