"""Local usage statistics: `.repo-index/stats.jsonl`, and the report built from it.

Privacy: an event holds repo-relative paths, byte sizes, counts, timestamps, tool / agent names and a hashed
session id. It never holds file content or query text (only the query's length and token count). Nothing leaves
the machine. Recording never raises.

Events: `find` (a search), `block` (the read guard denied a read), `use` (a file read, edit, search or shell call
seen by `repo-index observe`), `claim` (the observer saw a session make a search, which ties that `find` to it).
"""
from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import threading
import time
import zlib
from pathlib import Path
from typing import Any, Iterator

from repo_index.util import DATA_DIR

STATS_ENV = "REPO_INDEX_STATS"
STATS_FILE_ENV = "REPO_INDEX_STATS_FILE"
STATS_REL = Path(DATA_DIR) / "stats.jsonl"
DEFAULTS: dict[str, Any] = {"enabled": True, "max_kb": 2048, "window_minutes": 30, "bytes_per_token": 4}
CAVEAT = ("Caveat: estimated savings assume the agent would otherwise have read the whole files, "
          "so they overstate the real savings.")
CLAIM_SEC = 120  # a `find` and the hook that reports it are at most this far apart
MAX_PATHS = 50
_OFF = {"0", "false", "no", "off"}


def settings(root: Path) -> dict[str, Any]:
    """`stats:` section over the defaults. An unreadable config disables recording."""
    out = dict(DEFAULTS)
    try:
        path = root / ".repo-index.yaml"
        text = path.read_text(encoding="utf-8") if path.is_file() else ""
        if "stats" in text:
            own: Any = _plain_section(text)
            if own is None:
                from repo_index.config import load_config

                own = load_config(root).get("stats")
            if isinstance(own, dict):
                out.update({k: v for k, v in own.items() if v is not None})
            elif own is False:
                out["enabled"] = False
    except Exception:  # noqa: BLE001 - a broken config must not record against the user's wishes
        out["enabled"] = False
    return out


def _plain_section(text: str) -> dict[str, str] | None:
    """The `stats:` block when it only holds `key: word` lines (as `init` writes it), without importing YAML;
    None when it takes a real parser."""
    lines = text.splitlines()
    heads = [i for i, line in enumerate(lines) if re.match(r"""["']?stats["']?\s*:""", line)]
    if len(heads) != 1 or not re.fullmatch(r"stats:\s*(#.*)?", lines[heads[0]]):
        return None
    out: dict[str, str] = {}
    for line in lines[heads[0] + 1 :]:
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        if not line[0].isspace():
            break
        m = re.fullmatch(r"\s+(\w+):\s+([\w.]+)\s*(#.*)?", line)
        if not m:
            return None
        out[m.group(1)] = m.group(2)
    return out or None


def enabled(cfg: dict[str, Any]) -> bool:
    if os.environ.get(STATS_ENV, "1").strip().lower() in _OFF:
        return False
    return str(cfg.get("enabled", True)).strip().lower() not in _OFF


def session_key(value: Any) -> str:
    """Short hash of a harness session id ('' when there is none)."""
    return f"{zlib.crc32(str(value).encode('utf-8', 'replace')):08x}" if value else ""


def agent_name(value: Any) -> str:
    return re.sub(r"[^A-Za-z0-9._ -]", "", str(value or ""))[:40]


def env_agent() -> str:
    if os.environ.get("CLAUDECODE"):
        return "claude"
    return "gemini" if os.environ.get("GEMINI_CLI") else "unknown"


_THREAD_LOCKS: dict[Path, threading.Lock] = {}
_THREAD_LOCKS_GUARD = threading.Lock()


def _thread_lock(path: Path) -> threading.Lock:
    with _THREAD_LOCKS_GUARD:
        lock = _THREAD_LOCKS.get(path)
        if lock is None:
            lock = threading.Lock()
            _THREAD_LOCKS[path] = lock
        return lock


@contextlib.contextmanager
def _stats_lock(path: Path, wait: float = 5.0) -> Iterator[bool]:
    """Serialize size check, rotation and append across threads and processes."""
    lock_path = path.with_name(path.name + ".lock")
    tlock = _thread_lock(lock_path)
    deadline = time.monotonic() + wait
    if not tlock.acquire(timeout=wait):
        yield False
        return
    fd: int | None = None
    held = False
    try:
        fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, 0o600)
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
                time.sleep(0.005)
        yield held
    finally:
        if held and fd is not None and os.name == "nt":
            import msvcrt

            with contextlib.suppress(OSError):
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        if fd is not None:
            with contextlib.suppress(OSError):
                os.close(fd)
        tlock.release()


def _rotate_if_needed(path: Path, extra_bytes: int, half: int) -> None:
    try:
        if path.stat().st_size + extra_bytes <= half:
            return
    except OSError:
        return
    backup = path.with_name(path.name + ".1")
    for attempt in range(20):
        try:
            os.replace(path, backup)
            return
        except OSError:
            if attempt == 19:
                return
            time.sleep(0.02)


def record(root: Path, event: dict[str, Any], cfg: dict[str, Any] | None = None,
           *, log_path: Path | None = None) -> None:
    """Append one event; rotates so that the log and its one backup stay within `max_kb`."""
    try:
        cfg = settings(root) if cfg is None else cfg
        if not enabled(cfg):
            return
        if log_path is None:
            env_file = os.environ.get(STATS_FILE_ENV)
            if env_file:
                log_path = Path(env_file)
        if log_path is None:
            from repo_index.util import data_dir

            data_dir(root)
            path = root / STATS_REL
        else:
            log_path.parent.mkdir(parents=True, exist_ok=True)
            path = log_path
        event = {"t": round(time.time(), 3), **event}
        line = (json.dumps(event, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "replace")
        half = max(1, int(float(cfg.get("max_kb", DEFAULTS["max_kb"])) * 512))
        with _stats_lock(path) as held:
            if not held:
                return
            _rotate_if_needed(path, len(line), half)
            fd = os.open(str(path), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
            try:
                os.write(fd, line)
            finally:
                os.close(fd)
    except Exception:  # noqa: BLE001 - statistics never break the tool
        pass


def record_find(root: Path, query: str, hits: list[dict[str, Any]], *, tool: str, agent: str = "") -> None:
    """Level 1: snippet bytes returned against the size of the distinct files that hold the hits."""
    try:
        cfg = settings(root)
        if not enabled(cfg):
            return
        from repo_index import engine
        from repo_index.config import load_config

        repo_cfg = load_config(root)
        returned = full = 0
        sizes: dict[str, int] = {}
        for hit in hits:
            parts = hit.get("snippets") or hit.get("matched_sections") or []
            returned += sum(len(str(p.get("text", "")).encode("utf-8", "replace")) for p in parts)
            rel = hit["path"]
            try:
                sizes[rel] = engine.hit_path(root, repo_cfg, rel).stat().st_size
            except OSError:
                pass
        full = sum(sizes.values())
        record(root, {"ev": "find", "agent": agent_name(agent) or env_agent(), "tool": tool, "sid": "",
                      "qlen": len(query), "qtok": len(query.split()), "hits": [h["path"] for h in hits][:MAX_PATHS],
                      "ret_bytes": returned, "file_bytes": full}, cfg)
    except Exception:  # noqa: BLE001
        pass


def load_events(root: Path, *, log_path: Path | None = None) -> list[dict[str, Any]]:
    events: list[dict[str, Any]] = []
    base = log_path if log_path is not None else (root / STATS_REL)
    paths = (base.with_name(base.name + ".1"), base)
    for path in paths:
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(ev, dict) and isinstance(ev.get("t"), (int, float)) and isinstance(ev.get("ev"), str):
                events.append(ev)
    events.sort(key=lambda e: e["t"])
    return events


def parse_since(value: str, now: float) -> float:
    if value == "all":
        return 0.0
    m = re.fullmatch(r"(\d{1,5})d", value)
    if not m:
        raise ValueError(f"--since takes <days>d or all, not {value!r}")
    return now - int(m.group(1)) * 86400


def _strs(value: Any) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _num(value: Any) -> int:
    return int(value) if isinstance(value, (int, float)) else 0


_COUNTERS = ("finds", "blocks", "returned_bytes", "file_bytes", "blocked_bytes", "hits_observed", "hits_used",
             "opened", "missed", "ranged_after_block", "whole_after_block", "tasks", "followups")


def contributions(events: list[dict[str, Any]], window: float) -> list[tuple[dict[str, Any], dict[str, int]]]:
    """(event, counters it adds) for the time-sorted log.

    A `find` belongs to the session that claimed it; an unclaimed one (no hook saw the call) can match any
    session. Activity counts for a `find` made at most `window` seconds earlier.
    """
    out: list[tuple[dict[str, Any], dict[str, int]]] = []
    finds: list[dict[str, Any]] = []  # {t, owner, hits, used, seen, c, ev}
    blocks: list[dict[str, Any]] = []
    searches: list[tuple[float, str, dict[str, int]]] = []
    opened: set[tuple[float, str, str]] = set()

    def add(ev: dict[str, Any]) -> dict[str, int]:
        counters: dict[str, int] = {}
        out.append((ev, counters))
        return counters

    def recent(items: list[dict[str, Any]], t: float, sid: str) -> list[dict[str, Any]]:
        live = [i for i in items if 0 <= t - i["t"] <= window]
        own = [i for i in live if sid and i["owner"] == sid]
        return own + [i for i in live if not i["owner"] or not sid]

    for ev in events:
        kind, t, sid = ev["ev"], float(ev["t"]), str(ev.get("sid") or "")
        if kind == "find":
            c = add(ev)
            c.update(finds=1, returned_bytes=_num(ev.get("ret_bytes")), file_bytes=_num(ev.get("file_bytes")))
            finds.append({"t": t, "owner": sid, "hits": set(_strs(ev.get("hits"))), "used": set(),
                          "seen": False, "c": c, "ev": ev})
        elif kind == "claim":
            for f in reversed(finds):
                if not f["owner"] and 0 <= t - f["t"] <= CLAIM_SEC:
                    f["owner"], f["seen"] = sid, True
                    if ev.get("agent"):  # the hook knows the agent better than the CLI / MCP call did
                        f["ev"]["agent"] = ev["agent"]
                    break
        elif kind == "block":
            c = add(ev)
            path = str(ev.get("path") or "")
            c.update(blocks=1, blocked_bytes=_num(ev.get("bytes")))
            if any(b["path"] == path for b in recent(blocks, t, sid)):
                c["whole_after_block"] = 1  # it tried the whole file again
            blocks.append({"t": t, "owner": sid, "path": path})
        elif kind == "use":
            c = add(ev)
            tool, paths = ev.get("tool"), _strs(ev.get("paths"))
            near = recent(finds, t, sid)
            for f in near:
                f["seen"] = True
            if tool == "search":
                if near:
                    searches.append((t, sid, c))
                continue
            for path in paths:
                if tool == "read" and any(b["path"] == path for b in recent(blocks, t, sid)):
                    key = "ranged_after_block" if ev.get("ranged") else "whole_after_block"
                    c[key] = c.get(key, 0) + 1
                if not near:
                    continue
                returned = [f for f in near if path in f["hits"]]
                for f in returned:
                    f["used"].add(path)
                mark = (near[0]["t"], sid, path)
                if mark not in opened:
                    opened.add(mark)
                    c["opened"] = c.get("opened", 0) + 1
                    if not returned:
                        c["missed"] = c.get("missed", 0) + 1
                        ev.setdefault("_missed", []).append(path)
    # tasks: searches of one session less than a window apart (`find` owners are known only after all claims)
    last: dict[str, float] = {}
    for t, sid, c in sorted([(f["t"], f["owner"], f["c"]) for f in finds] + searches, key=lambda x: x[0]):
        c["followups" if sid in last and t - last[sid] <= window else "tasks"] = 1
        last[sid] = t
    for f in finds:
        if f["seen"]:  # without any observed activity there is nothing to measure
            f["c"].update(hits_observed=len(f["hits"]), hits_used=len(f["used"]))
    return out


def _summary(rows: list[tuple[dict[str, Any], dict[str, int]]], ratio: float) -> dict[str, Any]:
    total = {k: sum(c.get(k, 0) for _, c in rows) for k in _COUNTERS}

    def pct(part: int, whole: int) -> float | None:
        return round(100 * part / whole, 1) if whole else None

    saved = max(0, total["file_bytes"] - total["returned_bytes"]) + total["blocked_bytes"]
    return {
        **total,
        "est_tokens_avoided": int(saved / ratio),
        "hit_used_pct": pct(total["hits_used"], total["hits_observed"]),
        "miss_pct": pct(total["missed"], total["opened"]),
        "followups_per_task": round(total["followups"] / total["tasks"], 2) if total["tasks"] else None,
    }


def _decisions(root: Path, start: float) -> dict[str, Any] | None:
    """Decision-layer calls from `decisions.jsonl` and approve rate by model from `outcomes.jsonl`."""
    from repo_index import workers
    from repo_index.decide import DECISIONS_REL

    base = root / DECISIONS_REL
    calls: list[dict[str, Any]] = []
    for path in (base.with_name(base.name + ".1"), base):
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        for line in lines:
            try:
                ev = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if isinstance(ev, dict) and isinstance(ev.get("t"), (int, float)) and ev["t"] >= start:
                calls.append(ev)
    models: dict[str, list[int]] = {}
    for row in workers.load(root):
        if row["t"] >= start:
            count = models.setdefault(row["model"], [0, 0])
            count[0] += 1
            count[1] += row["verdict"] == "approve"
    if not calls and not models:
        return None
    # a fallback rate is about calls that asked for an external backend
    asked = [c for c in calls if c.get("requested") == "jev"]
    fallbacks = sum(bool(c.get("fallback_reason")) for c in asked)
    times = [c["latency_ms"] for c in calls if isinstance(c.get("latency_ms"), (int, float))]
    return {
        "calls": len(calls),
        "jev_requested": len(asked),
        "fallbacks": fallbacks,
        "fallback_rate_pct": round(100 * fallbacks / len(asked), 1) if asked else None,
        "avg_latency_ms": round(sum(times) / len(times), 1) if times else None,
        "win_rate_by_model": {m: {"outcomes": n, "approved": a, "win_pct": round(100 * a / n, 1)}
                              for m, (n, a) in sorted(models.items())},
    }


def report(root: Path, *, since: str = "all", by: str | None = None, now: float | None = None) -> dict[str, Any]:
    if by not in (None, "day", "agent", "tool"):
        raise ValueError(f"--by takes day, agent or tool, not {by!r}")
    cfg = settings(root)
    start = parse_since(since, time.time() if now is None else now)
    ratio = float(cfg.get("bytes_per_token") or 4)
    ratio = ratio if ratio > 0 else 4.0
    window = float(cfg.get("window_minutes", 30)) * 60
    rows = [(e, c) for e, c in contributions(load_events(root), window) if e["t"] >= start]
    missed: dict[str, int] = {}
    for ev, _ in rows:
        for path in ev.get("_missed") or []:
            missed[path] = missed.get(path, 0) + 1
    res: dict[str, Any] = {
        "since": since,
        "enabled": enabled(cfg),
        **_summary(rows, ratio),
        "top_missed": [{"path": p, "count": n} for p, n in sorted(missed.items(), key=lambda x: (-x[1], x[0]))[:5]],
        "caveat": CAVEAT,
    }
    decisions = _decisions(root, start)
    if decisions:
        res["decisions"] = decisions
    if by:
        groups: dict[str, list] = {}
        for ev, c in rows:
            key = (dt.datetime.fromtimestamp(ev["t"]).date().isoformat() if by == "day"
                   else str(ev.get(by) or ("read-guard" if ev["ev"] == "block" else "unknown")))
            groups.setdefault(key, []).append((ev, c))
        res["by"] = by
        res["groups"] = {key: _summary(groups[key], ratio) for key in sorted(groups)}
    return res


def _pct(value: float | None) -> str:
    return "n/a" if value is None else f"{value:g}%"


def format_report(res: dict[str, Any]) -> str:
    kb = 1024
    out = [
        f"repo-index stats (since {res['since']}){'' if res['enabled'] else '  [recording is disabled]'}",
        f"find calls:                {res['finds']}",
        f"read-guard blocks:         {res['blocks']} ({res['blocked_bytes'] / kb:.1f} KB not read whole)",
        f"returned vs full files:    {res['returned_bytes'] / kb:.1f} KB vs {res['file_bytes'] / kb:.1f} KB",
        f"est. tokens avoided:       {res['est_tokens_avoided']}",
        f"hit-used rate:             {_pct(res['hit_used_pct'])} ({res['hits_used']}/{res['hits_observed']} returned files)",
        f"miss rate:                 {_pct(res['miss_pct'])} ({res['missed']}/{res['opened']} opened files)",
        f"reads after a block:       {res['ranged_after_block']} ranged, {res['whole_after_block']} whole-file",
        "follow-up searches / task: "
        + ("n/a" if res["followups_per_task"] is None else f"{res['followups_per_task']:g}"),
    ]
    if res["top_missed"]:
        out.append("top missed files:")
        out.extend(f"  {m['count']}x {m['path']}" for m in res["top_missed"])
    if res.get("groups"):
        out.append(f"by {res['by']}:  finds / blocks / est. tokens avoided / hit-used / miss")
        out.extend(
            f"  {key}: {g['finds']} / {g['blocks']} / {g['est_tokens_avoided']} / {_pct(g['hit_used_pct'])} / "
            f"{_pct(g['miss_pct'])}" for key, g in res["groups"].items()
        )
    out.append(res["caveat"])
    if res.get("decisions"):
        d = res["decisions"]
        out.append("Decisions")
        out.append(f"  calls:           {d['calls']} ({d['jev_requested']} asked for jev)")
        out.append(f"  fallback rate:   {_pct(d['fallback_rate_pct'])} ({d['fallbacks']}/{d['jev_requested']})")
        latency = "n/a" if d["avg_latency_ms"] is None else f"{d['avg_latency_ms']:g} ms"
        out.append(f"  avg latency:     {latency}")
        out.extend(f"  win rate {m}: {_pct(v['win_pct'])} ({v['approved']}/{v['outcomes']})"
                   for m, v in d["win_rate_by_model"].items())
    return "\n".join(out)
