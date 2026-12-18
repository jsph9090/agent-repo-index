"""Shared helpers: text folding, git calls, atomic replace."""
from __future__ import annotations

import os
import time
import unicodedata
from pathlib import Path

DATA_DIR = ".repo-index"


class _FoldTable(dict):
    def __missing__(self, code: int) -> int:
        ch = chr(code)
        if ch in "đĐ":
            out = ord("d")
        else:
            d = unicodedata.normalize("NFD", ch)
            out = ord(d[0]) if len(d) > 1 and unicodedata.combining(d[1]) else code
        self[code] = out
        return out


_FOLD = _FoldTable()


def fold(text: str) -> str:
    """Lower-case and strip diacritics; one output char per input char of NFC text (offsets are preserved)."""
    low = text.lower()
    return low if low.isascii() else low.translate(_FOLD)


def git(root: Path, *args: str) -> str | None:
    """stdout of `git <args>` in `root`, or None. Inherited GIT_DIR (set inside hooks) is ignored."""
    import subprocess  # this and uuid on demand: `observe` has to start fast

    env = {k: v for k, v in os.environ.items() if k not in ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE")}
    try:
        proc = subprocess.run(
            ["git", *args], cwd=str(root), capture_output=True, timeout=30, env=env, stdin=subprocess.DEVNULL
        )
    except (OSError, subprocess.SubprocessError):
        return None
    return proc.stdout.decode("utf-8", "replace") if proc.returncode == 0 else None


def find_root(start: Path | str | None = None) -> Path:
    """Nearest ancestor holding `.repo-index.yaml` or `.git`, else `start` itself."""
    base = Path(start or os.getcwd()).resolve()
    for p in (base, *base.parents):
        if (p / ".repo-index.yaml").is_file() or (p / ".git").exists():
            return p
    return base


def data_dir(root: Path) -> Path:
    """`<root>/.repo-index/`, self-ignored so it never gets committed."""
    path = root / DATA_DIR
    path.mkdir(parents=True, exist_ok=True)
    ignore = path / ".gitignore"
    if not ignore.is_file():
        ignore.write_text("*\n", encoding="utf-8")
    return path


def temp_path(target: Path) -> Path:
    import uuid

    return target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")


def replace(tmp: Path, target: Path) -> None:
    """os.replace with retries (Windows refuses while a reader holds the target open); drops tmp on failure."""
    for attempt in range(40):
        try:
            os.replace(tmp, target)
            return
        except OSError:
            if attempt == 39:
                try:
                    tmp.unlink()
                except OSError:
                    pass
                raise
            time.sleep(0.05)
