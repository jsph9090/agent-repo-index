"""SQLite FTS5 chunk index.

- Chunks <= `chunk_kb` (UTF-8 bytes); a markdown chunk never crosses a heading; Python chunks start at top-level
  `def`/`class`; over-long lines are split.
- Two contentless FTS5 tables over the same chunk rowids, fed diacritics-folded text: `porter unicode61`
  (stemmed words) and `trigram` (substrings). `find` ranks each with BM25, joins them with Reciprocal Rank Fusion
  (k = `rrf_k`), scores a file by its best chunks x query coverage x path/title/identifier match x source weight
  x recency, and caps near-identical result families.
- DB: `.repo-index/fts_index.sqlite` (written to a temp file, then swapped in).
"""
from __future__ import annotations

import datetime as dt
import re
import shutil
import sqlite3
from pathlib import Path
from typing import Any, Iterable

from repo_index import json_index, rank
from repo_index.sources import Entry
from repo_index.util import DATA_DIR, data_dir, fold, replace, temp_path

DB_REL = Path(DATA_DIR) / "fts_index.sqlite"
SCHEMA_VERSION = "1"

_PY_BOUNDARY_RE = re.compile(r"^(def |class |async def |@)")


# ---------------------------------------------------------------------------
# Capability + config
# ---------------------------------------------------------------------------
def fts5_available() -> bool:
    try:
        con = sqlite3.connect(":memory:")
        try:
            con.execute("CREATE VIRTUAL TABLE p USING fts5(a, tokenize='porter unicode61')")
            con.execute("CREATE VIRTUAL TABLE t USING fts5(a, tokenize='trigram')")
        finally:
            con.close()
        return True
    except sqlite3.Error:
        return False


# ---------------------------------------------------------------------------
# Chunking
# ---------------------------------------------------------------------------
def _blen(s: str) -> int:
    return len(s.encode("utf-8", "replace"))


def _split_long_line(line: str, max_bytes: int) -> list[str]:
    if _blen(line) <= max_bytes:
        return [line]
    out: list[str] = []
    buf: list[str] = []
    size = 0
    for ch in line:
        b = _blen(ch)
        if size + b > max_bytes and buf:
            out.append("".join(buf))
            buf, size = [], 0
        buf.append(ch)
        size += b
    if buf:
        out.append("".join(buf))
    return out


def chunk_text(text: str, ext: str, max_bytes: int = 4096) -> list[dict[str, Any]]:
    """Chunks {start_line, end_line, heading, content}; each content <= max_bytes UTF-8 bytes."""
    lines = text.splitlines()
    sections: list[tuple[int, str, list[str]]] = []  # (start_line, heading, lines)
    cur: list[str] = []
    cur_start = 1
    heading = ""
    for i, line in enumerate(lines, 1):
        boundary = False
        new_heading = heading
        if ext == ".md":
            m = re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
            if m:
                boundary, new_heading = True, m.group(2).strip()[:160]
        elif ext == ".py":
            m = re.match(r"^(?:async\s+)?(def|class)\s+(\w+)", line)
            decorated = bool(cur) and cur[-1].startswith("@")
            if _PY_BOUNDARY_RE.match(line) and not decorated:
                boundary = True
                new_heading = f"{m.group(1)} {m.group(2)}" if m else ""
            elif m and decorated:
                heading = f"{m.group(1)} {m.group(2)}"  # decorated def: name the chunk its decorator opened
        if boundary and cur:
            sections.append((cur_start, heading, cur))
            cur, cur_start = [], i
        if boundary:
            heading = new_heading
        if not cur:
            cur_start = i
        cur.append(line)
    if cur:
        sections.append((cur_start, heading, cur))

    chunks: list[dict[str, Any]] = []
    for start, head, sec_lines in sections:
        buf: list[str] = []
        size = 0
        buf_start = start
        for offset, line in enumerate(sec_lines):
            lineno = start + offset
            for piece in _split_long_line(line, max_bytes - 1):
                b = _blen(piece) + 1
                if buf and size + b > max_bytes:
                    chunks.append({"start_line": buf_start, "end_line": buf_end, "heading": head, "content": "\n".join(buf)})
                    buf, size, buf_start = [], 0, lineno
                if not buf:
                    buf_start = lineno
                buf.append(piece)
                size += b
                buf_end = lineno
        if buf and any(s.strip() for s in buf):
            chunks.append({"start_line": buf_start, "end_line": buf_end, "heading": head, "content": "\n".join(buf)})
    return chunks


# ---------------------------------------------------------------------------
# Build
# ---------------------------------------------------------------------------
_SCHEMA = """
CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE files(path TEXT PRIMARY KEY, category TEXT, size INTEGER, lines INTEGER, mtime INTEGER, title TEXT,
                   redactions INTEGER, weight REAL);
CREATE TABLE chunks(id INTEGER PRIMARY KEY, path TEXT, category TEXT, heading TEXT, start_line INTEGER,
                    end_line INTEGER, content TEXT);
CREATE INDEX chunks_path ON chunks(path);
CREATE VIRTUAL TABLE fts_porter USING fts5(content, heading, path, content='', tokenize='porter unicode61');
CREATE VIRTUAL TABLE fts_trigram USING fts5(content, heading, path, content='', tokenize='trigram');
"""
_TABLES = ("fts_porter", "fts_trigram")


def _chunk_bytes(cfg: dict[str, Any]) -> int:
    return int(float(cfg.get("chunk_kb", 4)) * 1024)


def add_doc(con: sqlite3.Connection, entry: Entry, doc: dict[str, Any], max_bytes: int) -> int:
    con.execute(
        "INSERT OR REPLACE INTO files VALUES (?,?,?,?,?,?,?,?)",
        (entry.rel, entry.category, entry.size, doc["lines"], entry.mtime_ns // 1_000_000_000, doc["title"],
         doc["redactions"], entry.weight),
    )
    chunks = doc["chunks"]
    if chunks is None:
        chunks = chunk_text(doc["text"], doc["ext"], max_bytes)
    for ch in chunks:
        cur = con.execute(
            "INSERT INTO chunks(path, category, heading, start_line, end_line, content) VALUES (?,?,?,?,?,?)",
            (entry.rel, entry.category, ch["heading"], ch["start_line"], ch["end_line"], ch["content"]),
        )
        row = (cur.lastrowid, fold(ch["content"]), fold(ch["heading"]), fold(entry.rel))
        for table in _TABLES:
            con.execute(f"INSERT INTO {table}(rowid, content, heading, path) VALUES (?,?,?,?)", row)
    return len(chunks)


def remove_doc(con: sqlite3.Connection, rel: str) -> None:
    """Contentless FTS5 deletes need the exact values that were inserted: recompute them from `chunks`."""
    rows = con.execute("SELECT id, content, heading FROM chunks WHERE path=?", (rel,)).fetchall()
    for rid, content, heading in rows:
        values = (rid, fold(content), fold(heading), fold(rel))
        for table in _TABLES:
            con.execute(f"INSERT INTO {table}({table}, rowid, content, heading, path) VALUES ('delete',?,?,?,?)", values)
    con.execute("DELETE FROM chunks WHERE path=?", (rel,))
    con.execute("DELETE FROM files WHERE path=?", (rel,))


def _connect_ro(db_path: Path) -> sqlite3.Connection:
    return sqlite3.connect(f"{db_path.resolve().as_uri()}?mode=ro", uri=True)


def schema_ok(db_path: Path) -> bool:
    if not db_path.is_file():
        return False
    try:
        con = _connect_ro(db_path)
        try:
            row = con.execute("SELECT value FROM meta WHERE key='version'").fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return False
    return bool(row) and row[0] == SCHEMA_VERSION


def _commit_and_swap(tmp: Path, db_path: Path, work: Any) -> Any:
    """Run `work(con)` on the temp DB, then replace the live DB; the temp file never survives a failure."""
    ok = False
    try:
        con = sqlite3.connect(str(tmp))
        try:
            result = work(con)
            con.commit()
            ok = True
        finally:
            con.close()
    finally:
        if not ok:
            tmp.unlink(missing_ok=True)
    replace(tmp, db_path)
    return result


def build(root: Path, docs: Iterable[tuple[Entry, Any]], max_bytes: int) -> dict[str, Any]:
    """Full rebuild from (entry, rendered doc | None)."""
    data_dir(root)
    db_path = root / DB_REL

    def _work(con: sqlite3.Connection) -> dict[str, Any]:
        con.executescript(_SCHEMA)
        con.execute("INSERT INTO meta VALUES ('version', ?)", (SCHEMA_VERSION,))
        n_files = n_chunks = n_skipped = n_redacted = 0
        for entry, doc in docs:
            if doc is None:
                n_skipped += 1
                continue
            n_chunks += add_doc(con, entry, doc, max_bytes)
            n_redacted += doc["redactions"]
            n_files += 1
        return {"files": n_files, "chunks": n_chunks, "skipped": n_skipped, "redactions": n_redacted}

    return _commit_and_swap(temp_path(db_path), db_path, _work)


def update(root: Path, changed: list[tuple[Entry, Any]], removed: list[str], max_bytes: int) -> None:
    """Incremental: apply changed (entry, doc|None) and removed paths to a copy of the DB, then swap it in."""
    db_path = root / DB_REL
    tmp = temp_path(db_path)
    shutil.copyfile(db_path, tmp)

    def _work(con: sqlite3.Connection) -> None:
        for rel in removed + [e.rel for e, _ in changed]:
            remove_doc(con, rel)
        for entry, doc in changed:
            if doc is not None:
                add_doc(con, entry, doc, max_bytes)

    _commit_and_swap(tmp, db_path, _work)


# ---------------------------------------------------------------------------
# Find
# ---------------------------------------------------------------------------
def _match_expr(tokens: list[str], min_len: int = 1) -> str:
    toks = [t.replace('"', '""') for t in tokens if len(t) >= min_len]
    return " OR ".join(f'"{t}"' for t in toks)


def _ranked(con: sqlite3.Connection, table: str, expr: str, limit: int, category: str | None = None) -> list[int]:
    """Top `limit` chunk ids by BM25; the optional category predicate is applied in SQL (before LIMIT)."""
    if not expr:
        return []
    try:
        if category:
            rows = con.execute(
                f"SELECT {table}.rowid FROM {table} JOIN chunks c ON c.id = {table}.rowid "
                f"WHERE {table} MATCH ? AND c.category = ? ORDER BY bm25({table}, 1.0, 3.0, 5.0) LIMIT ?",
                (expr, category, limit),
            ).fetchall()
        else:
            rows = con.execute(
                f"SELECT rowid FROM {table} WHERE {table} MATCH ? ORDER BY bm25({table}, 1.0, 3.0, 5.0) LIMIT ?",
                (expr, limit),
            ).fetchall()
    except sqlite3.Error:
        return []
    return [r[0] for r in rows]


def rrf(rankings: list[list[int]], k: int = 60) -> dict[int, float]:
    scores: dict[int, float] = {}
    for ranking in rankings:
        for pos, rid in enumerate(ranking, 1):
            scores[rid] = scores.get(rid, 0.0) + 1.0 / (k + pos)
    return scores


def clip_bytes(text: str, max_bytes: int) -> str:
    if _blen(text) <= max_bytes:
        return text
    while text and _blen(text + "…") > max_bytes:
        text = text[: max(0, min(len(text) - 1, int(len(text) * 0.95)))]
    return text.rstrip() + "…"


def make_snippet(content: str, start_line: int, tokens: list[str], max_bytes: int = 800) -> tuple[int, str]:
    """(line, text) around the first token hit; text <= max_bytes UTF-8 bytes, newlines folded."""
    low = fold(content)
    pos = -1
    for t in sorted(tokens, key=len, reverse=True):
        p = low.find(fold(t))
        if p >= 0 and (pos < 0 or p < pos):
            pos = p
    if pos < 0:
        pos = 0
    line = start_line + content.count("\n", 0, pos)
    begin = max(content.rfind("\n", 0, pos) + 1, pos - 120)  # start on the hit line (long lines: near the hit)
    text = re.sub(r"\s*\n\s*", " ⏎ ", content[begin:]).strip()
    return line, clip_bytes(text, max_bytes)


def query_tokens(query: str) -> list[str]:
    return list(dict.fromkeys(fold(t) for t in json_index.tokenize(query)))


def _stem(token: str) -> str:
    return token[: max(4, len(token) - 2)] if len(token) > 4 and token.isalpha() else token


def _identifiers(tokens: list[str]) -> list[re.Pattern[str]]:
    """Code identifiers (propose_2, ad_group, r10) must match exactly, as whole words."""
    return [
        re.compile(rf"(?<![a-z0-9_]){re.escape(t)}(?![a-z0-9_])")
        for t in tokens
        if "_" in t or (any(c.isdigit() for c in t) and any(c.isalpha() for c in t))
    ]


def _recency(path: str, today: dt.date) -> float:
    m = re.search(r"(20\d{2})-?(\d{2})-?(\d{2})", path)
    if not m:
        return 1.0
    try:
        age = (today - dt.date(int(m[1]), int(m[2]), int(m[3]))).days
    except ValueError:
        return 1.0
    return 1.0 if age <= 3 else 0.9 if age <= 10 else 0.75 if age <= 30 else 0.6


def _family(category: str, path: str, families: frozenset[str]) -> str:
    """Files of a `family` category whose names differ only in digits count as one family."""
    if category not in families:
        return path
    return f"{category}:" + re.sub(r"\d+", "#", path)


def find(
    root: Path,
    query: str,
    *,
    category: str | None = None,
    limit: int = 8,
    rrf_k: int = 60,
    snippet_bytes: int = 800,
    recency_categories: frozenset[str] = frozenset(),
    family_categories: frozenset[str] = frozenset(),
    snippets_per_file: int = 2,
    rerank: dict[str, Any] | None = None,
    priors: dict[str, Any] | None = None,
    commits: list[list[Any]] | None = None,
    goal: str | None = None,
) -> list[dict[str, Any]]:
    """File hits {score, path, category, lines, title, matched_sections, snippets[{line, loc, text}], spans, why}.

    `goal` boosts the files and identifiers it names. `rerank` / `priors` are the config sections of the same names (None or {} = plain RRF ranking).

    Raises FileNotFoundError when the DB is missing, sqlite3.Error when it is unusable.
    """
    db_path = root / DB_REL
    if not db_path.is_file():
        raise FileNotFoundError(str(db_path))
    k, snip_bytes = rrf_k, snippet_bytes
    tokens = query_tokens(query)
    if not tokens:
        return []
    rerank, priors = rerank or {}, priors or {}
    reranker = rank.Reranker(query, tokens, rerank)
    con = _connect_ro(db_path)
    try:
        depth = max(300, limit * 12)
        porter = _ranked(con, "fts_porter", _match_expr(tokens), depth, category)
        trigram = _ranked(con, "fts_trigram", _match_expr(tokens, 3), depth, category)
        rankings = [porter, trigram]
        variants = rank.query_variants(query, tokens) if rerank.get("identifier_variants") else []
        if variants:
            rankings.append(_ranked(con, "fts_trigram", _match_expr(variants, 3), depth, category))
        idents = rank.goal_identifiers(goal) if goal else []
        if idents:
            rankings.append(_ranked(con, "fts_trigram", _match_expr(idents, 3), depth, category))
        scores = rrf(rankings, k)
        # files named after the query are candidates even when long noisy files fill the BM25 pool
        files = {r[0]: r for r in con.execute("SELECT path, category, lines, title, weight FROM files")}
        named = [
            p for p, r in files.items()
            if (not category or r[1] == category) and sum(t in fold(p) for t in tokens if len(t) >= 3) >= min(2, len(tokens))
        ]
        for path in named[:100]:
            row = con.execute("SELECT id FROM chunks WHERE path=? ORDER BY id LIMIT 1", (path,)).fetchone()
            if row and row[0] not in scores:
                scores[row[0]] = 1.0 / (k + 60)
        if not scores:
            return []
        ids = list(scores)
        rows: dict[int, tuple[Any, ...]] = {}
        for i in range(0, len(ids), 500):
            part = ids[i : i + 500]
            q = f"SELECT id, path, heading, start_line, end_line, content FROM chunks WHERE id IN ({','.join('?' * len(part))})"
            for r in con.execute(q, part):
                rows[r[0]] = r
        by_file: dict[str, list[tuple[float, str, int, str, int]]] = {}
        for rid in sorted(ids, key=lambda x: -scores[x]):
            r = rows.get(rid)
            if r:
                by_file.setdefault(r[1], []).append((scores[rid], r[2], r[3], r[5], r[4]))
        stems = [_stem(t) for t in tokens]
        exact = _identifiers(tokens)
        today = dt.date.today()
        file_scores: dict[str, float] = {}
        for path, chunks in by_file.items():
            meta = files.get(path)
            if not meta or (category and meta[1] != category):
                continue
            # best chunks only: a long file must not win by having many weak ones
            base = sum(s * w for (s, *_), w in zip(chunks, (1.0, 0.25, 0.1)))
            path_f, title_f = fold(path), fold(str(meta[3]))
            text_f = "\n".join([path_f, title_f] + [fold(c[3]) for c in chunks[:5]])
            coverage = sum(s in text_f for s in stems) / len(stems)
            in_path = sum(s in path_f for s in stems) / len(stems)
            in_title = sum(s in title_f for s in stems) / len(stems)
            score = base * (0.3 + coverage) ** 2 * (1 + 1.2 * in_path + 0.6 * in_title) * float(meta[4] or 1.0)
            for rx in exact:
                if any(rx.search(fold(c[1])) for c in chunks[:5]) or rx.search(path_f):
                    score *= 2.5
                elif rx.search(text_f):
                    score *= 1.8
            if meta[1] in recency_categories:
                score *= _recency(path, today)
            file_scores[path] = score * reranker.factor(path, [c[3] for c in chunks])
        allowed = [p for p, r in files.items() if not category or r[1] == category]
        file_scores, why = rank.apply_priors(file_scores, allowed, commits or [], priors)
        if goal:
            usage: dict[str, tuple[set[str], set[str]]] = {}
            for name in idents:
                rx = re.compile(rf"(?<![a-z0-9_]){re.escape(name)}(?![a-z0-9_])")
                defining: set[str] = set()
                referencing: set[str] = set()
                for path, chunks in by_file.items():
                    for c in chunks:
                        if any(n.lower() == name for n in rank._DEF_RE.findall(c[3])):
                            defining.add(path)
                        elif rx.search(fold(c[3])):
                            referencing.add(path)
                usage[name] = (defining, referencing - defining)
            file_scores, goal_why = rank.personalize(file_scores, rank.mentioned_files(goal, allowed), usage)
            for path, reasons in goal_why.items():
                why[path] = why.get(path, []) + reasons
        ranked = sorted(((s, p) for p, s in file_scores.items()), key=lambda t: (-t[0], t[1]))
        out: list[dict[str, Any]] = []
        families: dict[str, int] = {}
        for score, path in ranked:
            _, cat, n_lines, title, _ = files[path]
            fam = _family(cat, path, family_categories)
            families[fam] = families.get(fam, 0) + 1
            if families[fam] > 2:
                continue
            sections: list[dict[str, Any]] = []
            snippets: list[dict[str, Any]] = []
            matched = by_file.get(path) or [  # surfaced by a prior only: show how the file starts
                (0.0, r[0], r[1], r[2], r[3]) for r in con.execute(
                    "SELECT heading, start_line, content, end_line FROM chunks WHERE path=? ORDER BY id LIMIT 1", (path,))
            ]
            for _, heading, start, content, _end in matched[:snippets_per_file]:
                line, text = make_snippet(content, start, tokens, snip_bytes)
                if heading and heading not in {sec["text"] for sec in sections}:
                    sections.append({"line": start, "text": heading})
                snippets.append({"line": line, "loc": f"{path}:{line}", "text": text})
            out.append(
                {
                    "score": round(score * 1000, 2),
                    "path": path,
                    "category": cat,
                    "lines": n_lines,
                    "title": title,
                    "matched_sections": sections,
                    "snippets": snippets,
                    "spans": [(m[2], m[4]) for m in by_file.get(path, [])[:5]],
                    "why": why.get(path, []),
                }
            )
            if len(out) >= limit:
                break
        return out
    finally:
        con.close()
