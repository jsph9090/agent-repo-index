"""Minimal client for the Jev decision API (TypeSafe System One). stdlib only, one request, no retries.

The key comes from the environment only and never appears in an error, a log or a result. The endpoint cannot be set
from a repository's config (that would let a cloned repository send the key elsewhere), redirects are not followed,
and plain http is accepted for loopback addresses only.
"""
from __future__ import annotations

import json
import math
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any

KEY_ENV = "TYPESAFE_API_KEY"
URL_ENV = "REPO_INDEX_JEV_URL"  # for tests and proxies
DEFAULT_URL = "https://api.typesafe.ai/v1/systemone"
MODEL = "jev-latest"
MAX_REPLY_BYTES = 1 << 20


class JevError(Exception):
    """`reason` is a short code that is safe to log."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None  # the redirect status surfaces as an HTTPError


def api_key() -> str:
    return os.environ.get(KEY_ENV, "").strip()


def url() -> str:
    target = os.environ.get(URL_ENV, "").strip() or DEFAULT_URL
    parts = urllib.parse.urlsplit(target)
    if parts.scheme != "https" and not (parts.scheme == "http" and parts.hostname in ("127.0.0.1", "localhost", "::1")):
        raise JevError("insecure_url")
    return target


def ask(state: str, questions: dict[str, Any], *, key: str, timeout: float) -> dict[str, Any]:
    """The `answers` mapping of one System One call."""
    body = json.dumps({"model": MODEL, "state": state, "questions": questions}).encode("utf-8")
    target = url()
    try:
        request = urllib.request.Request(
            target, data=body, method="POST",
            headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        )
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as reply:
            raw = reply.read(MAX_REPLY_BYTES + 1)
    except urllib.error.HTTPError as exc:
        raise JevError(f"http_{exc.code}") from None
    except TimeoutError:
        raise JevError("timeout") from None
    except urllib.error.URLError as exc:
        raise JevError("timeout" if isinstance(exc.reason, TimeoutError) else "network") from None
    except Exception:  # noqa: BLE001 - http.client errors can quote header values: keep only the code
        raise JevError("network") from None
    try:
        data = json.loads(raw.decode("utf-8")) if len(raw) <= MAX_REPLY_BYTES else None
    except (ValueError, RecursionError):
        data = None
    answers = data.get("answers") if isinstance(data, dict) else None
    if not isinstance(answers, dict):
        raise JevError("bad_response")
    return answers


def probability(value: Any) -> float | None:
    """A number in 0..1, or None."""
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return min(1.0, max(0.0, float(value)))
