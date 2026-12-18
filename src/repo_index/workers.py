"""Worker outcome history (`.repo-index/outcomes.jsonl`) and worker selection.

Privacy: an outcome holds a hashed task id, agent, model, kind, verdict and counts. No task text; goal keywords are
kept only with `decision.store_goal_keywords: true`.

Quality of a candidate is the mean of a Beta posterior per (model, kind): `prior_strength` pseudo-observations at
`prior_mean`, plus reviewer verdicts weighted 0.5 ^ (age / half-life). Only `approve` counts as a success.
score = quality - cost_weight * cost (0 cheapest .. 1 dearest candidate) + jev bonus.
"""
from __future__ import annotations

import fnmatch
import hashlib
import json
import math
import os
import re
import sqlite3
import time
from pathlib import Path
from typing import Any

from repo_index import decide, jev
from repo_index.config import load_config
from repo_index.fts_index import query_tokens
from repo_index.secrets import is_secret_path, sanitize_text
from repo_index.util import DATA_DIR, data_dir

OUTCOMES_REL = Path(DATA_DIR) / "outcomes.jsonl"
VERDICTS = ("approve", "request_changes", "fail", "timeout")
MAX_KEYWORDS = 12
_NAME_RE = re.compile(r"[A-Za-z0-9._:/-]{1,64}")
_KIND_RE = re.compile(r"[a-z0-9_.-]+(?:/[a-z0-9_.-]+)*")
_COSTS = {"low": 1.0, "medium": 2.0, "high": 3.0}
_STOP = frozenset("the and for with from that this into add fix make use when not are was has have should".split())


def _name(value: Any, what: str) -> str:
    text = str(value or "").strip()
    if not _NAME_RE.fullmatch(text):
        raise ValueError(f"{what} must be 1-64 characters of letters, digits and . _ : / - (no spaces)")
    return text


def _kind(value: Any) -> str:
    text = str(value or "").strip().lower()
    if len(text) > 64 or not _KIND_RE.fullmatch(text):
        raise ValueError("kind must look like domain/kind: letters, digits, . _ - and /, at most 64 characters")
    return text


def keywords(goal: str) -> list[str]:
    """Up to 12 words of a goal, after the credential / personal-data filter. No numbers, no sentences."""
    text, _ = sanitize_text(goal or "")
    if text is None:
        return []
    text = re.sub(r"\[REDACTED:\w+\]", " ", text)
    words = (w for w in query_tokens(text) if 3 <= len(w) <= 32 and w not in _STOP and not any(c.isdigit() for c in w))
    return list(dict.fromkeys(words))[:MAX_KEYWORDS]


def record(root: Path, *, task: str, agent: str, model: str, kind: str, verdict: str,
           files_opened: int | None = None, tokens: int | None = None, goal: str | None = None,
           now: float | None = None) -> dict[str, Any]:
    """Append one verdict by a reviewer or coordinator. A worker's own "done" is not a verdict."""
    if verdict not in VERDICTS:
        raise ValueError(f"verdict must be one of {', '.join(VERDICTS)}")
    if not str(task or "").strip():
        raise ValueError("a task id is required")
    row: dict[str, Any] = {
        "t": round(time.time() if now is None else now, 3),
        "task": hashlib.sha256(str(task).strip().encode("utf-8", "replace")).hexdigest()[:12],
        "agent": _name(agent, "agent"), "model": _name(model, "model"), "kind": _kind(kind), "verdict": verdict,
    }
    for key, value in (("files_opened", files_opened), ("tokens", tokens)):
        if value is not None:
            if isinstance(value, bool) or not isinstance(value, int) or value < 0:
                raise ValueError(f"{key} must be a whole number, 0 or more")
            row[key] = value
    if goal and decide.settings(load_config(root))["store_goal_keywords"] is True:
        words = keywords(goal)
        if words:
            row["keywords"] = words
    data_dir(root)
    line = (json.dumps(row, separators=(",", ":")) + "\n").encode("utf-8")
    fd = os.open(str(root / OUTCOMES_REL), os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
    try:
        os.write(fd, line)  # one short append: concurrent writers do not interleave
    finally:
        os.close(fd)
    return row


def load(root: Path) -> list[dict[str, Any]]:
    """Valid verdict rows; anything else in the file is ignored."""
    try:
        lines = (root / OUTCOMES_REL).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    rows = []
    for line in lines:
        try:
            row = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if (isinstance(row, dict) and row.get("verdict") in VERDICTS and isinstance(row.get("t"), (int, float))
                and isinstance(row.get("model"), str) and isinstance(row.get("kind"), str)):
            rows.append(row)
    return rows


def decay(age_sec: float, half_life_days: float) -> float:
    return 0.5 ** (max(0.0, age_sec) / 86400 / half_life_days) if half_life_days > 0 else 1.0


def posterior(rows: list[dict[str, Any]], *, now: float, half_life_days: float, strength: float,
              mean: float) -> dict[str, float]:
    """Beta(strength * mean + decayed approvals, strength * (1 - mean) + decayed other verdicts)."""
    alpha, beta = strength * mean, strength * (1 - mean)
    weight = 0.0
    for row in rows:
        w = decay(now - row["t"], half_life_days)
        weight += w
        if row["verdict"] == "approve":
            alpha += w
        else:
            beta += w
    total = alpha + beta
    return {"mean": alpha / total if total else mean, "n": len(rows), "weight": weight}


def neighbours(rows: list[dict[str, Any]], kind: str, words: list[str], k: int) -> list[dict[str, Any]]:
    """The k past tasks closest to `kind + goal keywords`, among those stored with keywords (FTS5, in memory)."""
    docs = [r for r in rows if isinstance(r.get("keywords"), list)]
    terms = list(dict.fromkeys(query_tokens(f"{kind} {' '.join(words)}")))
    if not docs or not terms or k <= 0:
        return []
    con = sqlite3.connect(":memory:")
    try:
        con.execute("CREATE VIRTUAL TABLE past USING fts5(text, tokenize='porter unicode61')")
        con.executemany("INSERT INTO past(rowid, text) VALUES (?, ?)",
                        [(n, f"{r['kind']} {' '.join(map(str, r['keywords']))}") for n, r in enumerate(docs)])
        match = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
        found = con.execute("SELECT rowid FROM past WHERE past MATCH ? ORDER BY bm25(past), rowid DESC LIMIT ?",
                            (match, k)).fetchall()
    except sqlite3.Error:  # no FTS5
        return []
    finally:
        con.close()
    return [docs[row[0]] for row in found]


def _cost(value: Any) -> float:
    if value is None:
        return _COSTS["medium"]
    if isinstance(value, str) and value.strip().lower() in _COSTS:
        return _COSTS[value.strip().lower()]
    try:
        number = float(value)
    except (TypeError, ValueError):
        number = math.nan
    if not math.isfinite(number):
        raise ValueError(f"cost must be low, medium, high or a number, not {value!r}")
    return number


def _strings(value: Any, what: str) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, list):
        return [str(v) for v in value]
    raise ValueError(f"{what} must be a list")


def load_candidates(path: Path) -> list[dict[str, Any]]:
    """`candidates:` list (or a top-level list) of {agent, model, cost, use, avoid, kinds, prior}."""
    import yaml

    if is_secret_path(path.name):
        raise ValueError("refusing to read a secret-named file as candidates")
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("candidates")
    if not isinstance(data, list) or not data:
        raise ValueError("the candidates file must hold a non-empty `candidates:` list")
    out = []
    for n, item in enumerate(data):
        if not isinstance(item, dict):
            raise ValueError(f"candidate #{n + 1} must be a mapping")
        agent = _name(item.get("agent"), f"candidate #{n + 1} agent")
        model = _name(item.get("model"), f"candidate #{n + 1} model")
        prior = item.get("prior")
        if prior is not None and jev.probability(prior) is None:
            raise ValueError(f"candidate #{n + 1} prior must be a number between 0 and 1")
        out.append({
            "id": f"{agent}/{model}", "agent": agent, "model": model, "cost": _cost(item.get("cost")),
            "use": str(item.get("use") or ""), "avoid": str(item.get("avoid") or ""), "prior": prior,
            "kinds": _strings(item.get("kinds"), f"candidate #{n + 1} kinds"),
        })
    return out


def denied(row: dict[str, Any], denylist: list[str]) -> str:
    """The denylist pattern that matches the model, agent/model or agent ('' if none). Case-insensitive globs."""
    for pattern in denylist:
        low = pattern.strip().lower()
        if any(fnmatch.fnmatchcase(row[key].lower(), low) for key in ("model", "id", "agent")):
            return pattern
    return ""


def choose(root: Path, *, kind: str, candidates: Path, goal: str | None = None, backend: str = "local",
           now: float | None = None) -> dict[str, Any]:
    """{chosen, confidence, backend, warning, candidates: [{id, eligible, reason, score parts}]}."""
    if backend not in decide.BACKENDS:
        raise ValueError(f"backend takes local or jev, not {backend!r}")
    started = time.perf_counter()
    kind = _kind(kind)
    now = time.time() if now is None else now
    opts = decide.settings(load_config(root))
    denylist = _strings(opts["denylist"], "decision.denylist")
    rows = load_candidates(candidates)
    history = load(root)
    half_life, strength = float(opts["half_life_days"]), max(0.0, float(opts["prior_strength"]))
    near: list[dict[str, Any]] = []
    if goal and opts["store_goal_keywords"] is True:
        near = neighbours(history, kind, keywords(goal), int(opts["knn_neighbors"]))
    low, high = min(r["cost"] for r in rows), max(r["cost"] for r in rows)

    for row in rows:
        pattern = denied(row, denylist)
        if pattern:
            row.update(eligible=False, reason=f"denylisted by {pattern!r}")
        elif row["kinds"] and not any(fnmatch.fnmatchcase(kind, k.lower()) for k in row["kinds"]):
            row.update(eligible=False, reason=f"kinds {row['kinds']} do not include {kind}")
        else:
            row.update(eligible=True, reason="not denylisted, kind allowed")
        mean = jev.probability(float(opts["prior_mean"]) if row["prior"] is None else row["prior"])
        fit = {"now": now, "half_life_days": half_life, "strength": strength, "mean": 0.5 if mean is None else mean}
        own = posterior([h for h in history if h["model"] == row["model"] and h["kind"] == kind], **fit)
        similar = [h for h in near if h["model"] == row["model"]]
        knn = posterior(similar, **fit)["mean"] if similar else None
        quality = own["mean"] if knn is None else (own["mean"] + knn) / 2
        penalty = float(opts["cost_weight"]) * ((row["cost"] - low) / (high - low) if high > low else 0.0)
        row["parts"] = {
            "posterior": round(own["mean"], 4), "verdicts": own["n"], "decayed_weight": round(own["weight"], 3),
            "knn": None if knn is None else round(knn, 4), "neighbours": len(similar),
            "quality": round(quality, 4), "cost_penalty": round(penalty, 4), "jev": 0.0,
        }
        row["score"] = quality - penalty

    eligible = [r for r in rows if r["eligible"]]
    used, reason, error = "local", "", ""
    if backend == "jev" and eligible:
        reason = decide.unavailable(opts)
        if not reason:
            try:
                picked, confidence = decide.jev_choice(opts, goal or "", kind, eligible)
                used = "jev"
                for row in eligible:
                    if row["id"] == picked:
                        bonus = float(opts["jev_weight"]) * confidence
                        row["parts"]["jev"] = round(bonus, 4)
                        row["score"] += bonus
                        break
            except jev.JevError as exc:
                reason = error = exc.reason

    ranked = sorted(eligible, key=lambda r: (-r["score"], r["cost"]))  # stable: file order breaks ties
    # the denylist holds whatever any backend or score says
    best = next((r for r in ranked if not denied(r, denylist)), None)
    chosen = best["id"] if best else None
    confidence = best["parts"]["quality"] if best else None
    for row in rows:
        row["score"] = round(row["score"], 4)
    decide.log(root, {"kind": "choose_worker", "requested": backend, "backend": used,
                      "latency_ms": round((time.perf_counter() - started) * 1000, 1), "error": error,
                      "fallback_reason": reason, "chosen": chosen, "confidence": confidence, "task_kind": kind})
    keys = ("id", "agent", "model", "cost", "use", "avoid", "eligible", "reason", "score", "parts")
    return {"kind": kind, "chosen": chosen, "confidence": confidence, "backend": used,
            "warning": decide.warning(reason) if reason else "", "candidates": [{k: r[k] for k in keys} for r in rows]}


def format_choice(res: dict[str, Any], *, explain: bool = False) -> str:
    out = [res["chosen"] or "no eligible candidate"]
    if not explain:
        return out[0]
    out = [f"chosen: {out[0]}  (kind {res['kind']}, backend {res['backend']})"]
    for row in res["candidates"]:
        state = f"eligible, score {row['score']:g}" if row["eligible"] else "INELIGIBLE"
        p = row["parts"]
        knn = "n/a" if p["knn"] is None else f"{p['knn']:g} over {p['neighbours']}"
        out.append(f"{row['id']}  [{state}] {row['reason']}")
        out.append(f"  posterior {p['posterior']:g} ({p['verdicts']} verdicts, decayed weight {p['decayed_weight']:g}); "
                   f"knn {knn}; quality {p['quality']:g}; cost tier {row['cost']:g} -> -{p['cost_penalty']:g}; "
                   f"jev +{p['jev']:g}")
        if row["use"] or row["avoid"]:
            out.append(f"  use: {row['use'] or '-'} | avoid: {row['avoid'] or '-'}")
    return "\n".join(out)
