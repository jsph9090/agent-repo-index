"""Code-aware rerank and git-history priors applied on top of the RRF file scores. No model, no dependency.

Rerank (per file, from the matched chunks): identifier spellings of the query words, definition over reference,
several matching chunks in one file, down-rank for tests / legacy / vendored code.
Priors (across files): co-change with the top hits, recently and often edited files, source <-> test pairs.
Every weight is set in `.repo-index.yaml` (`rank:`, `priors:`); 0 (or `false`) switches a rule off.
"""
from __future__ import annotations

import math
import re
from typing import Any, Iterable

from repo_index.util import fold

_WORD_RE = re.compile(r"[A-Za-z0-9_]+")
_PART_RE = re.compile(r"[A-Z]+(?=[A-Z][a-z]|\d|\b|_)|[A-Z]?[a-z]+|[A-Z]+|\d+")
_DEF_RE = re.compile(
    r"^[ \t]*(?:(?:export|default|public|private|protected|static|final|abstract|async|pub(?:\([a-z]+\))?)[ \t]+)*"
    r"(?:def|class|function\*?|func|fn|fun|struct|interface|type|enum|trait|const|let|var|module)[ \t]+"
    r"(?:\([^)\n]*\)[ \t]*)?([A-Za-z_]\w*)",  # the optional group is a Go method receiver
    re.MULTILINE,
)
_CODE_EXT = (".py", ".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".go", ".rs", ".java", ".kt", ".swift", ".c",
             ".h", ".cpp", ".hpp", ".cs", ".rb", ".php")
_WANTS_TESTS_RE = re.compile(r"\b(tests?|testing|specs?|unittest|pytest)\b", re.IGNORECASE)
_TEST_DIR_RE = re.compile(r"(^|/)(tests?|__tests__|specs?|testing)/", re.IGNORECASE)
_TEST_NAME_RE = re.compile(r"(^test_|_test\.|\.test\.|\.spec\.|_spec\.)|Tests?\.(java|kt|cs|swift)$")
_LEGACY_RE = re.compile(r"(^|/)(legacy|deprecated|vendor|vendored|third_party|compat|stubs?)(/|_|\.)|\.pyi$|\.d\.ts$",
                        re.IGNORECASE)
_STEM_RE = re.compile(r"^test_|_test$|\.test$|\.spec$|_spec$|(?<=[a-z0-9])Tests?$")
_GENERIC_STEMS = {"__init__", "index", "main", "mod", "conftest", "setup", "utils"}
_EXT_FAMILY = {e: "js" for e in (".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs")}
_SEEDS = 5


_PATHISH_RE = re.compile(r"[A-Za-z0-9_./\\-]*[A-Za-z0-9_]\.[A-Za-z0-9]{1,8}\b")
_TICKED_RE = re.compile(r"`([A-Za-z_]\w{2,})(?:\(\))?`")


def goal_identifiers(goal: str) -> list[str]:
    """Code identifiers a task goal names: snake_case, camelCase, or anything in backticks (lower-cased)."""
    out = [m.lower() for m in _TICKED_RE.findall(goal)]
    for word in _WORD_RE.findall(_PATHISH_RE.sub(" ", goal)):
        if len(word) >= 4 and ("_" in word.strip("_") or re.search(r"[a-z0-9][A-Z]|[A-Z]{2}[a-z]", word)):
            out.append(word.lower())
    return list(dict.fromkeys(out))[:12]


def mentioned_files(goal: str, paths: Iterable[str]) -> dict[str, float]:
    """path -> boost: 3 when the goal names the file (path or name with extension), 1.5 when it names its stem
    (also written as two words: `mcp server` ~ mcp_server)."""
    text = goal.replace("\\", "/").lower()
    named = {m.strip("./") for m in _PATHISH_RE.findall(text)}
    words = [w.lower() for w in _WORD_RE.findall(_PATHISH_RE.sub(" ", goal))]
    stems = set(words) | {f"{a}_{b}" for a, b in zip(words, words[1:])}
    out: dict[str, float] = {}
    for path in paths:
        low = path.lower()
        name = low.rsplit("/", 1)[-1]
        stem = name.rsplit(".", 1)[0]
        if any(low.strip("./") == n or ("/" in n and low.endswith("/" + n)) or name == n for n in named):
            out[path] = 3.0
        elif len(stem) >= 4 and stem not in _GENERIC_STEMS and stem in stems:
            out[path] = 1.5
    return out


def personalize(scores: dict[str, float], files: dict[str, float], idents: dict[str, tuple[set[str], set[str]]],
                ) -> tuple[dict[str, float], dict[str, list[str]]]:
    """Aider-style goal boost. `files` from `mentioned_files`; `idents` = name -> (defining, referencing) paths."""
    out = dict(scores)
    why: dict[str, list[str]] = {}
    top = max(scores.values(), default=1.0)
    for defining, referencing in idents.values():
        boost = 2.0 if len(defining) <= 5 else 1.2  # a widely defined name says little
        for path in defining | referencing:
            if path in out:
                out[path] *= boost if path in defining else 1.3
                why.setdefault(path, []).append("goal")
    for path, boost in files.items():
        floor = top * (0.9 if boost >= 3 else 0.3)
        out[path] = max(out.get(path, 0.0) * boost, floor)
        why.setdefault(path, []).append("goal")
    return out, {p: ["goal"] for p in why}


def split_identifier(name: str) -> list[str]:
    """parseConfig / parse_config / HTTPServer -> lower-case words."""
    return [p.lower() for p in _PART_RE.findall(name)]


def query_variants(query: str, tokens: list[str]) -> list[str]:
    """Other spellings of the query: the words of a compound identifier, and adjacent words joined."""
    words = _WORD_RE.findall(query)
    out: list[str] = []
    plain: list[str] = []
    for word in words:
        parts = split_identifier(word)
        if len(parts) > 1:
            out.extend(p for p in parts if len(p) >= 3)
            out.extend(("".join(parts), "_".join(parts)))
            plain.append("")  # never join across a compound word
        else:
            low = word.lower()
            plain.append(low if low in tokens and len(low) >= 3 and low.isalpha() else "")
    for a, b in zip(plain, plain[1:]):
        if a and b:
            out.extend((a + b, f"{a}_{b}"))
    return [t for t in dict.fromkeys(out) if t not in tokens]


def _norm(word: str) -> str:
    """Light stem: configs ~ config, parsing ~ parse ~ parsed."""
    for suffix in ("ing", "ed", "es", "s", "e"):
        if len(word) - len(suffix) >= 3 and word.endswith(suffix):
            return word[: -len(suffix)]
    return word


class Reranker:
    def __init__(self, query: str, tokens: list[str], cfg: dict[str, Any]):
        words: list[str] = []
        for word in _WORD_RE.findall(query):
            words.extend(split_identifier(word))
        self.words = {_norm(fold(w)) for w in words if fold(w) in tokens or len(w) >= 3}
        self.wants_tests = bool(_WANTS_TESTS_RE.search(query))
        self.definition = float(cfg.get("definition_boost") or 0)
        self.multi_hit = float(cfg.get("multi_hit") or 0)
        self.test_penalty = float(cfg.get("test_penalty") or 1)
        self.legacy_penalty = float(cfg.get("legacy_penalty") or 1)

    def _definition_match(self, contents: Iterable[str]) -> float:
        """0..1: how much of the best defined name the query spells (2+ words, or one exact long word)."""
        best = 0.0
        for content in contents:
            for name in _DEF_RE.findall(content):
                if name.startswith(("test_", "Test")):
                    continue
                parts = [_norm(p) for p in split_identifier(name)]
                hit = sum(p in self.words for p in parts)
                if hit >= 2:
                    best = max(best, hit / len(parts))
                elif hit == 1 and len(parts) == 1 and len(name) >= 4:
                    best = max(best, 0.5)
        return best

    def factor(self, path: str, contents: list[str]) -> float:
        out = 1.0
        if self.definition and path.lower().endswith(_CODE_EXT):
            out *= 1 + self.definition * self._definition_match(contents)
        if self.multi_hit:
            out *= 1 + self.multi_hit * min(len(contents) - 1, 5)
        if not self.wants_tests and is_test(path):
            out *= self.test_penalty
        if _LEGACY_RE.search(path):
            out *= self.legacy_penalty
        return out


# ---------------------------------------------------------------------------
# Priors
# ---------------------------------------------------------------------------
def is_test(path: str) -> bool:
    return bool(_TEST_DIR_RE.search(path) or _TEST_NAME_RE.search(path.rsplit("/", 1)[-1]))


def _pair_key(path: str) -> tuple[str, str] | None:
    name = path.rsplit("/", 1)[-1]
    stem, dot, ext = name.rpartition(".")
    if not dot or dot + ext.lower() not in _CODE_EXT:
        return None
    stem = _STEM_RE.sub("", stem).lower()
    if len(stem) < 2 or stem in _GENERIC_STEMS:
        return None
    return stem, _EXT_FAMILY.get("." + ext.lower(), ext.lower())


def paired_files(seeds: list[str], paths: Iterable[str]) -> list[tuple[str, str]]:
    """(seed, partner): test_x.py / x_test.go / x.spec.ts / XTest.java <-> x, nearest directory first."""
    by_key: dict[tuple[str, str], list[str]] = {}
    for path in paths:
        key = _pair_key(path)
        if key:
            by_key.setdefault(key, []).append(path)
    out: list[tuple[str, str]] = []
    for seed in seeds:
        key = _pair_key(seed)
        if not key:
            continue
        dirs = set(seed.split("/")[:-1])
        others = [p for p in by_key.get(key, []) if p != seed and is_test(p) != is_test(seed)]
        if key[1] == "go":
            others = [p for p in others if p.rpartition("/")[0] == seed.rpartition("/")[0]]
        others.sort(key=lambda p: (-len(dirs & set(p.split("/")[:-1])), len(p), p))
        out.extend((seed, p) for p in others[:2])
    return out


def apply_priors(
    scores: dict[str, float],
    paths: Iterable[str],
    commits: list[list[Any]],
    cfg: dict[str, Any],
) -> tuple[dict[str, float], dict[str, list[str]]]:
    """(new scores, reasons per boosted path). `paths` = every indexed file that may be surfaced;
    `commits` = [[unix time, [paths]], ...] newest first."""
    out = dict(scores)
    why: dict[str, list[str]] = {}
    if not scores:
        return out, why
    allowed = set(paths)
    seeds = sorted(scores, key=lambda p: (-scores[p], p))[:_SEEDS]
    top = scores[seeds[0]]

    w = float(cfg.get("cochange") or 0)
    if w and commits:
        total: dict[str, int] = {}
        together: dict[str, dict[str, int]] = {s: {} for s in seeds}
        for _, files in commits:
            for f in files:
                total[f] = total.get(f, 0) + 1
            for s in seeds:
                if s in files:
                    for f in files:
                        together[s][f] = together[s].get(f, 0) + 1
        minimum = int(cfg.get("cochange_min") or 2)
        strength: dict[str, float] = {}
        for s in seeds:
            for f, n in together[s].items():
                if f != s and f in allowed and n >= minimum:
                    # cosine of the two commit sets: files that change with everything gain little
                    value = n / math.sqrt(total[s] * total[f]) * scores[s] / top
                    strength[f] = max(strength.get(f, 0.0), value)
        for f, value in strength.items():
            out[f] = out.get(f, 0.0) + w * value * top
            why.setdefault(f, []).append("co-change")

    w = float(cfg.get("paired_test") or 0)
    if w:
        for seed, partner in paired_files(seeds, allowed):
            boosted = w * scores[seed]
            if boosted > out.get(partner, 0.0):
                out[partner] = boosted
                why.setdefault(partner, []).append("paired-test")

    w = float(cfg.get("hot") or 0)
    if w and commits:
        half = max(1.0, float(cfg.get("hot_half_life_days") or 30)) * 86400
        newest = max(ts for ts, _ in commits)
        heat: dict[str, float] = {}
        for ts, files in commits:
            for f in files:
                heat[f] = heat.get(f, 0.0) + 0.5 ** ((newest - ts) / half)
        hottest = max((heat.get(p, 0.0) for p in allowed), default=0.0)
        if hottest:
            for f in out:
                out[f] *= 1 + w * heat.get(f, 0.0) / hottest
    return out, why
