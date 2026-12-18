"""`repo-index observe`: post-tool hook that records which files the agent used (see `stats`).

Reads one hook payload on stdin: Claude Code PostToolUse, Gemini CLI AfterTool, Antigravity PostToolUse, or a
generic `{"tool_name", "tool_input", "cwd", "session_id"}`. Always fails open: exit 0 and `{}`, whatever happens.
Only tool names, ranged / whole, and paths of existing files inside the repository are recorded.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from typing import Any

from repo_index import stats
from repo_index.util import DATA_DIR, find_root

_TOOLS = {
    "read": {"read", "read_file", "readfile", "view_file", "read_many_files"},
    "edit": {"edit", "write", "multiedit", "notebookedit", "edit_file", "write_file", "replace", "write_to_file",
             "replace_file_content", "multi_replace_file_content", "apply_patch"},
    "search": {"grep", "glob", "grep_search", "search_file_content", "find_by_name", "codebase_search",
               "list_directory", "list_dir"},
    "shell": {"bash", "powershell", "shell", "run_shell_command", "run_command", "execute_command"},
}
_PATH_KEYS = ("file_path", "absolute_path", "notebook_path", "path", "target_file", "AbsolutePath", "Path",
              "TargetFile")
_FIND_CMD_RE = re.compile(r"(?:\brepo-index(?:\.exe)?|\brepo_index)\b[^;&|\n]*?\sfind(?:\s|$)")
_SHELL_READ = {"cat", "type", "get-content", "gc", "more", "less", "bat", "tac", "nl", "head", "tail", "sed", "awk"}
_SHELL_SEARCH = {"grep", "rg", "ag", "findstr", "select-string", "sls", "find", "fd"}


def payload_call(data: dict[str, Any]) -> tuple[str, str, dict[str, Any], str | None, str]:
    """(agent, tool name, tool input, cwd, session id) of a hook payload."""
    call = data.get("toolCall")
    event = str(data.get("hook_event_name") or data.get("hookEventName") or "")
    if isinstance(call, dict):
        roots = data.get("workspacePaths")
        cwd = data.get("cwd") or (roots[0] if isinstance(roots, list) and roots else None)
        agent, name, args = "antigravity", call.get("name"), call.get("args")
        sid = data.get("conversationId")
    else:
        agent = "gemini" if event == "AfterTool" or event == "BeforeTool" else (
            "claude" if event in ("PostToolUse", "PreToolUse") else "generic")
        name = data.get("tool_name") or data.get("tool")
        args = next((data[k] for k in ("tool_input", "args", "arguments", "input") if isinstance(data.get(k), dict)),
                    {})
        cwd = data.get("cwd")
        sid = data.get("session_id")
    args = args if isinstance(args, dict) else {}
    cwd = cwd or args.get("cwd") or args.get("Cwd") or args.get("directory")
    return agent, str(name or ""), args, str(cwd) if cwd else None, str(sid or "")


_FIND_TOOL_RE = re.compile(r"(?:.*[:_./-])?repo[-_]index(?:[:_./-].*)?[:_./-]+find")


def is_find_tool(name: str, args: dict[str, Any]) -> bool:
    """A call of this server's `find` MCP tool."""
    low = name.lower()
    if low == "call_mcp_tool":
        tool = args.get("ToolName") or args.get("tool_name") or args.get("tool")
        server = args.get("ServerName") or args.get("server_name") or args.get("server")
        return str(tool) == "find" and "repo" in str(server).lower()
    return low == "find" or bool(_FIND_TOOL_RE.fullmatch(low))


def _failed(data: dict[str, Any]) -> bool:
    response = data.get("tool_response")
    return bool(data.get("error") or (isinstance(response, dict) and response.get("error")))


def _inside(root: Path, raw: Any, cwd: str | None) -> str | None:
    """Repo-relative path when `raw` names an existing file inside `root`."""
    from repo_index.guard import _resolve

    try:
        if not isinstance(raw, str) or not raw or len(raw) > 1024:
            return None
        path = _resolve(raw, cwd or str(root)).resolve()
        rel = path.relative_to(root).as_posix()
        return rel if path.is_file() and rel.split("/")[0] not in (DATA_DIR, ".git") else None
    except (OSError, ValueError, RuntimeError):
        return None


def shell_uses(root: Path, command: str, cwd: str | None) -> list[tuple[str, list[str], bool]]:
    """(tool, repo files, ranged) for the reading, editing and searching parts of a shell command."""
    from repo_index import guard

    out: list[tuple[str, list[str], bool]] = []
    for seg, op in guard.split_segments(command):
        words = guard._strip_prefixes(guard.shell_words(seg, keep_backslash=os.name == "nt", stop_chars=";|"))
        if not words:
            continue
        name = guard._command_name(str(words[0]))
        if name == "git" and len(words) > 1 and str(words[1]) == "grep":
            name = "grep"
        if name not in _SHELL_READ and name not in _SHELL_SEARCH:
            continue
        args = [str(w).lstrip("<") for w in words[1:]]
        paths = list(dict.fromkeys(p for p in (_inside(root, a, cwd) for a in args) if p))
        if name in _SHELL_SEARCH:
            if op != "|" or paths:
                out.append(("search", paths, True))
        elif paths:
            if name == "sed" and any(a == "--in-place" or re.match(r"^-[a-zA-Z]*i", a) for a in args):
                out.append(("edit", paths, False))
            else:
                whole = op != "|" and bool(guard.cat_targets(seg, 0))
                out.append(("read", paths, not whole))
    return out


def observe(data: dict[str, Any], root: Path | None = None) -> None:
    """Record one hook payload. Raises on unexpected input (`handle` swallows it)."""
    agent, name, args, cwd, sid = payload_call(data)
    low = name.lower()
    tool = next((kind for kind, names in _TOOLS.items() if low in names), None)
    found = is_find_tool(name, args)
    if not (tool or found) or _failed(data):
        return
    root = (root or find_root(cwd)).resolve()
    env_stats = os.environ.get(stats.STATS_FILE_ENV)
    log_path = Path(env_stats) if env_stats else None
    if log_path is None and not (root / DATA_DIR).is_dir():  # global hooks must not create folders in repos that do not use the tool
        return
    cfg = stats.settings(root)
    if not stats.enabled(cfg):
        return
    base = {"agent": agent, "sid": stats.session_key(sid)}

    def use(kind: str, paths: list[str], ranged: bool | None = None) -> None:
        event: dict[str, Any] = {"ev": "use", **base, "tool": kind, "paths": paths[: stats.MAX_PATHS]}
        if kind == "read":
            event["ranged"] = bool(ranged)
        stats.record(root, event, cfg, log_path=log_path)

    if found:
        stats.record(root, {"ev": "claim", **base}, cfg, log_path=log_path)
    elif tool == "shell":
        command = str(args.get("command") or args.get("CommandLine") or "")
        if _FIND_CMD_RE.search(command):
            stats.record(root, {"ev": "claim", **base}, cfg, log_path=log_path)
        for kind, paths, ranged in shell_uses(root, command, cwd):
            use(kind, paths, ranged)
    else:
        raws = [args[k] for k in _PATH_KEYS if args.get(k)][:1]
        if low == "read_many_files":
            many = args.get("paths") or args.get("include")
            raws = many if isinstance(many, list) else raws
        paths = [p for p in (_inside(root, r, cwd) for r in raws[: stats.MAX_PATHS]) if p]
        if tool == "search":
            use("search", paths)
        elif paths:
            from repo_index.guard import _RANGE_KEYS, _is_range

            use(tool, paths, any(_is_range(k, args.get(k)) for k in _RANGE_KEYS))


def handle(raw: str, root: Path | None = None) -> None:
    try:
        data = json.loads(raw.lstrip("\ufeff"))
        if isinstance(data, dict):
            observe(data, root)
    except Exception:  # noqa: BLE001 - fail open, never block the agent
        pass


def run(root: str | None = None) -> int:
    try:
        explicit = root or os.environ.get("REPO_INDEX_ROOT")
        handle(sys.stdin.buffer.read().decode("utf-8", "replace"), Path(explicit) if explicit else None)
        sys.stdout.write("{}")
    except Exception:  # noqa: BLE001
        pass
    return 0
