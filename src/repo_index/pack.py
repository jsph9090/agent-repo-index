"""Context packing under a byte budget, file outlines and per-session "already sent" state.

A file is cut into syntactic units (function / method / class header / section). `pack` fills the budget with the
units that match the query, breadth first over the ranked files, grows them with neighbouring units, and falls back
to a signature outline for a file whose matching unit does not fit. All text goes through the same secret filter as
the index.
"""
from __future__ import annotations

import ast
import hashlib
import json
import re
import time
from pathlib import Path
from typing import Any

from repo_index import sources
from repo_index.secrets import is_secret_path
from repo_index.util import DATA_DIR, data_dir, fold, replace, temp_path

SESSIONS_REL = Path(DATA_DIR) / "sessions"
SESSION_TTL_SEC = 6 * 3600
SESSION_MAX_ENTRIES = 2000  # per session, oldest dropped
SESSION_MAX_FILES = 50
PACK_LIMIT = 12  # ranked files considered when the caller gives no limit
MIN_KB, MAX_KB = 0.5, 256.0
OUTLINE_MAX_BYTES = 8192
_TEXT_UNIT_BYTES = 1536
_SIG_BYTES = 120
_ALREADY = "already sent in this session"

_BRACE_EXT = {".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".swift", ".c", ".h",
              ".cpp", ".hpp", ".cs", ".rb", ".php", ".sh", ".ps1"}
_TOP_RE = re.compile(
    r"^(?:(?:export|default|public|private|protected|internal|static|final|abstract|async|unsafe|pub(?:\([a-z]+\))?)\s+)*"
    r"(?:def|class|function\b\*?|func|fn|fun|struct|interface|type|enum|trait|impl|const|let|var|module|namespace)\b"
    r"|^[A-Za-z_][\w \t*&<>\[\],:]*\b[A-Za-z_]\w*\s*\([^;]*\)?\s*\{?\s*$"  # C-like definition with a return type
)
_MEMBER_RE = re.compile(
    r"^\s+(?:(?:export|public|private|protected|internal|static|final|abstract|async|override|virtual|pub(?:\([a-z]+\))?)\s+)*"
    r"(?:(?:def|class|function\b\*?|func|fn|fun|interface|enum|struct|trait)\b"
    r"|(?!(?:if|for|while|switch|catch|return|else)\b)(?:[\w<>\[\]]+\s+)?[A-Za-z_]\w*\s*\([^;=]*\)\s*(?::\s*[\w<>\[\]| .]+)?\s*\{\s*$)"
)
_COMMENT_RE = re.compile(r"^\s*(?://|/\*|\*|#|@)")


def _blen(text: str) -> int:
    return len(text.encode("utf-8", "replace"))


def _clip(text: str, max_bytes: int = _SIG_BYTES) -> str:
    if _blen(text) <= max_bytes:
        return text
    return text.encode("utf-8", "replace")[: max_bytes - 3].decode("utf-8", "ignore") + "…"


# ---------------------------------------------------------------------------
# Outline + units
# ---------------------------------------------------------------------------
def _py_entries(lines: list[str]) -> list[tuple[int, int, int, str]] | None:
    try:
        tree = ast.parse("\n".join(lines))
    except (SyntaxError, ValueError, RecursionError):
        return None
    out: list[tuple[int, int, int, str]] = []

    def walk(body: list[ast.stmt], depth: int) -> None:
        for node in body:
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                continue
            start = min([node.lineno] + [d.lineno for d in node.decorator_list])
            sig: list[str] = []
            for line in lines[node.lineno - 1 : node.lineno + 3]:
                sig.append(line.strip())
                if line.split("#")[0].rstrip().endswith(":"):
                    break
            out.append((start, node.end_lineno or node.lineno, depth, _clip(" ".join(sig).rstrip(":"))))
            if isinstance(node, ast.ClassDef):
                walk(node.body, depth + 1)

    walk(tree.body, 0)
    return out


def _starts_to_entries(starts: list[tuple[int, int, str]], lines: list[str]) -> list[tuple[int, int, int, str]]:
    """(line, depth, label) -> (start, end, depth, label): an entry ends before the next one not nested in it."""
    out: list[tuple[int, int, int, str]] = []
    for i, (start, depth, label) in enumerate(starts):
        end = next((s - 1 for s, d, _ in starts[i + 1 :] if d <= depth), len(lines))
        while end > start and (not lines[end - 1].strip() or _COMMENT_RE.match(lines[end - 1])):
            end -= 1
        out.append((start, end, depth, label))
    return out


def outline_entries(lines: list[str], ext: str) -> list[tuple[int, int, int, str]]:
    """Symbols / headings as (start_line, end_line, depth, label), in file order; [] when none are recognised."""
    if ext == ".py":
        found = _py_entries(lines)
        if found is not None:
            return found
    starts: list[tuple[int, int, str]] = []
    fence = False
    for i, line in enumerate(lines, 1):
        if ext == ".md":
            if line.lstrip().startswith(("```", "~~~")):
                fence = not fence
            m = None if fence else re.match(r"^(#{1,6})\s+(.+?)\s*#*\s*$", line)
            if m:
                starts.append((i, len(m.group(1)) - 1, _clip(f"{m.group(1)} {m.group(2)}")))
        elif ext == ".py":  # unparsable file
            m = re.match(r"^(\s*)(?:async\s+)?(?:def|class)\s+\w+", line)
            if m:
                starts.append((i, 1 if m.group(1) else 0, _clip(line.strip().rstrip(":"))))
        elif ext in _BRACE_EXT:
            if _TOP_RE.match(line) or _MEMBER_RE.match(line):
                starts.append((i, 1 if line[:1].isspace() else 0, _clip(line.strip().rstrip("{").rstrip())))
        elif ext in (".yaml", ".yml"):
            m = re.match(r"^([A-Za-z0-9_.-]+)\s*:", line)
            if m:
                starts.append((i, 0, m.group(1)))
        elif ext == ".toml":
            if re.match(r"^\[.+\]", line):
                starts.append((i, 0, _clip(line.strip())))
        elif ext == ".html":
            m = re.search(r"<h([1-3])[^>]*>(.*?)</h\1>", line, re.IGNORECASE)
            if m:
                starts.append((i, int(m.group(1)) - 1, _clip(re.sub(r"<[^>]+>", "", m.group(2)).strip())))
    return _starts_to_entries(starts, lines)


def split_units(lines: list[str], ext: str) -> list[tuple[int, int, str]]:
    """Contiguous (start_line, end_line, label) partition. Code units are never cut; long prose is, at blank lines."""
    entries = outline_entries(lines, ext)
    labels: dict[int, str] = {}
    cuts = {1}
    for start, end, _, label in entries:
        while start > 1 and ext != ".md" and _COMMENT_RE.match(lines[start - 2]):
            start -= 1  # the leading comment belongs to the definition
        cuts.update((start, end + 1))
        labels[start] = label
    code = ext == ".py" or ext in _BRACE_EXT
    if not entries:
        cuts.update(i + 1 for i in range(1, len(lines)) if not lines[i - 1].strip() and lines[i].strip())
    ordered = sorted(c for c in cuts if 1 <= c <= len(lines))
    units: list[tuple[int, int, str]] = []
    for i, start in enumerate(ordered):
        end = ordered[i + 1] - 1 if i + 1 < len(ordered) else len(lines)
        label = labels.get(start, "")
        if not (code and label):
            size, first = 0, start
            for n in range(start, end + 1):
                size += _blen(lines[n - 1]) + 1
                if n < end and (size >= 2 * _TEXT_UNIT_BYTES or (size >= _TEXT_UNIT_BYTES and not lines[n - 1].strip())):
                    units.append((first, n, label))
                    first, size = n + 1, 0
            start = first
        units.append((start, end, label))
    return [u for u in units if any(lines[n - 1].strip() for n in range(u[0], u[1] + 1))]


# ---------------------------------------------------------------------------
# Session state ("already sent")
# ---------------------------------------------------------------------------
def content_hash(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]


class Session:
    """(path, start, end, content hash) sent so far, in `.repo-index/sessions/`. An empty id keeps nothing."""

    def __init__(self, root: Path, session_id: str | None):
        self.path: Path | None = None
        self.sent: dict[tuple[str, int, int, str], None] = {}
        self.dirty = False
        if not session_id:
            return
        self.root = root
        name = hashlib.sha256(str(session_id).encode("utf-8", "replace")).hexdigest()[:24]
        self.path = root / SESSIONS_REL / f"{name}.json"
        try:
            if time.time() - self.path.stat().st_mtime <= SESSION_TTL_SEC:
                for p, start, end, digest in json.loads(self.path.read_text(encoding="utf-8"))["sent"]:
                    self.sent[(p, start, end, digest)] = None
        except (OSError, ValueError, KeyError, TypeError):
            pass

    def seen(self, path: str, start: int, end: int, text: str) -> bool:
        return (path, start, end, content_hash(text)) in self.sent

    def add(self, path: str, start: int, end: int, text: str) -> None:
        if self.path:
            self.sent[(path, start, end, content_hash(text))] = None
            self.dirty = True

    def save(self) -> None:
        """Best effort; also expires old sessions. A lost write only means a block is sent again."""
        if not self.path or not self.dirty:
            return
        try:
            data_dir(self.root)
            self.path.parent.mkdir(exist_ok=True)
            tmp = temp_path(self.path)
            tmp.write_text(json.dumps({"sent": list(self.sent)[-SESSION_MAX_ENTRIES:]}), encoding="utf-8")
            replace(tmp, self.path)
            files = sorted(self.path.parent.iterdir(), key=lambda p: -p.stat().st_mtime)
            for n, other in enumerate(files):
                if n >= SESSION_MAX_FILES or time.time() - other.stat().st_mtime > SESSION_TTL_SEC:
                    other.unlink(missing_ok=True)
        except OSError:
            pass


def dedup_snippets(hits: list[dict[str, Any]], session: Session) -> None:
    """Snippet mode: a snippet already returned in this session becomes a one-line reference."""
    for hit in hits:
        for snip in hit.get("snippets") or []:
            line = int(snip["line"])
            if session.seen(hit["path"], line, line, snip["text"]):
                snip["text"] = f"[{_ALREADY}]"
            else:
                session.add(hit["path"], line, line, snip["text"])
    session.save()


# ---------------------------------------------------------------------------
# Reading (through the index's secret filter)
# ---------------------------------------------------------------------------
def read_clean(renderer: sources.Renderer, rel: str, path: Path, sub: str | None = None) -> list[str] | None:
    """Redacted lines of a file, or None when the index would refuse it. `sub`: path below an external source."""
    if is_secret_path(rel) or (sub is not None and is_secret_path(sub, external=True)):
        return None
    doc = renderer(sources.Entry(rel, path, "", 1.0, "text", 0, 0))
    return None if doc is None else doc["text"].splitlines()


# ---------------------------------------------------------------------------
# Packing
# ---------------------------------------------------------------------------
class _File:
    def __init__(self, hit: dict[str, Any], lines: list[str], tokens: list[str], idents: list[str], session: Session):
        self.hit, self.lines, self.path = hit, lines, hit["path"]
        ext = Path(self.path).suffix.lower()
        self.units = split_units(lines, ext)
        self.texts = ["\n".join(lines[s - 1 : e]) for s, e, _ in self.units]
        self.sent = [session.seen(self.path, s, e, t) for (s, e, _), t in zip(self.units, self.texts)]
        spans = hit.get("spans") or []
        self.scores: list[float] = []
        for (start, end, label), text in zip(self.units, self.texts):
            low, name = fold(text), fold(label)
            score = sum((t in low) + 2 * (t in name) for t in tokens)
            score += sum(2 * (i in low) + 4 * (i in name) for i in idents)
            if score:  # prefer the part the index matched, and dense blocks over long ones
                score *= 1.3 if any(a <= end and start <= b for a, b in spans) else 1.0
                score /= 1 + _blen(text) / 8192
            self.scores.append(score)
        self.chosen: set[int] = set()
        self.signatures: list[str] = []
        self.entries = outline_entries(lines, ext)

    @property
    def ranked(self) -> list[int]:
        return sorted((i for i, s in enumerate(self.scores) if s > 0), key=lambda i: (-self.scores[i], i))

    def title(self, note: str = "") -> str:
        why = f" via {', '.join(self.hit['why'])}" if self.hit.get("why") else ""
        stale = " STALE" if self.hit.get("stale") else ""
        return f"== {self.path} [{self.hit.get('category', '')}] {len(self.lines)}L{why}{stale}{note}"

    def render(self, chosen: set[int] | None = None) -> str:
        chosen = self.chosen if chosen is None else chosen
        if not chosen:
            if not self.signatures:
                return ""
            note = " outline (block does not fit; read the ranges)"
            return "\n".join([self.title(note), *self.signatures])
        runs: list[list[int]] = []
        for i in sorted(chosen):
            prev = runs[-1][-1] if runs else None
            if prev == i - 1 and self.sent[prev] == self.sent[i]:
                runs[-1].append(i)
            else:
                runs.append([i])
        out = [self.title()]
        for run in runs:
            start, end = self.units[run[0]][0], self.units[run[-1]][1]
            if self.sent[run[0]]:
                out.append(f"-- {self.path}:{start}-{end} {_ALREADY}")
            else:
                label = next((self.units[i][2] for i in run if self.units[i][2]), "")
                out.append(f"-- {self.path}:{start}-{end}  {label}".rstrip())
                out.extend(self.lines[start - 1 : end])
        return "\n".join(out)

    def signature_lines(self, room: int) -> list[str]:
        """As many outline lines as fit in `room` bytes, matching symbols first, listed in file order."""
        def weight(n: int) -> float:
            start, end = self.entries[n][:2]
            # overlap, not containment: a unit starts at the leading comment, above its symbol
            return max((self.scores[i] for i, u in enumerate(self.units) if u[0] <= end and start <= u[1]), default=0.0)

        used = _blen(self.title(" outline (block does not fit; read the ranges)")) + 2
        picked: list[int] = []
        for n in sorted(range(len(self.entries)), key=lambda n: (-weight(n), n)):
            size = _blen(_outline_line(self.entries[n])) + 1
            if used + size > room:
                continue
            used += size
            picked.append(n)
        return [_outline_line(self.entries[n]) for n in sorted(picked)]


def _outline_line(entry: tuple[int, int, int, str]) -> str:
    start, end, depth, label = entry
    return f"  {'  ' * depth}{start}-{end}  {label}"


def clamp_kb(value: Any) -> float:
    try:
        kb = float(value)
    except (TypeError, ValueError):
        raise ValueError("budget must be a number of KB") from None
    if not kb > 0:
        raise ValueError("budget must be above 0 KB")
    return min(max(kb, MIN_KB), MAX_KB)


def pack(
    root: Path,
    cfg: dict[str, Any],
    hits: list[dict[str, Any]],
    *,
    budget: int,
    tokens: list[str],
    idents: list[str] | None = None,
    session: Session | None = None,
) -> tuple[str, list[dict[str, Any]]]:
    """(text of at most `budget` UTF-8 bytes, [{path, snippets: [{text}]}] of the files actually included)."""
    from repo_index import engine  # engine imports this module

    session = session or Session(root, None)
    renderer = sources.Renderer(cfg)
    idents = [fold(i) for i in idents or []]
    files: list[_File] = []
    for hit in hits:
        try:
            path, _, below = engine.locate(root, cfg, hit["path"])
        except OSError:
            continue
        lines = read_clean(renderer, hit["path"], path, below)
        if lines:
            files.append(_File(hit, lines, tokens, idents, session))
    if not files:
        return "no matches", []

    reserve = min(480, budget // 6)  # header and the "what was cut" footer
    room = budget - reserve
    sizes: dict[int, int] = {}

    def used() -> int:
        return sum(sizes.values())

    def try_add(n: int, extra: set[int], cap: int | None = None) -> bool:
        f = files[n]
        size = _blen(f.render(f.chosen | extra)) + 1
        if (cap is not None and size > cap) or used() - sizes.get(n, 0) + size > room:
            return False
        f.chosen |= extra
        sizes[n] = size
        return True

    share = max(700, room // min(len(files), 8))
    for n, f in enumerate(files):  # pass 1, breadth: one block per file in rank order
        cap = max(share, room // 2) if n == 0 else share
        # surfaced by goal or priors only (no body match): the file from its top
        ranked = f.ranked or ([0] if f.units else [])
        if ranked and try_add(n, set(range(len(f.units))), cap):
            continue  # the whole file is small
        for i in ranked:  # cheap references first
            if f.sent[i]:
                try_add(n, {i}, cap)
        if any(try_add(n, {i}, cap) for i in [i for i in ranked if not f.sent[i]][:3]) or f.chosen:
            continue
        f.signatures = f.signature_lines(min(cap, room - used()) - 1)
        if f.signatures:
            sizes[n] = _blen(f.render()) + 1
        elif not f.entries:
            for i in ranked:
                if try_add(n, {i}):
                    break

    for n, f in enumerate(files):  # leftover room: turn an outline into its best block
        if f.units and not f.chosen and (f.signatures or not f.ranked):
            old = sizes.pop(n, 0)
            fits = not f.ranked and try_add(n, set(range(len(f.units))))
            if not (fits or any(try_add(n, {i}) for i in f.ranked[:3] or [0])) and old:
                sizes[n] = old

    queues = {n: [i for i in f.ranked if i not in f.chosen] for n, f in enumerate(files) if f.chosen}
    while any(queues.values()):  # pass 2: further matching blocks, one per file per round
        for n, queue in queues.items():
            while queue and not (queue[0] not in files[n].chosen and try_add(n, {queue[0]})):
                queue.pop(0)
            if queue:
                queue.pop(0)

    grew = True
    while grew:  # pass 3: neighbouring blocks
        grew = False
        for n, f in enumerate(files):
            near = sorted({j for i in f.chosen for j in (i + 1, i - 1) if 0 <= j < len(f.units)} - f.chosen)
            grew = any(try_add(n, {j}) for j in near) or grew

    body: list[str] = []
    included: list[dict[str, Any]] = []
    for f in files:
        text = f.render()
        if not text:
            continue
        body.append(text)
        included.append({"path": f.path, "snippets": [{"text": text}]})
        for i in f.chosen:
            session.add(f.path, f.units[i][0], f.units[i][1], f.texts[i])
    session.save()

    cut: list[str] = []
    for f in files:
        if not f.render():
            cut.append(f"{f.path}:1-{len(f.lines)}")
    for f in files:
        cut += [f"{f.path}:{f.units[i][0]}-{f.units[i][1]}" for i in f.ranked if f.chosen and i not in f.chosen]
    head = f"packed {len(included)}/{len(files)} files, budget {budget / 1024:g}KB"
    out = [head, *body]
    left = budget - sum(_blen(t) + 1 for t in out)
    if cut:
        lead = "cut (read these ranges, run `outline <file>`, or raise the budget):"
        shown: list[str] = []
        for item in cut:
            more = len(cut) - len(shown) - 1
            tail = f" +{more} more" if more else ""
            if _blen(f"{lead} {', '.join([*shown, item])}{tail}") + 1 > left:
                break
            shown.append(item)
        line = f"{lead} {', '.join(shown)}" + (f" +{len(cut) - len(shown)} more" if len(cut) > len(shown) else "")
        if _blen(line) + 1 > left:
            line = f"cut: {len(cut)} ranges"
        if _blen(line) + 1 <= left:
            out.append(line)
    return "\n".join(out), included


# ---------------------------------------------------------------------------
# Outline
# ---------------------------------------------------------------------------
def outline(root: Path, cfg: dict[str, Any], file: str) -> str:
    """Headings / symbols of one file with line ranges. Only files inside the repo or an external source."""
    from repo_index import engine

    raw = str(file or "").strip()
    if not raw:
        raise ValueError("outline needs a file path")
    base = root.resolve()
    if raw.replace("\\", "/").startswith(sources.EXTERNAL_PREFIX + "/") and not (base / raw).is_file():
        rel = raw.replace("\\", "/")
        try:
            path, rel, below = engine.locate(base, cfg, rel)
        except OSError:
            raise ValueError(f"not in a configured source: {raw}") from None
        if below is None or sources.pruned(below):
            raise ValueError(f"not in a configured source: {raw}")
    else:
        below = None
        path = (base / raw).resolve()
        try:
            rel = path.relative_to(base).as_posix()
        except ValueError:
            raise ValueError(f"outside the repository: {raw}") from None
    if not path.is_file():
        raise ValueError(f"no such file: {raw}")
    if rel.split("/")[0] in (DATA_DIR, ".git"):
        raise ValueError(f"not readable through outline: {raw}")
    if sources.path_excluded(cfg, rel, sub=below):
        raise ValueError(f"not readable through outline (excluded or filtered as sensitive): {raw}")
    lines = read_clean(sources.Renderer(cfg), rel, path, below)
    if lines is None:
        raise ValueError(f"not readable through outline (binary or filtered as sensitive): {raw}")
    entries = outline_entries(lines, path.suffix.lower())
    if not entries:  # no symbols: the first line of each block
        entries = [(s, e, 0, _clip(lines[s - 1].strip(), 80)) for s, e, _ in split_units(lines, path.suffix.lower())]
    out = [f"{rel}  {len(lines)}L  (start-end  symbol; read a range with offset/limit)"]
    size = _blen(out[0])
    for n, entry in enumerate(entries):
        line = _outline_line(entry)
        size += _blen(line) + 1
        if size > OUTLINE_MAX_BYTES - 64:
            out.append(f"  +{len(entries) - n} more from line {entry[0]}")
            break
        out.append(line)
    return "\n".join(out)
