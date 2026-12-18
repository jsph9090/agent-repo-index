"""Freshness (incremental refresh under a lock), search and status.

State: `.repo-index/state.json` (git HEAD, config hash, mtime+size per source file). A refresh re-reads only files
whose mtime/size changed, writes each index to a temp file and swaps it in, under one lock.
"""
from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import os
import socket
import sqlite3
import threading
import time
import uuid
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterator

from repo_index import __version__, decide, fts_index, history, json_index, pack, rank, secrets, sources
from repo_index.config import load_config
from repo_index.util import DATA_DIR, data_dir, git, replace, temp_path

STATE_REL = Path(DATA_DIR) / "state.json"
LOCK_REL = Path(DATA_DIR) / ".refresh.lock"
LAST_EVAL_REL = Path(DATA_DIR) / "last_eval.json"
LOCK_STALE_SEC = 600  # without a heartbeat
LOCK_HEARTBEAT_SEC = 30.0


def git_head(root: Path) -> str:
    return (git(root, "rev-parse", "HEAD") or "").strip()


def config_hash(cfg: dict[str, Any]) -> str:
    indexed = {k: v for k, v in cfg.items() if k not in ("rank", "priors", "stats", "decision")}  # not index-time
    raw = json.dumps(indexed, sort_keys=True, default=str) + f"|{fts_index.SCHEMA_VERSION}|{__version__}|{secrets.RULES_VERSION}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]


def load_state(root: Path) -> dict[str, Any]:
    try:
        data = json.loads((root / STATE_REL).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def write_json(path: Path, data: Any) -> None:
    tmp = temp_path(path)
    tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    replace(tmp, path)


def _diff(state: dict[str, Any], entries: list[sources.Entry]) -> tuple[list[sources.Entry], list[str]]:
    old = state.get("sigs") or {}
    live = {e.rel for e in entries}
    return [e for e in entries if old.get(e.rel) != e.sig], [rel for rel in old if rel not in live]


def _host() -> str:
    return f"{os.name}:{socket.gethostname()}"


def _pid_alive(pid: int) -> bool:
    if os.name != "nt":
        try:
            os.kill(pid, 0)
        except ProcessLookupError:
            return False
        except OSError:
            return True
        return True
    import ctypes  # os.kill(pid, 0) would send a console event on Windows

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.restype = ctypes.c_void_p
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ctypes.get_last_error() == 5  # access denied: it exists
    try:
        code = ctypes.c_ulong()
        ok = kernel32.GetExitCodeProcess(ctypes.c_void_p(handle), ctypes.byref(code))
        return not ok or code.value == 259  # STILL_ACTIVE
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(handle))


@contextlib.contextmanager
def _mutex(path: Path, wait: float = 0.0) -> Iterator[bool]:
    """Short OS-level lock (released by the OS if the process dies) around every check-then-change of the lock file."""
    fd = os.open(str(path.with_name(path.name + ".guard")), os.O_CREAT | os.O_RDWR)
    deadline = time.monotonic() + wait
    held = False
    try:
        while True:
            try:
                if os.name == "nt":
                    import msvcrt

                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl

                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                held = True
                break
            except OSError:
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.01)
        yield held
    finally:
        if held and os.name == "nt":
            import msvcrt

            with contextlib.suppress(OSError):
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        os.close(fd)


def _lock_info(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _abandoned(path: Path) -> bool:
    """The owner's process is gone, or its heartbeat stopped long ago."""
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    if age > LOCK_STALE_SEC:
        return True
    info = _lock_info(path)
    pid = info.get("pid")
    return info.get("host") == _host() and isinstance(pid, int) and pid > 0 and not _pid_alive(pid)


def _create_lock(path: Path, token: str) -> bool:
    try:
        fd = os.open(str(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except OSError:  # held (Windows may report PermissionError while it is being deleted)
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        json.dump({"pid": os.getpid(), "host": _host(), "time": time.time(), "token": token}, fh)
    return True


def _heartbeat(path: Path, token: str, stop: threading.Event) -> None:
    while not stop.wait(LOCK_HEARTBEAT_SEC):
        with contextlib.suppress(OSError), _mutex(path, 1.0):
            if _lock_info(path).get("token") == token:
                os.utime(path)


def _release(path: Path, token: str) -> None:
    with _mutex(path, 5.0):
        for _ in range(40):
            if _lock_info(path).get("token") != token:  # taken over: not ours to delete
                return
            try:
                path.unlink()
                return
            except OSError:
                time.sleep(0.05)


@contextlib.contextmanager
def _lock(root: Path, wait: float) -> Iterator[bool]:
    data_dir(root)
    path = root / LOCK_REL
    token = uuid.uuid4().hex
    deadline = time.monotonic() + wait
    while True:
        held = _create_lock(path, token)
        if not held and _abandoned(path):
            with _mutex(path) as mine:
                if mine and _abandoned(path):  # re-check: another waiter may have replaced it
                    with contextlib.suppress(OSError):
                        path.unlink()
                    held = _create_lock(path, token)
        if held or time.monotonic() >= deadline:
            break
        time.sleep(0.1)
    stop = threading.Event()
    beat = threading.Thread(target=_heartbeat, args=(path, token, stop), daemon=True)
    if held:
        beat.start()
    try:
        yield held
    finally:
        if held:
            stop.set()
            beat.join()
            _release(path, token)


def is_built(root: Path) -> bool:
    return (root / json_index.INDEX_FILE_REL).is_file()


def refresh(root: Path, *, full: bool = False, wait: float = 30.0) -> dict[str, Any]:
    """Bring both indexes up to date. status: full | incremental | fresh | busy."""
    started = time.monotonic()
    cfg = load_config(root)
    max_bytes = int(float(cfg["search"].get("chunk_kb", 4)) * 1024)
    with _lock(root, wait) as held:
        if not held:
            return {"status": "busy", "detail": "another process is refreshing the index"}
        state = load_state(root)
        entries, warnings = sources.scan(root, cfg)
        cfg_hash = config_hash(cfg)
        use_fts = fts_index.fts5_available()
        changed, removed = _diff(state, entries)
        full = (
            full
            or state.get("config") != cfg_hash
            or not is_built(root)
            or (use_fts and not fts_index.schema_ok(root / fts_index.DB_REL))
            or len(changed) + len(removed) > max(50, len(entries) // 2)
        )
        res: dict[str, Any] = {"warnings": warnings}
        if not full and not changed and not removed:
            res.update(status="fresh", changed=0, removed=0)
        else:
            render = sources.Renderer(cfg)

            def _render(targets: list[sources.Entry]) -> tuple[list, list]:
                docs = [(e, render(e)) for e in targets]
                return docs, [json_index.json_row(e, d) for e, d in docs if d is not None]

            if not full:
                docs, rows = _render(changed)
                drop = set(removed) | {e.rel for e in changed}
                try:
                    kept = json_index.read_rows(root)
                    if use_fts:
                        fts_index.update(root, docs, removed, max_bytes)
                    rows = sorted([r for r in kept if r["path"] not in drop] + rows, key=lambda r: r["path"])
                    res.update(status="incremental", changed=len(changed))
                except (ValueError, sqlite3.Error):  # damaged index: rebuild from scratch
                    full = True
            if full:
                docs, rows = _render(entries)
                if use_fts:
                    res["fts"] = fts_index.build(root, docs, max_bytes)
                res.update(status="full", changed=len(entries))
            json_index.write_json_index(root, rows)
            res.update(removed=len(removed), files=len(rows))
        built_at = state.get("built_at") if res["status"] == "fresh" else None
        write_json(root / STATE_REL, {
            "built_at": built_at or dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "head": git_head(root),
            "config": cfg_hash,
            "sigs": {e.rel: e.sig for e in entries},
        })
    res["seconds"] = round(time.monotonic() - started, 2)
    return res


def find(root: Path, query: str, *, category: str | None = None, limit: int = 8,
         auto_refresh: bool = True, overrides: dict[str, Any] | None = None,
         goal: str | None = None) -> tuple[str, list[dict[str, Any]]]:
    """('fts5', hits), or ('json', hits) when FTS5 or its DB is unavailable.

    A hit whose file no longer matches the indexed state has `stale: True`. `overrides` replaces keys of the
    `rank` / `priors` config sections (used by evaluations).
    `goal` (the task at hand) boosts the files and identifiers it names.
    """
    limit = max(1, min(int(limit), 50))
    if auto_refresh or not is_built(root):
        try:
            refresh(root, wait=5.0)
        except (OSError, sqlite3.Error):
            if not is_built(root):
                raise
    cfg = load_config(root)
    search = cfg["search"]
    for section, values in (overrides or {}).items():
        cfg[section] = {**(cfg.get(section) or {}), **values}
    priors = cfg.get("priors") or {}
    if fts_index.fts5_available() and fts_index.schema_ok(root / fts_index.DB_REL):
        rows = [s for s in cfg.get("sources") or [] if isinstance(s, dict)]
        commits = history.load(root, priors) if priors.get("cochange") or priors.get("hot") else []
        try:
            return "fts5", _flag_stale(root, cfg, fts_index.find(
                root, query, category=category, limit=limit,
                rrf_k=int(search.get("rrf_k", 60)), snippet_bytes=int(search.get("snippet_bytes", 800)),
                recency_categories=frozenset(str(s.get("category")) for s in rows if s.get("recency")),
                family_categories=frozenset(str(s.get("category")) for s in rows if s.get("family")),
                rerank=cfg.get("rank"), priors=priors, commits=commits, goal=goal,
            ))
        except (FileNotFoundError, sqlite3.Error):
            pass
    hits = json_index.find_files(root, query, category=category, limit=limit)
    if goal:
        named = rank.mentioned_files(goal, [h["path"] for h in hits])
        hits.sort(key=lambda h: -named.get(h["path"], 0.0))
    return "json", _flag_stale(root, cfg, hits)


def find_context(root: Path, query: str | None = None, *, goal: str | None = None, budget_kb: float | None = None,
                 session: str | None = None, category: str | None = None, limit: int | None = None,
                 auto_refresh: bool = True, rerank: str | None = None) -> dict[str, Any]:
    """`find` as an agent reads it: {engine, hits, text, returned}.

    With `budget_kb` the text is packed source blocks within that many KB, else the usual snippet listing.
    With `session` what was already sent becomes a one-line reference. `returned` is what the statistics count.
    With `rerank` (local or jev) a decision backend filters / reorders the files first; see `repo_index.decide`.
    """
    goal = (goal or "").strip() or None
    query = (query or "").strip() or goal
    if not query:
        raise ValueError("a query or a goal is required")
    budget = None if budget_kb is None else int(pack.clamp_kb(budget_kb) * 1024)
    wanted = max(1, min(int(limit or (pack.PACK_LIMIT if budget else 8)), 50))
    pool = wanted
    if rerank == "jev" and not decide.unavailable(decide.settings(load_config(root))):
        pool = max(wanted, pack.PACK_LIMIT)  # something to filter from
    name, hits = find(root, query, category=category, limit=pool, auto_refresh=auto_refresh, goal=goal)
    warnings: list[str] = []
    if rerank:
        hits, note = decide.rerank(root, load_config(root), rerank, goal or query, hits, wanted)
        warnings = [note] if note else []
    sent = pack.Session(root, session)
    if budget is None:
        pack.dedup_snippets(hits, sent)
        return {"engine": name, "hits": hits, "text": format_hits(hits), "returned": hits, "warnings": warnings}
    text, included = pack.pack(
        root, load_config(root), hits, budget=budget, session=sent,
        tokens=fts_index.query_tokens(f"{query} {goal}" if goal and goal != query else query),
        idents=rank.goal_identifiers(goal or query),
    )
    return {"engine": name, "hits": hits, "text": text, "returned": included, "warnings": warnings}


def outline(root: Path, file: str) -> str:
    return pack.outline(root, load_config(root), file)


def _flag_stale(root: Path, cfg: dict[str, Any], hits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mark hits whose file mtime/size differs from the indexed state (refresh skipped, busy or raced)."""
    sigs = load_state(root).get("sigs") or {}
    for h in hits:
        rel = h["path"]
        try:
            st = hit_path(root, cfg, rel).stat()
            h["stale"] = [st.st_mtime_ns, st.st_size] != sigs.get(rel)
        except OSError:
            h["stale"] = True
    return hits


def locate(root: Path, cfg: dict[str, Any], rel: str) -> tuple[Path, str, str | None]:
    """(resolved file, canonical index path, path below its external source or None for a repo file).

    Every index path becomes a filesystem path here. Raises OSError when it would leave the repo or the source,
    through an absolute or drive part, `..`, or a link.
    """
    parts = rel.split("/", 2)
    base, below, name = root, rel, None
    if len(parts) == 3 and parts[0] == sources.EXTERNAL_PREFIX:
        for src in cfg.get("external_sources") or []:
            if isinstance(src, dict) and src.get("path"):
                folder = Path(str(src["path"])).expanduser()
                if str(src.get("name") or folder.name) == parts[1]:
                    base, below, name = folder, parts[2], parts[1]
                    break
    if PureWindowsPath(below).anchor or PurePosixPath(below).is_absolute() or ".." in PureWindowsPath(below).parts:
        raise PermissionError(f"path leaves its source: {rel}")
    try:
        base = base.resolve()
    except RuntimeError:
        raise PermissionError(f"path leaves its source: {rel}") from None
    path, inside = sources.resolve_inside(base, base / below)
    if name is None:
        return path, inside, None
    return path, f"{sources.EXTERNAL_PREFIX}/{name}/{inside}", inside


def hit_path(root: Path, cfg: dict[str, Any], rel: str) -> Path:
    """File behind a hit path (repo-relative, or inside a named external source). See `locate`."""
    return locate(root, cfg, rel)[0]


def status(root: Path) -> dict[str, Any]:
    cfg = load_config(root)
    state = load_state(root)
    entries, warnings = sources.scan(root, cfg)
    stale: str | bool = False
    if not state or not is_built(root):
        stale = "not built"
    elif state.get("config") != config_hash(cfg):
        stale = "config changed"
    else:
        changed, removed = _diff(state, entries)
        if changed or removed:
            stale = f"{len(changed) + len(removed)} file(s) changed"
    category = {e.rel: e.category for e in entries}
    counts: dict[str, int] = {}
    for rel in state.get("sigs") or {}:
        cat = category.get(rel, "removed")
        counts[cat] = counts.get(cat, 0) + 1
    size = sum(
        (root / rel).stat().st_size
        for rel in (json_index.INDEX_FILE_REL, fts_index.DB_REL) if (root / rel).is_file()
    )
    try:
        last_eval = json.loads((root / LAST_EVAL_REL).read_text(encoding="utf-8"))
        last_eval.pop("cases", None)
    except (OSError, ValueError):
        last_eval = None
    return {
        "root": root.as_posix(),
        "engine": "fts5" if fts_index.fts5_available() else "json",
        "built_at": state.get("built_at"),
        "built_head": str(state.get("head") or "")[:8],
        "current_head": git_head(root)[:8],
        "stale": stale,
        "files": len(state.get("sigs") or {}),
        "files_per_category": dict(sorted(counts.items())),
        "size_mb": round(size / 1024 / 1024, 2),
        "warnings": warnings,
        "last_eval": last_eval,
    }


def format_hits(hits: list[dict[str, Any]]) -> str:
    """Human/agent readable `path:line` listing."""
    out: list[str] = []
    for h in hits:
        why = f"  via {', '.join(h['why'])}" if h.get("why") else ""
        out.append(f"{h['path']}  [{h['category']}] {h['lines']}L  score={h['score']}{why}  {h['title']}")
        if h.get("stale"):
            out.append("  STALE: file changed since it was indexed; line numbers may be off, read it directly")
        for s in h.get("snippets") or []:
            out.append(f"  {s['loc']}: {s['text']}")
        if not h.get("snippets"):
            out.extend(f"  {h['path']}:{s['line']}: {s['text']}" for s in h["matched_sections"])
    return "\n".join(out) if out else "no matches"
