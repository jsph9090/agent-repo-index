"""`repo-index install-git-hooks`: refresh the index after merge, branch checkout and rebase/amend."""
from __future__ import annotations

import os
import shlex
import sys
from pathlib import Path

from repo_index.util import git

HOOKS = ("post-merge", "post-checkout", "post-rewrite")
BEGIN = "# >>> repo-index >>>"
END = "# <<< repo-index <<<"


def _block(name: str) -> str:
    # background, silent, never fails git; only refreshes a work tree that already has an index
    py = shlex.quote(Path(sys.executable).as_posix())
    cmd = f"{py} -m repo_index refresh --quiet --if-built </dev/null >/dev/null 2>&1 &"
    if name == "post-checkout":  # $3 = 0 is a file checkout
        cmd = f'if [ "$3" != "0" ]; then\n  {cmd}\nfi'
    return f"{BEGIN}\n{cmd}\n{END}\n"


def install(root: Path) -> dict[str, list[str]]:
    """Writes or updates our block; an existing shell hook keeps its content, other hooks are left alone."""
    out = git(root, "rev-parse", "--git-path", "hooks")
    if out is None:
        raise RuntimeError(f"not a git repository: {root}")
    hooks_dir = Path(out.strip())
    if not hooks_dir.is_absolute():
        hooks_dir = root / hooks_dir
    hooks_dir.mkdir(parents=True, exist_ok=True)
    result: dict[str, list[str]] = {"installed": [], "skipped": []}
    for name in HOOKS:
        path = hooks_dir / name
        text = path.read_bytes().decode("utf-8", "surrogateescape") if path.is_file() else "#!/bin/sh\n"
        first = text.split("\n", 1)[0].strip()
        if not (first.startswith("#!") and first.endswith("sh")):
            result["skipped"].append(f"{path.as_posix()} (not a shell script)")
            continue
        if BEGIN in text and END in text:
            head, _, rest = text.partition(BEGIN)
            text = head + _block(name) + rest.partition(END)[2].lstrip("\r\n")
        else:  # right after the shebang, so an early `exit` in the existing hook cannot skip it
            shebang, _, body = text.partition("\n")
            text = f"{shebang}\n{_block(name)}{body}"
        path.write_bytes(text.encode("utf-8", "surrogateescape"))
        os.chmod(path, 0o755)
        result["installed"].append(path.as_posix())
    return result
