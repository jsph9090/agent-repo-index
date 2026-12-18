"""Credential filter: secret-named paths are never read; files holding a live token are never indexed, and values
assigned to password/secret/key names are redacted. Best-effort pattern matching, not a secret scanner."""
from __future__ import annotations

import fnmatch
import re
from pathlib import Path
from typing import Iterable

# Bump when a rule changes, so that existing indexes are rebuilt.
RULES_VERSION = 3

# Never read: key/env files always; secret-ish names only for text files (code such as credentials.py stays).
SECRET_NAME_GLOBS: tuple[str, ...] = (
    ".env", ".env.*", "*.env", "*.pem", "*.key", "*.p12", "*.pfx", "id_rsa*", "id_ed25519*", "*.kdbx",
    ".netrc", ".npmrc", ".pypirc",
    "id_ecdsa*", "id_dsa*", ".htpasswd", ".pgpass", "*.tfvars", "*.tfstate", "*.tfstate.*", ".git-credentials",
)
SECRET_PATH_SUFFIXES: tuple[str, ...] = (".docker/config.json",)
SECRET_DATA_GLOBS: tuple[str, ...] = (
    "*credential*", "*token*", "*service_account*", "*service-account*", "*oauth*",
)
# Stronger names: also skipped as scripts, docs and config, not only as data.
SECRET_TEXT_GLOBS: tuple[str, ...] = ("*secret*", "*password*")
SECRET_DATA_EXTS = {".json", ".yaml", ".yml", ".txt", ".ini", ".cfg", ".toml", ""}
SECRET_TEXT_EXTS = SECRET_DATA_EXTS | {
    ".sh", ".bash", ".zsh", ".ps1", ".psm1", ".bat", ".cmd", ".conf", ".properties", ".xml", ".csv", ".tsv",
    ".md", ".rst", ".html", ".log", ".tf", ".hcl",
}
SECRET_PATH_PARTS: tuple[str, ...] = ("credentials", "secrets", ".ssh")
# Folders outside the repo: any path component that looks secret is out, code included.
EXTERNAL_SECRET_RE = re.compile(r"credential|token|secret|passw|oauth|service[_-]account|(^|/)\.env|\.env($|/)", re.I)

# A match means "this file holds a live secret": the whole file is skipped.
SKIP_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("meta_token", re.compile(r"\bEAA[A-Za-z0-9]{20,}\b")),
    ("google_refresh", re.compile(r"\b1//[A-Za-z0-9_-]{20,}\b")),
    ("google_access", re.compile(r"\bya29\.[A-Za-z0-9_-]{20,}\b")),
    ("google_api_key", re.compile(r"\bAIza[A-Za-z0-9_-]{35}")),
    ("openai_key", re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{30,}|github_pat_[A-Za-z0-9_]{30,})\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("stripe_key", re.compile(r"(?<![A-Za-z0-9])(?:sk_live|rk_live|sk_test)_[A-Za-z0-9]{10,}")),
    ("aws_temp_key", re.compile(r"\bASIA[0-9A-Z]{16}\b")),
    ("huggingface_token", re.compile(r"(?<![A-Za-z0-9])hf_[A-Za-z0-9]{30,}")),
    ("gitlab_token", re.compile(r"(?<![A-Za-z0-9])glpat-[A-Za-z0-9_-]{20,}")),
    ("npm_token", re.compile(r"(?<![A-Za-z0-9])npm_[A-Za-z0-9]{36}")),
    ("sendgrid_key", re.compile(r"(?<![A-Za-z0-9])SG\.[\w-]{16,}\.[\w-]{16,}")),
    ("jwt", re.compile(r"eyJ[\w-]{10,}\.eyJ[\w-]{4,}\.[\w-]{10,}")),
]
# `name = value`: group 1 (kept) is the name and separator, the rest (redacted) is the value.
_ASSIGNMENT_RE = re.compile(
    r"""((?:password|passwd|pwd|secret|api[_-]?key|access[_-]?key|secret[_-]?key|token|private[_-]?key|client[_-]?secret)"""
    r"""(?:[_-][A-Za-z0-9]+)*["'\]]{0,2}"""
    r"""(?:[ \t]*:[ \t]*(?:Optional\[str\]|str|bytes|string)[ \t]*=|[ \t]*(?::=|=>|[:=]))[ \t]*)"""
    r"""(?:[rbfu]{0,2}"(?:\\.|[^"\\\n]){3,}"|[rbfu]{0,2}'(?:\\.|[^'\\\n]){3,}'|["']?[^\s"']{3,})""",
    re.IGNORECASE,
)
# Opaque token in an `Authorization: Bearer <token>` header (JWTs and prefixed tokens are skip rules above).
_BEARER_RE = re.compile(r"(\bBearer[ \t]+)[A-Za-z0-9._~+/-]{16,}=*", re.IGNORECASE)
# Personal data and account identifiers: replaced by [REDACTED:<label>].
REDACT_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    ("email", re.compile(r"[A-Za-z0-9._%+-]+@(?!example\.com\b)[A-Za-z0-9.-]+\.[A-Za-z]{2,}")),
    ("long_id", re.compile(r"(?<!\d)\d{10,18}(?!\d)")),
    ("account_id", re.compile(r"\bact_\d{6,}\b")),
    ("user_path", re.compile(r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)[^\\/\s'\"]+")),
]


def is_secret_path(rel: str, *, external: bool = False) -> bool:
    low = rel.lower().replace("\\", "/")
    name = low.rsplit("/", 1)[-1]
    if any(fnmatch.fnmatch(name, g) for g in SECRET_NAME_GLOBS):
        return True
    if external and EXTERNAL_SECRET_RE.search(low):
        return True
    if any(low == s or low.endswith("/" + s) for s in SECRET_PATH_SUFFIXES):
        return True
    suffix = Path(name).suffix
    if suffix in SECRET_DATA_EXTS and any(fnmatch.fnmatch(name, g) for g in SECRET_DATA_GLOBS):
        return True
    if suffix in SECRET_TEXT_EXTS and any(fnmatch.fnmatch(name, g) for g in SECRET_TEXT_GLOBS):
        return True
    return any(p in SECRET_PATH_PARTS for p in low.split("/")[:-1])


def sanitize_text(text: str, extra: Iterable[re.Pattern[str]] = ()) -> tuple[str | None, int]:
    """(redacted_text, n_redactions); (None, 0) when a live-secret rule matches (skip the file)."""
    if any(rx.search(text) for _, rx in SKIP_PATTERNS):
        return None, 0
    text, count = _ASSIGNMENT_RE.subn(r"\g<1>[REDACTED:secret]", text)
    text, n = _BEARER_RE.subn(r"\g<1>[REDACTED:secret]", text)
    count += n
    for label, rx in [*REDACT_PATTERNS, *(("custom", r) for r in extra)]:
        text, n = rx.subn(f"[REDACTED:{label}]", text)
        count += n
    return text, count
