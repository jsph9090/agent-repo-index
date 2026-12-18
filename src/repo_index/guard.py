"""Big-read guard: a pre-tool hook check usable by any agent harness.

Denies a whole-file read of a text file larger than `read_guard.max_whole_read_kb` (no offset/limit), and a shell
`cat|type|Get-Content|gc` that prints such a file without a line range. Images, PDFs, notebooks, binaries, ranged
reads and piped/redirected output are allowed. Fail-open: any error allows the call.
This is a best-effort nudge that keeps agents from loading big files by accident, not a security boundary: other
programs, scripts, aliases or unusual shell syntax can still print a whole file.
Disable with env `REPO_INDEX_READ_GUARD=0`.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from repo_index import observe, stats
from repo_index.config import load_config
from repo_index.util import DATA_DIR, find_root

READ_GUARD_ENV = "REPO_INDEX_READ_GUARD"
_READ_TOOLS = {"read", "read_file", "readfile", "view_file"}
_SHELL_TOOLS = {"bash", "powershell", "shell", "run_shell_command", "run_command", "execute_command"}
_PATH_KEYS = ("file_path", "absolute_path", "path", "target_file", "AbsolutePath", "Path")
_RANGE_KEYS = ("offset", "limit", "pages", "start_line", "end_line", "StartLine", "EndLine", "ByteOffset")

_EXPANSION_START_RE = re.compile(r"[A-Za-z_{(]")  # after `$`: $VAR, ${VAR}, $(cmd) are unresolvable
_WHITESPACE = " \t\r\n"
_DQ_ESCAPABLE = '"\\$`\n'  # chars a backslash escapes inside double quotes


class Token(str):
    """A shell word after quote removal; `expands` is True when it holds an unquoted or double-quoted
    `$VAR` / `${VAR}` / `$(...)` / backtick (single-quoted text is literal and never expands)."""

    expands: bool = False


def _starts_expansion(text: str, i: int) -> bool:
    return text[i] == "`" or (text[i] == "$" and i + 1 < len(text) and bool(_EXPANSION_START_RE.match(text[i + 1])))


def shell_words(text: str, *, keep_backslash: bool = False, stop_chars: str = ";&|") -> list[Token]:
    """Quote-aware POSIX-ish word split up to the first control operator (; & |).

    `keep_backslash=True` keeps backslashes literal outside single quotes (Windows paths for PowerShell/`type`);
    `stop_chars` overrides the control characters that end the split. Defaults keep POSIX behaviour.
    Raises ValueError on unbalanced quotes (callers fail open).
    """
    words: list[Token] = []
    buf: list[str] = []
    expands = False
    in_word = False

    def _flush() -> None:
        nonlocal buf, expands, in_word
        if in_word:
            tok = Token("".join(buf))
            tok.expands = expands
            words.append(tok)
        buf, expands, in_word = [], False, False

    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c in _WHITESPACE:
            _flush()
            i += 1
            continue
        if c in stop_chars:
            break
        in_word = True
        if c == "'":
            j = text.find("'", i + 1)
            if j < 0:
                raise ValueError("unbalanced single quote")
            buf.append(text[i + 1 : j])
            i = j + 1
            continue
        if c == '"':
            i += 1
            while True:
                if i >= n:
                    raise ValueError("unbalanced double quote")
                c2 = text[i]
                if c2 == '"':
                    i += 1
                    break
                if c2 == "\\" and not keep_backslash and i + 1 < n and text[i + 1] in _DQ_ESCAPABLE:
                    buf.append(text[i + 1])
                    i += 2
                    continue
                if _starts_expansion(text, i):
                    expands = True
                buf.append(c2)
                i += 1
            continue
        if c == "\\" and not keep_backslash and i + 1 < n:
            buf.append(text[i + 1])
            i += 2
            continue
        if _starts_expansion(text, i):
            expands = True
        buf.append(c)
        i += 1
    _flush()
    return words


ALLOWED_READ_EXTS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".ico", ".svg", ".tif", ".tiff",
    ".pdf", ".ipynb",
}
_CAT_CMDS = {"cat", "type", "get-content", "gc", "more", "less", "bat", "tac", "nl"}
_BYTE_CMDS = {"head", "tail"}  # ranged unless `-c` asks for more than the limit
# wrapper commands -> their options that take a value
_PREFIX_CMDS = {"command": set(), "builtin": set(), "sudo": {"-u", "-g", "-h", "-p", "-C", "-D", "-r", "-t"},
                "env": {"-u", "-C", "-S"}}
_ASSIGN_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*=")
_SIZE_UNITS = {"": 1, "b": 512, "k": 1024, "m": 1024**2, "g": 1024**3}
_PS_PATH_PARAMS = {"-path", "-literalpath", "-lp"}
_PS_VALUE_PARAMS = {"-encoding", "-delimiter", "-readcount", "-stream", "-filter", "-include", "-exclude", "-credential"}
_PS_RANGE_PARAMS = {"-totalcount", "-head", "-first", "-tail", "-last"}
_CONTROL = (";", "&&", "||", "|", "&", "\n")


def split_segments(command: str) -> list[tuple[str, str]]:
    """Quote-aware split into (segment, following_operator); operator is '' at the end."""
    out: list[tuple[str, str]] = []
    buf: list[str] = []
    i, n = 0, len(command)
    quote = ""
    while i < n:
        c = command[i]
        if quote:
            buf.append(c)
            if c == quote:
                quote = ""
            elif c == "\\" and quote == '"' and i + 1 < n:
                buf.append(command[i + 1])
                i += 1
            i += 1
            continue
        if c in "'\"":
            quote = c
            buf.append(c)
            i += 1
            continue
        if c == "\\" and i + 1 < n and command[i + 1] != "\n":
            buf.extend(command[i : i + 2])
            i += 2
            continue
        op = next((o for o in _CONTROL if command.startswith(o, i)), "")
        if op:
            # `2>&1` / `>&2` are redirections, not control operators
            if op == "&" and ((buf and buf[-1] in "<>") or command.startswith("&>", i)):
                buf.append(c)
                i += 1
                continue
            out.append(("".join(buf), op))
            buf = []
            i += len(op)
            continue
        buf.append(c)
        i += 1
    if quote:
        raise ValueError("unbalanced quote")
    out.append(("".join(buf), ""))
    return [(s, o) for s, o in out if s.strip() or o]


def _native_path(p: str) -> str:
    """Git Bash `/c/<dir>` -> drive path `C:/<dir>` on Windows; `~` expansion."""
    if p.startswith("~"):
        p = os.path.expanduser(p)
    m = re.match(r"^/([A-Za-z])/(.*)$", p)
    if m and os.name == "nt":
        return f"{m.group(1).upper()}:/{m.group(2)}"
    return p


def _resolve(p: str, cwd: str | None) -> Path:
    path = Path(_native_path(p))
    if not path.is_absolute() and cwd:
        path = Path(_native_path(cwd)) / path
    if os.name != "nt" and "\\" in p and not path.exists():  # PowerShell on POSIX also takes `sub\file`
        return _resolve(p.replace("\\", "/"), cwd)
    return path


def oversized_text_file(path: Path, limit_bytes: int) -> int | None:
    """Size in bytes when `path` is a text file larger than the limit, else None."""
    if path.suffix.lower() in ALLOWED_READ_EXTS:
        return None
    try:
        if not path.is_file():
            return None
        size = path.stat().st_size
        if size <= limit_bytes:
            return None
        with path.open("rb") as fh:
            if b"\x00" in fh.read(8192):
                return None  # binary
    except OSError:
        return None
    return size


_REDIR_RE = re.compile(r"^(\d*|&)>(>?)(&?)(.*)$")


def _command_name(word: str) -> str:
    return re.sub(r"\.(exe|com)$", "", re.split(r"[\\/]", word)[-1].lower())


def _strip_prefixes(words: list[Any]) -> list[Any]:
    """Drop leading env assignments and `command|builtin|sudo|env [options]`."""
    while words:
        if _ASSIGN_RE.match(str(words[0])):
            words = words[1:]
            continue
        name = _command_name(str(words[0]))
        if name not in _PREFIX_CMDS:
            break
        words = words[1:]
        while words and str(words[0]).startswith("-"):
            opt = str(words[0])
            if name == "command" and opt in ("-v", "-V"):
                return []  # only looks the name up
            words = words[2 if opt in _PREFIX_CMDS[name] else 1 :]
    return words


def _byte_count(args: list[Any], limit: int) -> tuple[bool, list[Any]]:
    """(`head|tail -c` prints more than `limit` bytes, args without the count)."""
    large = False
    rest: list[Any] = []
    i = 0
    while i < len(args):
        a = str(args[i])
        m = re.match(r"^(?:-[qvz]*c|--bytes(?:=|$))(.*)$", a)
        if not m:
            rest.append(args[i])
            i += 1
            continue
        value = m.group(1)
        if not value and i + 1 < len(args):
            i += 1
            value = str(args[i])
        n = re.match(r"^([+-]?)(\d+)([bkmg]?)(?:i?b)?$", value.lower())
        if n:  # `+N` / `-N` mean "all but N": large
            large = bool(n.group(1) == "+" or (n.group(1) == "-" and value.startswith("-"))
                         or int(n.group(2)) * _SIZE_UNITS[n.group(3)] > limit)
        i += 1
    return large, rest


def _cat_args(words: list[Any], limit: int) -> list[str] | None:
    words = _strip_prefixes(words)
    if not words:
        return None
    name, args = _command_name(str(words[0])), words[1:]
    if name in _BYTE_CMDS:
        large, args = _byte_count(args, limit)
        if not large:
            return None
    elif name not in _CAT_CMDS:
        return None
    files: list[str] = []
    i = 0
    while i < len(args):
        a = str(args[i])
        low = a.lower()
        m = _REDIR_RE.match(a)
        if m:
            fd, _append, dup, target = m.groups()
            if fd == "&" or fd in ("", "1"):
                if fd != "&" and dup and (target.isdigit() or target == "-"):
                    i += 1  # `>&2` / `1>&2`: stdout duplicated to another fd, still reaches the context
                    continue
                return None  # stdout (`>`, `>>`, `1>`, `1>>`, `&>`) redirected to a file: nothing reaches the context
            # stderr / other fd (`2>/dev/null`, `2>&1`, `2> err.log`): stdout still prints the file
            i += 2 if not target and not dup else 1
            continue
        r = re.match(r"^0?(<+)(.*)$", a)
        if r:
            marks, target = r.groups()
            if len(marks) > 1:  # heredoc / here-string: the next word is not a file
                i += 1 if target else 2
                continue
            if target and not target.startswith(("(", "&", ">")) and not getattr(args[i], "expands", False):
                files.append(target)  # `<file`; a lone `<` leaves the file as the next word
            i += 1
            continue
        if low in _PS_RANGE_PARAMS or any(low.startswith(r + ":") for r in _PS_RANGE_PARAMS):
            return None
        if low in _PS_PATH_PARAMS:
            if i + 1 < len(args):
                if not getattr(args[i + 1], "expands", False):
                    files.append(str(args[i + 1]))
                i += 2
                continue
        if low in _PS_VALUE_PARAMS:
            i += 2
            continue
        if a.startswith("-") and a != "-":
            i += 1
            continue
        if not getattr(args[i], "expands", False) and not any(ch in a for ch in "*?"):
            files.append(a)
        i += 1
    return files


def cat_targets(segment: str, limit: int = 16 * 1024) -> list[str] | None:
    """File args of a cat/type/Get-Content segment that prints whole files; None if not such a segment
    (or ranged / stdout-redirected / unresolvable).

    Tokenizes twice and unions the candidates: POSIX (backslash escapes) and literal-backslash (Windows paths
    such as `Get-Content sub\\big.py` / `type sub\\big.py`, where backslash is a path separator). Segments come
    from `split_segments`, so `&` inside them is only part of a redirection (`2>&1`, `&>`), never a control op.
    """
    literal = _cat_args(shell_words(segment, keep_backslash=True, stop_chars=";|"), limit)
    posix = _cat_args(shell_words(segment, stop_chars=";|"), limit)
    if literal is None or posix is None:
        return None
    return literal + [f for f in posix if f not in literal]


def _terms_for(path: Path) -> str:
    stem = re.sub(r"[_\-.]+", " ", path.stem).strip()
    return stem or path.name


def _rel_display(path: Path, cwd: str | None) -> str:
    try:
        if cwd:
            return path.resolve().relative_to(Path(_native_path(cwd)).resolve()).as_posix()
    except (ValueError, OSError):
        pass
    return path.as_posix()


def deny_message(path: Path, size: int, limit_kb: float, cwd: str | None, via: str) -> str:
    disp = _rel_display(path, cwd)
    return (
        f"[read guard] {via} of `{disp}` ({size / 1024:.1f}KB) exceeds the {limit_kb:g}KB whole-file limit. "
        f"Do this instead: run `repo-index outline {disp}` (or the `outline` MCP tool) for its symbols with line "
        f"ranges, or `repo-index find '{_terms_for(path)}'` (or the `find` MCP tool, with your own terms) "
        f"to get file:line anchors, then read `{disp}` with offset/limit (e.g. offset=<line> limit=120) "
        f"or a ranged command (`sed -n '1,120p'`, `head -n 120`, `Get-Content -TotalCount 120`). "
        f"Set {READ_GUARD_ENV}=0 to disable for a human session."
    )


def _is_range(key: str, value: Any) -> bool:
    if value in (None, ""):
        return False
    if key == "limit":
        try:
            return float(value) > 0
        except (TypeError, ValueError):
            return True
    return True


def guard_decide(hook_input: dict[str, Any], *, config: dict[str, Any] | None = None,
                 environ: dict[str, str] | None = None,
                 blocked: list[tuple[Path, int, str]] | None = None) -> str | None:
    """Deny reason, or None (allow). Never raises. A denial appends (file, size, read|shell) to `blocked`."""
    try:
        env = os.environ if environ is None else environ
        if str(env.get(READ_GUARD_ENV, "1")).strip().lower() in {"0", "false", "no", "off"}:
            return None
        call = hook_input.get("toolCall")
        if isinstance(call, dict):  # Antigravity: {"toolCall": {"name", "args"}, "cwd", "workspacePaths"}
            roots = hook_input.get("workspacePaths")
            hook_input = {"tool_name": call.get("name"), "tool_input": call.get("args"),
                          "cwd": hook_input.get("cwd") or (roots[0] if isinstance(roots, list) and roots else None)}
        tool = str(hook_input.get("tool_name") or hook_input.get("tool") or "").lower()
        if tool not in _READ_TOOLS | _SHELL_TOOLS:
            return None
        ti: dict[str, Any] = {}
        for key in ("tool_input", "args", "arguments", "input"):
            if isinstance(hook_input.get(key), dict):
                ti = hook_input[key]
                break
        cwd = str(hook_input.get("cwd") or ti.get("cwd") or ti.get("directory") or "") or None
        cfg = config or load_config(find_root(cwd))["read_guard"]
        if not cfg.get("enabled", True):
            return None
        limit_kb = float(cfg.get("max_whole_read_kb", 16))
        limit = int(limit_kb * 1024)
        if tool in _READ_TOOLS:
            if any(_is_range(k, ti.get(k)) for k in _RANGE_KEYS):
                return None
            fp = next((str(ti[k]) for k in _PATH_KEYS if ti.get(k)), "")
            if not fp:
                return None
            path = _resolve(fp, cwd)
            size = oversized_text_file(path, limit)
            if not size:
                return None
            if blocked is not None:
                blocked.append((path, size, "read"))
            return deny_message(path, size, limit_kb, cwd, "Whole-file read")
        command = str(ti.get("command") or ti.get("CommandLine") or "")
        if not re.search(r"(?i)\b(cat|type|get-content|gc|more|less|bat|tac|nl|head|tail)\b", command):
            return None
        for seg, op in split_segments(command):
            if op == "|":
                continue  # piped into head/grep/Select-Object...: output is filtered
            for t in cat_targets(seg, limit) or []:
                path = _resolve(t, cwd)
                size = oversized_text_file(path, limit)
                if size:
                    if blocked is not None:
                        blocked.append((path, size, "shell"))
                    return deny_message(path, size, limit_kb, cwd, f"`{seg.strip()[:60]}`")
        return None
    except Exception:  # noqa: BLE001 - fail-open
        return None


def _record_block(data: dict[str, Any], blocked: list[tuple[Path, int, str]]) -> None:
    """Statistics of a denial; only in repos that already use the index, never raises."""
    try:
        agent, _, _, cwd, sid = observe.payload_call(data)
        root = find_root(cwd).resolve()
        if not (root / DATA_DIR).is_dir():
            return
        for path, size, tool in blocked:
            rel = path.resolve().relative_to(root).as_posix()  # outside the repo: not recorded
            stats.record(root, {"ev": "block", "agent": agent, "sid": stats.session_key(sid), "tool": tool,
                                "path": rel, "bytes": size})
    except Exception:  # noqa: BLE001
        pass


def guard_handle(raw_stdin: str, fmt: str = "claude", **kwargs: Any) -> tuple[int, str, str]:
    """(exit code, stdout, stderr) of the hook for one stdin payload."""
    allow = (0, "{}" if fmt == "antigravity" else "", "")  # Antigravity expects JSON on every exit 0
    try:
        data = json.loads(raw_stdin.lstrip("\ufeff") or "{}")
    except ValueError:
        return allow
    if not isinstance(data, dict):
        return allow
    blocked: list[tuple[Path, int, str]] = []
    reason = guard_decide(data, blocked=blocked, **kwargs)
    if not reason:
        return allow
    _record_block(data, blocked)
    if fmt == "exit-code":
        return 2, "", reason
    if fmt in ("generic", "antigravity"):
        return 0, json.dumps({"decision": "deny", "reason": reason}), ""
    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": "deny",
                                  "permissionDecisionReason": reason}}
    return 0, json.dumps(out), ""
