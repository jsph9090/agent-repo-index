"""Compact JSON index of files, titles and headings: the fallback when SQLite FTS5 is unavailable."""
from __future__ import annotations

import datetime as dt
import json
import re
from pathlib import Path
from typing import Any

from repo_index.sources import Entry
from repo_index.util import DATA_DIR, data_dir, fold, replace, temp_path

INDEX_FILE_REL = Path(DATA_DIR) / "file_index.json"

_TOKEN_RE = re.compile(r"[a-z0-9_\u00c0-\u1ef9]+")

STOPWORDS: frozenset[str] = frozenset({
    # Vietnamese function & generic task words (accented + ASCII)
    "va", "và", "cac", "các", "cua", "của", "cho", "can", "cần", "theo",
    "voi", "với", "trong", "tu", "từ", "den", "đến", "nay", "này", "khi",
    "de", "để", "la", "là", "co", "có", "khong", "không", "duoc", "được",
    "mot", "một", "nhung", "những", "toi", "tối", "uu", "ưu", "kiem", "kiểm",
    "tra", "ra", "rà", "soat", "soát", "nhanh", "moi", "mới", "cu", "cũ",
    "ve", "về", "lai", "lại", "hay", "hãy", "neu", "nếu", "thi", "thì",
    "nhu", "như", "dang", "đang", "da", "đã", "se", "sẽ", "lam", "làm",
    "xem", "phan", "tich",
    # English function & generic task words
    "the", "and", "for", "with", "from", "this", "that", "into", "all",
    "are", "was", "not", "how", "what", "when", "where", "which", "file",
    "files", "task", "fix", "add", "update", "check", "run", "test", "use",
})


def tokenize(text: str) -> list[str]:
    raw = [t for t in _TOKEN_RE.findall(text.lower()) if len(t) >= 2]
    return [t for t in raw if t not in STOPWORDS] or raw


def json_row(entry: Entry, doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "path": entry.rel,
        "category": entry.category,
        "size": entry.size,
        "lines": doc["lines"],
        "title": doc["title"],
        "sections": doc["sections"],
    }


def write_json_index(root: Path, rows: list[dict[str, Any]]) -> None:
    data_dir(root)
    out = root / INDEX_FILE_REL
    tmp = temp_path(out)
    payload = {"version": 1, "built_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"), "files": rows}
    tmp.write_text(json.dumps(payload, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    replace(tmp, out)


def read_rows(root: Path) -> list[dict[str, Any]]:
    return json.loads((root / INDEX_FILE_REL).read_text(encoding="utf-8")).get("files") or []


def find_files(root: Path, query: str, *, category: str | None = None, limit: int = 8) -> list[dict[str, Any]]:
    q_tokens = [fold(t) for t in tokenize(query)]
    if not q_tokens:
        return []
    q_lower = fold(query.strip())
    scored: list[tuple[int, str, dict[str, Any]]] = []
    for item in read_rows(root):
        if category and item.get("category") != category:
            continue
        path_l = fold(str(item.get("path", "")))
        title_l = fold(str(item.get("title", "")))
        score = (12 if q_lower in path_l else 0) + (10 if q_lower in title_l else 0)
        score += sum((5 if t in path_l else 0) + (4 if t in title_l else 0) for t in q_tokens)
        matched: list[dict[str, Any]] = []
        for sec in item.get("sections") or []:
            sec_l = fold(str(sec.get("text", "")))
            hits = sum(t in sec_l for t in q_tokens)
            if hits:
                score += hits * 3 + (4 if q_lower in sec_l else 0)
                matched.append(sec)
        if score >= 1:
            scored.append((-score, item["path"], {
                "score": score, "path": item["path"], "category": item["category"], "lines": item["lines"],
                "title": item["title"], "matched_sections": matched[:4], "snippets": [],
            }))
    scored.sort(key=lambda x: x[:2])
    return [row for *_, row in scored[:limit]]
