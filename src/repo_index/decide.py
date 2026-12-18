"""Decision backends: `local` (default, offline, deterministic) and `jev` (opt-in), with the decision log.

`jev` is used only when the call asks for it, the config says `decision.jev_enabled: true` and the key is in the
environment. Anything else, and any failure, falls back to `local` with a warning and a logged reason.

`.repo-index/decisions.jsonl` holds backend, latency, error, fallback reason, chosen item and confidence; never the
goal, a snippet or the key.
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Any

from repo_index import jev, stats
from repo_index.secrets import sanitize_text
from repo_index.util import DATA_DIR, data_dir

BACKENDS = ("local", "jev")
DECISIONS_REL = Path(DATA_DIR) / "decisions.jsonl"
DEFAULTS: dict[str, Any] = {
    "jev_enabled": False, "jev_timeout_s": 5, "jev_threshold": 0.5, "jev_weight": 0.3,
    "denylist": [], "half_life_days": 30, "prior_strength": 6, "prior_mean": 0.5, "cost_weight": 0.1,
    "store_goal_keywords": False, "knn_neighbors": 15,
}
SNIPPET_CHARS = 300
MAX_CANDIDATES = 50
_LOG_KB = 1024


def settings(cfg: dict[str, Any]) -> dict[str, Any]:
    own = cfg.get("decision")
    return {**DEFAULTS, **{k: v for k, v in (own if isinstance(own, dict) else {}).items() if v is not None}}


def unavailable(opts: dict[str, Any]) -> str:
    """Why `jev` cannot be used ('' when it can)."""
    if opts.get("jev_enabled") is not True:
        return "not_enabled"
    return "" if jev.api_key() else "no_key"


def clean(text: str) -> str:
    """Text as it may leave the machine; raises when it holds a live secret."""
    out, _ = sanitize_text(text)
    if out is None:
        raise jev.JevError("secret_in_text")
    return out


def log(root: Path, event: dict[str, Any]) -> None:
    """Best effort, rotated like the statistics log; `REPO_INDEX_STATS=0` turns it off too."""
    try:
        data_dir(root)
        stats.record(root, event, {"enabled": True, "max_kb": _LOG_KB}, log_path=root / DECISIONS_REL)
    except OSError:
        pass


def warning(reason: str) -> str:
    return f"jev backend not used ({reason}); local result shown"


def _local_rerank(goal: str, hits: list[dict[str, Any]], limit: int) -> tuple[list[dict[str, Any]], float | None]:
    return hits[:limit], None


def _jev_rerank(goal: str, hits: list[dict[str, Any]], limit: int, opts: dict[str, Any],
                ) -> tuple[list[dict[str, Any]], float | None]:
    """One `noul` question per candidate, all in one request; drop those below the threshold, best first."""
    pool = hits[:MAX_CANDIDATES]
    lines = [f"Goal: {clean(goal)}", "Candidate files:"]
    questions: dict[str, Any] = {}
    for n, hit in enumerate(pool):
        parts = hit.get("snippets") or hit.get("matched_sections") or []
        snippet = " ".join(str(p.get("text", "")) for p in parts[:2])
        path = clean(hit["path"])
        lines.append(f"[{n}] {path}: {' '.join(clean(snippet).split())[:SNIPPET_CHARS]}")
        questions[f"file_{n}"] = {"type": "noul", "instructions": f"Is [{n}] '{path}' needed to accomplish the goal?"}
    answers = jev.ask("\n".join(lines), questions, key=jev.api_key(), timeout=float(opts["jev_timeout_s"]))
    scored: list[tuple[float, int]] = []
    for n in range(len(pool)):
        answer = answers.get(f"file_{n}")
        prob = jev.probability(answer.get("noul")) if isinstance(answer, dict) else None
        if prob is None:
            raise jev.JevError("bad_response")
        scored.append((prob, n))
    threshold = float(opts["jev_threshold"])
    kept = sorted((x for x in scored if x[0] >= threshold), key=lambda x: (-x[0], x[1]))[:limit]
    if not kept:
        raise jev.JevError("all_filtered")
    return [{**pool[n], "jev_prob": round(p, 3)} for p, n in kept], round(kept[0][0], 3)


def rerank(root: Path, cfg: dict[str, Any], backend: str, goal: str, hits: list[dict[str, Any]], limit: int,
           ) -> tuple[list[dict[str, Any]], str]:
    """(hits to show, warning or '')."""
    if backend not in BACKENDS:
        raise ValueError(f"rerank takes local or jev, not {backend!r}")
    opts = settings(cfg)
    started = time.perf_counter()
    used, reason, error, confidence = "local", "", "", None
    result = None
    if backend == "jev" and hits:
        reason = unavailable(opts)
        if not reason:
            try:
                result, confidence = _jev_rerank(goal, hits, limit, opts)
                used = "jev"
            except jev.JevError as exc:
                reason = exc.reason
                error = "" if reason == "all_filtered" else reason
    if result is None:
        result, confidence = _local_rerank(goal, hits, limit)
    log(root, {"kind": "rerank", "requested": backend, "backend": used,
               "latency_ms": round((time.perf_counter() - started) * 1000, 1), "error": error,
               "fallback_reason": reason, "chosen": [h["path"] for h in result][:10], "confidence": confidence})
    return result, warning(reason) if reason else ""


def jev_choice(opts: dict[str, Any], goal: str, kind: str, rows: list[dict[str, Any]]) -> tuple[str, float]:
    """(candidate id, confidence) of one `choice` question over the eligible candidates."""
    criteria = {
        f"c{n}": clean(f"{r['agent']}/{r['model']}, cost tier {r['cost']}. Use: {r['use'] or '-'} "
                       f"Avoid: {r['avoid'] or '-'}")[:600]
        for n, r in enumerate(rows[:MAX_CANDIDATES])
    }
    state = f"Task kind: {kind}" + (f"\nGoal: {clean(goal)}" if goal else "")
    question = {"type": "choice", "criteria": criteria,
                "instructions": "Select the cheapest worker that can reliably finish this task."}
    answers = jev.ask(state, {"worker": question}, key=jev.api_key(), timeout=float(opts["jev_timeout_s"]))
    answer = answers.get("worker")
    choice = answer.get("choice") if isinstance(answer, dict) else None
    if not isinstance(choice, str) or choice not in criteria:
        raise jev.JevError("bad_response")
    confidence = jev.probability(answer.get("confidence"))
    return rows[int(choice[1:])]["id"], 0.5 if confidence is None else confidence
