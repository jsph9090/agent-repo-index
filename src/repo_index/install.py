"""`repo-index install` / `uninstall`: configure MCP server and fail-open hooks for AI coding clients."""
from __future__ import annotations

import copy
import difflib
import json
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None  # type: ignore[assignment]

CLIENTS = ("claude", "gemini", "antigravity", "cursor", "codex", "cline", "opencode")
SCOPES = ("project", "user")
SERVER_NAME = "repo-index"
ANTIGRAVITY_HOOK_GROUP = "repo-index-read-guard"

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _is_windows() -> bool:
    return os.name == "nt"


def _resolve_home(home: Path | None = None) -> Path:
    if home is not None:
        return Path(home).resolve()
    if _is_windows():
        profile = os.environ.get("USERPROFILE")
        if profile:
            return Path(profile).resolve()
    else:
        env_home = os.environ.get("HOME")
        if env_home:
            return Path(env_home).resolve()
    return Path.home().resolve()


def _xdg_config(home: Path) -> Path:
    if home == _resolve_home(None):
        xdg = os.environ.get("XDG_CONFIG_HOME")
        if xdg:
            return Path(xdg).resolve()
    return home / ".config"


def _read_text(path: Path) -> str | None:
    if not path.is_file():
        return None
    with path.open("r", encoding="utf-8-sig", newline="") as fh:
        return fh.read()


def _detect_newline(text: str | None) -> str:
    if text and "\r\n" in text:
        return "\r\n"
    return "\n"


def _match_newline(text: str, ref: str | None) -> str:
    nl = _detect_newline(ref)
    norm = text.replace("\r\n", "\n")
    return norm.replace("\n", nl) if nl != "\n" else norm


def _load_adapter_json(rel: str, fallback: dict[str, Any]) -> dict[str, Any]:
    path = _REPO_ROOT / rel
    if path.is_file():
        return json.loads(path.read_text(encoding="utf-8"))
    return copy.deepcopy(fallback)


def _load_adapter_text(rel: str, fallback: str) -> str:
    path = _REPO_ROOT / rel
    if path.is_file():
        return path.read_text(encoding="utf-8")
    return fallback


def _normalize_hook_item(item: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(item)
    cmd = out.get("command")
    args = out.pop("args", None)
    if isinstance(cmd, str) and isinstance(args, list) and args:
        out["command"] = " ".join([cmd, *(str(a) for a in args)])
    return out


def _normalize_hooks_map(hooks_map: dict[str, Any]) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for event, blocks in hooks_map.items():
        if not isinstance(blocks, list):
            continue
        norm_blocks: list[dict[str, Any]] = []
        for block in blocks:
            if not isinstance(block, dict):
                continue
            nb = copy.deepcopy(block)
            if isinstance(nb.get("hooks"), list):
                nb["hooks"] = [_normalize_hook_item(h) if isinstance(h, dict) else h for h in nb["hooks"]]
            norm_blocks.append(nb)
        out[event] = norm_blocks
    return out


def _claude_mcp(scope: str) -> dict[str, Any]:
    data = _load_adapter_json(
        "plugins/repo-index/.claude-plugin/plugin.json",
        {"mcpServers": {SERVER_NAME: {"command": "repo-index", "args": ["mcp", "--root", "${CLAUDE_PROJECT_DIR}"]}}},
    )
    entry = copy.deepcopy(data["mcpServers"][SERVER_NAME])
    if scope == "user":
        entry["args"] = ["mcp"]
    return entry


def _claude_hooks() -> dict[str, list[dict[str, Any]]]:
    data = _load_adapter_json(
        "plugins/repo-index/hooks/hooks.json",
        {
            "hooks": {
                "PreToolUse": [{"matcher": "Read|Bash|PowerShell",
                                "hooks": [{"type": "command", "command": "repo-index",
                                           "args": ["read-guard", "--format", "claude"], "timeout": 10}]}],
                "PostToolUse": [{"matcher": "Read|Edit|Write|MultiEdit|NotebookEdit|Grep|Glob|Bash|PowerShell|mcp__.*repo.index.*__find",
                                 "hooks": [{"type": "command", "command": "repo-index",
                                            "args": ["observe"], "timeout": 5}]}],
                "SessionStart": [{"hooks": [{"type": "command", "command": "repo-index",
                                             "args": ["refresh", "--quiet", "--if-built"], "timeout": 60}]}],
            }
        },
    )
    return _normalize_hooks_map(data.get("hooks", {}))


def _gemini_mcp(scope: str) -> dict[str, Any]:
    data = _load_adapter_json(
        "gemini-extension.json",
        {"mcpServers": {SERVER_NAME: {"command": "repo-index", "args": ["mcp", "--root", "${workspacePath}"]}}},
    )
    entry = copy.deepcopy(data["mcpServers"][SERVER_NAME])
    if scope == "user":
        entry["args"] = ["mcp"]
    return entry


def _gemini_hooks() -> dict[str, list[dict[str, Any]]]:
    data = _load_adapter_json(
        "hooks/hooks.json",
        {
            "hooks": {
                "BeforeTool": [{"matcher": "read_file|run_shell_command",
                                "hooks": [{"type": "command", "name": "repo-index-read-guard",
                                           "command": "repo-index read-guard --format generic", "timeout": 10000}]}],
                "AfterTool": [{"matcher": "read_file|read_many_files|replace|write_file|grep_search|search_file_content|glob|run_shell_command|find",
                               "hooks": [{"type": "command", "name": "repo-index-observe",
                                          "command": "repo-index observe", "timeout": 5000}]}],
                "SessionStart": [{"hooks": [{"type": "command", "name": "repo-index-refresh",
                                             "command": "repo-index refresh --quiet --if-built", "timeout": 60000}]}],
            }
        },
    )
    return _normalize_hooks_map(data.get("hooks", {}))


def _antigravity_mcp(root: Path, scope: str) -> dict[str, Any]:
    data = _load_adapter_json(
        "adapters/antigravity/.agents/mcp_config.json",
        {"mcpServers": {SERVER_NAME: {"command": "repo-index", "args": ["mcp", "--root", "/absolute/path/to/your/project"]}}},
    )
    entry = copy.deepcopy(data["mcpServers"][SERVER_NAME])
    entry["args"] = ["mcp", "--root", root.as_posix()] if scope == "project" else ["mcp"]
    return entry


def _antigravity_hooks() -> dict[str, Any]:
    data = _load_adapter_json(
        "adapters/antigravity/.agents/hooks.json",
        {
            ANTIGRAVITY_HOOK_GROUP: {
                "PreToolUse": [{"matcher": "view_file|read_file|run_command",
                                "hooks": [{"type": "command", "command": "repo-index read-guard --format antigravity",
                                           "timeout": 10}]}],
                "PostToolUse": [{"matcher": "view_file|read_file|edit_file|write_file|write_to_file|replace_file_content|multi_replace_file_content|grep_search|find_by_name|run_command|call_mcp_tool|mcp_repo-index_find",
                                 "hooks": [{"type": "command", "command": "repo-index observe", "timeout": 5}]}],
            }
        },
    )
    return {ANTIGRAVITY_HOOK_GROUP: _normalize_hooks_map(data[ANTIGRAVITY_HOOK_GROUP])}


def _antigravity_rule() -> str:
    return _load_adapter_text(
        "adapters/antigravity/.agents/rules/repo-index.md",
        "---\ntrigger: always_on\ndescription: \"Search the repository index before reading files.\"\n---\n\n"
        "## Repository search (repo-index)\n\n"
        "- Before exploring or opening a file, search: the `find` MCP tool, or `repo-index find '<keywords>'`.\n"
        "- Read only the returned line ranges (offset/limit or a ranged command), never a large file whole.\n"
        "- No useful hit: try other identifiers, then grep. Do not try to recover `[REDACTED:...]` text.\n",
    )


def _cursor_mcp(scope: str) -> dict[str, Any]:
    data = _load_adapter_json(
        "adapters/mcp/cursor.mcp.json",
        {"mcpServers": {SERVER_NAME: {"command": "repo-index", "args": ["mcp", "--root", "${workspaceFolder}"]}}},
    )
    entry = copy.deepcopy(data["mcpServers"][SERVER_NAME])
    if scope == "user":
        entry["args"] = ["mcp"]
    return entry


def _cline_mcp(root: Path, scope: str) -> dict[str, Any]:
    data = _load_adapter_json(
        "adapters/mcp/generic.mcp.json",
        {"mcpServers": {SERVER_NAME: {"command": "repo-index", "args": ["mcp", "--root", "/absolute/path/to/your/project"]}}},
    )
    entry = copy.deepcopy(data["mcpServers"][SERVER_NAME])
    entry["args"] = ["mcp", "--root", root.as_posix()] if scope == "project" else ["mcp"]
    return entry


def _opencode_mcp(scope: str) -> dict[str, Any]:
    data = _load_adapter_json(
        "adapters/mcp/opencode.json",
        {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {"servers": {SERVER_NAME: {"type": "local", "command": ["repo-index", "mcp"], "cwd": "."}}},
        },
    )
    entry = copy.deepcopy(data["mcp"]["servers"][SERVER_NAME])
    if scope == "user":
        entry.pop("cwd", None)
    return entry


def _codex_entry(root: Path, scope: str) -> tuple[str, list[str]]:
    raw = _load_adapter_text("adapters/mcp/codex.config.toml", 'command = "repo-index"\nargs = ["mcp"]\n')
    m_cmd = re.search(r'^command\s*=\s*"([^"]+)"', raw, re.MULTILINE)
    cmd = m_cmd.group(1) if m_cmd else "repo-index"
    args = ["mcp", "--root", root.as_posix()] if scope == "project" else ["mcp"]
    return cmd, args


def _cline_env_path(home: Path) -> Path | None:
    if home == _resolve_home(None):
        raw = os.environ.get("CLINE_MCP_SETTINGS_PATH", "").strip()
        if raw:
            p = Path(raw).expanduser()
            return p.resolve() if p.is_absolute() else (Path.cwd() / p).resolve()
    return None


def _cline_user_candidates(home: Path) -> list[Path]:
    candidates = [
        home / ".cline" / "data" / "settings" / "cline_mcp_settings.json",
        home / "AppData" / "Roaming" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json",
        home / "Library" / "Application Support" / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json",
        _xdg_config(home) / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json",
    ]
    if home == _resolve_home(None) and os.environ.get("APPDATA"):
        candidates.insert(
            1,
            Path(os.environ["APPDATA"]) / "Code" / "User" / "globalStorage" / "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json",
        )
    return candidates


def _cline_user_path(home: Path) -> Path:
    override = _cline_env_path(home)
    if override is not None:
        return override
    candidates = _cline_user_candidates(home)
    for path in candidates:
        if path.is_file():
            return path
    for path in candidates:
        if path.parent.is_dir():
            return path
    for path in candidates:
        if path.parent.name == "settings" and path.parent.parent.is_dir():
            return path
    return candidates[0]


def client_paths(root: Path, client: str, scope: str, home: Path | None = None) -> dict[str, Path]:
    """Target config file paths for `client` in `scope`."""
    if client not in CLIENTS:
        raise ValueError(f"unknown client: {client}")
    if scope not in SCOPES:
        raise ValueError(f"unknown scope: {scope}")
    h = _resolve_home(home)
    if client == "claude":
        return {
            "mcp": root / ".mcp.json" if scope == "project" else h / ".claude.json",
            "hooks": (root if scope == "project" else h) / ".claude" / "settings.json",
        }
    if client == "gemini":
        return {"settings": (root if scope == "project" else h) / ".gemini" / "settings.json"}
    if client == "antigravity":
        base = root / ".agents" if scope == "project" else h / ".gemini" / "config"
        return {"mcp": base / "mcp_config.json", "hooks": base / "hooks.json", "rule": base / "rules" / "repo-index.md"}
    if client == "cursor":
        return {"mcp": (root if scope == "project" else h) / ".cursor" / "mcp.json"}
    if client == "codex":
        return {"mcp": (root if scope == "project" else h) / ".codex" / "config.toml"}
    if client == "cline":
        if scope == "project":
            return {}
        return {"mcp": _cline_user_path(h)}
    # opencode
    return {"mcp": root / "opencode.json" if scope == "project" else _xdg_config(h) / "opencode" / "opencode.json"}


def _has_project_markers(root: Path, client: str) -> bool:
    if client == "claude":
        return (root / ".mcp.json").is_file() or (root / ".claude").is_dir() or (root / "CLAUDE.md").is_file()
    if client == "gemini":
        return (root / ".gemini").is_dir() or (root / "GEMINI.md").is_file()
    if client == "antigravity":
        return (root / ".agents").is_dir()
    if client == "cursor":
        return (root / ".cursor").is_dir() or (root / ".cursorrules").is_file()
    if client == "codex":
        return (root / ".codex").is_dir()
    if client == "cline":
        return False
    if client == "opencode":
        return (root / "opencode.json").is_file()
    return False


def _has_user_markers(home: Path, client: str) -> bool:
    if client == "claude":
        return (home / ".claude.json").is_file() or (home / ".claude").is_dir()
    if client == "gemini":
        gem = home / ".gemini"
        return (gem / "settings.json").is_file() or (gem / "extensions").is_dir() or (
            gem.is_dir() and not (gem / "config").is_dir() and not (gem / "antigravity").is_dir()
        )
    if client == "antigravity":
        return (home / ".gemini" / "config").is_dir() or (home / ".gemini" / "antigravity").is_dir()
    if client == "cursor":
        return (home / ".cursor").is_dir()
    if client == "codex":
        return (home / ".codex").is_dir()
    if client == "cline":
        override = _cline_env_path(home)
        if override is not None and (override.is_file() or override.parent.is_dir()):
            return True
        return any(
            p.is_file() or p.parent.is_dir() or (p.parent.name == "settings" and p.parent.parent.is_dir())
            for p in _cline_user_candidates(home)
        )
    if client == "opencode":
        return (_xdg_config(home) / "opencode").is_dir()
    return False


_CLI_BINS = {
    "claude": ("claude",),
    "gemini": ("gemini",),
    "antigravity": ("antigravity", "agy"),
    "cursor": ("cursor",),
    "codex": ("codex",),
    "cline": ("cline",),
    "opencode": ("opencode",),
}


def detect_clients(root: Path, scope: str = "project", *, home: Path | None = None,
                   check_path: bool | None = None) -> list[str]:
    """Detect installed or configured AI clients."""
    h = _resolve_home(home)
    use_path = (home is None) if check_path is None else check_path
    found: list[str] = []
    for client in CLIENTS:
        hit = _has_user_markers(h, client)
        if scope == "project":
            hit = hit or _has_project_markers(root, client)
        if not hit and use_path:
            hit = any(shutil.which(b) is not None for b in _CLI_BINS[client])
        if hit:
            found.append(client)
    return found


def _is_our_hook_item(item: Any) -> bool:
    if not isinstance(item, dict):
        return False
    name = str(item.get("name") or "")
    if name.startswith("repo-index"):
        return True
    cmd = item.get("command")
    if isinstance(cmd, str):
        parts = cmd.strip().split()
        return bool(parts) and Path(parts[0]).name in ("repo-index", "repo-index.exe")
    if isinstance(cmd, list) and cmd:
        return Path(str(cmd[0])).name in ("repo-index", "repo-index.exe")
    return False


def _merge_hooks_dict(existing: dict[str, Any], wanted: dict[str, list[dict[str, Any]]]) -> dict[str, Any]:
    out = copy.deepcopy(existing)
    for event, want_blocks in wanted.items():
        cur_list = out.get(event)
        if cur_list is None:
            out[event] = copy.deepcopy(want_blocks)
            continue
        if not isinstance(cur_list, list):
            raise ValueError(f"expected list for hooks.{event}")
        new_list = list(cur_list)
        for want_block in want_blocks:
            want_items = want_block.get("hooks", [])
            replaced = False
            for idx, block in enumerate(new_list):
                if not isinstance(block, dict) or not isinstance(block.get("hooks"), list):
                    continue
                if any(_is_our_hook_item(h) for h in block["hooks"]):
                    others = [h for h in block["hooks"] if not _is_our_hook_item(h)]
                    if not others:
                        new_list[idx] = copy.deepcopy(want_block)
                    else:
                        updated = copy.deepcopy(block)
                        updated["hooks"] = others + copy.deepcopy(want_items)
                        new_list[idx] = updated
                    replaced = True
                    break
            if not replaced:
                new_list.append(copy.deepcopy(want_block))
        out[event] = new_list
    return out


def _remove_hooks_dict(existing: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for event, cur_list in existing.items():
        if not isinstance(cur_list, list):
            out[event] = cur_list
            continue
        kept_blocks = []
        for block in cur_list:
            if not isinstance(block, dict) or not isinstance(block.get("hooks"), list):
                kept_blocks.append(block)
                continue
            kept_items = [h for h in block["hooks"] if not _is_our_hook_item(h)]
            if kept_items:
                nb = copy.deepcopy(block)
                nb["hooks"] = kept_items
                kept_blocks.append(nb)
        if kept_blocks:
            out[event] = kept_blocks
    return out


def _load_json(path: Path) -> tuple[str | None, dict[str, Any]]:
    raw = _read_text(path)
    if raw is None:
        return None, {}
    if not raw.strip():
        return raw, {}
    data = json.loads(raw)
    if not isinstance(data, dict):
        raise ValueError(f"expected JSON object in {path}")
    return raw, data


def _dump_json(data: dict[str, Any], *, newline: str = "\n") -> str:
    text = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    return text.replace("\n", newline) if newline != "\n" else text


def _merge_mcp_entry(existing: Any, desired: dict[str, Any], *,
                     managed_keys: tuple[str, ...] = ("command", "args")) -> dict[str, Any]:
    if not isinstance(existing, dict):
        return copy.deepcopy(desired)
    out = copy.deepcopy(existing)
    for key in managed_keys:
        if key in desired:
            out[key] = copy.deepcopy(desired[key])
    for key, val in desired.items():
        if key not in managed_keys:
            out.setdefault(key, copy.deepcopy(val))
    return out


def _strip_toml_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _parse_toml_header(line: str) -> list[str] | None:
    stripped = _strip_toml_comment(line).strip()
    if stripped.startswith("[[") and stripped.endswith("]]"):
        inner = stripped[2:-2].strip()
    elif stripped.startswith("[") and stripped.endswith("]"):
        inner = stripped[1:-1].strip()
    else:
        return None
    if not inner:
        return None
    parts: list[str] = []
    cur = []
    quote: str | None = None
    for ch in inner:
        if quote:
            if ch == quote:
                quote = None
            else:
                cur.append(ch)
        elif ch in ('"', "'"):
            quote = ch
        elif ch == ".":
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    parts.append("".join(cur).strip())
    return parts if all(parts) else None


def _split_toml_sections(text: str) -> list[tuple[list[str] | None, list[str]]]:
    sections: list[tuple[list[str] | None, list[str]]] = [(None, [])]
    ml_delim: str | None = None
    for line in text.splitlines(keepends=True):
        if ml_delim:
            sections[-1][1].append(line)
            if ml_delim in line:
                ml_delim = None
            continue
        header = _parse_toml_header(line)
        if header is not None:
            sections.append((header, [line]))
            continue
        sections[-1][1].append(line)
        no_comment = _strip_toml_comment(line)
        for delim in ('"""', "'''"):
            if no_comment.count(delim) % 2 == 1:
                ml_delim = delim
                break
    return sections


def _is_our_toml_header(header: list[str] | None) -> bool:
    return bool(header and len(header) >= 2 and header[0] == "mcp_servers" and header[1] == SERVER_NAME)


def _format_codex_section(cmd: str, args: list[str], *, nl: str = "\n") -> str:
    args_str = ", ".join(json.dumps(a) for a in args)
    return f"[mcp_servers.{SERVER_NAME}]{nl}command = {json.dumps(cmd)}{nl}args = [{args_str}]{nl}"


def _scan_toml_line(line: str, ml_delim: str | None, bracket_depth: int) -> tuple[str | None, int]:
    i = 0
    n = len(line)
    in_single = False
    in_double = False
    escaped = False
    while i < n:
        if ml_delim is not None:
            if ml_delim == '"""' and line[i] == "\\":
                i += 2
                continue
            if line.startswith(ml_delim, i):
                i += len(ml_delim)
                ml_delim = None
                continue
            i += 1
            continue
        ch = line[i]
        if escaped:
            escaped = False
            i += 1
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            i += 1
            continue
        if in_single:
            if ch == "'":
                in_single = False
            i += 1
            continue
        if line.startswith('"""', i):
            ml_delim = '"""'
            i += 3
            continue
        if line.startswith("'''", i):
            ml_delim = "'''"
            i += 3
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#":
            break
        elif ch in "[{":
            bracket_depth += 1
        elif ch in "]}":
            bracket_depth = max(0, bracket_depth - 1)
        i += 1
    return ml_delim, bracket_depth


def _toml_stmt_key(stmt_lines: list[str]) -> str | None:
    first = stmt_lines[0]
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(first):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return None
        elif ch == "=" and not in_single and not in_double:
            lhs = first[:idx].strip()
            if len(lhs) >= 2 and lhs[0] == lhs[-1] and lhs[0] in ('"', "'"):
                lhs = lhs[1:-1]
            return lhs or None
    return None


def _toml_kv_matches(key: str, stmt_lines: list[str], expected: Any) -> bool:
    raw = "".join(stmt_lines)
    if tomllib is not None:
        try:
            return tomllib.loads(raw).get(key) == expected
        except Exception:  # noqa: BLE001
            return False
    stripped = "\n".join(_strip_toml_comment(ln) for ln in raw.splitlines())
    if "=" not in stripped:
        return False
    rhs = stripped.split("=", 1)[1].strip()
    try:
        return json.loads(rhs) == expected
    except ValueError:
        return False


def _merge_toml_section(lines: list[str], cmd: str, args: list[str], nl: str) -> list[str]:
    header_line = lines[0]
    items: list[tuple[str, str | None, list[str]]] = []
    cur_stmt: list[str] = []
    ml_delim: str | None = None
    bracket_depth = 0
    for line in lines[1:]:
        if cur_stmt:
            cur_stmt.append(line)
            ml_delim, bracket_depth = _scan_toml_line(line, ml_delim, bracket_depth)
            if ml_delim is None and bracket_depth <= 0:
                items.append(("kv", _toml_stmt_key(cur_stmt), cur_stmt))
                cur_stmt = []
            continue
        if _strip_toml_comment(line).strip() == "":
            items.append(("raw", None, [line]))
            continue
        cur_stmt = [line]
        ml_delim, bracket_depth = _scan_toml_line(line, ml_delim, bracket_depth)
        if ml_delim is None and bracket_depth <= 0:
            items.append(("kv", _toml_stmt_key(cur_stmt), cur_stmt))
            cur_stmt = []
    if cur_stmt:
        items.append(("kv", _toml_stmt_key(cur_stmt), cur_stmt))

    args_str = ", ".join(json.dumps(a) for a in args)
    desired_lines = {
        "command": f"command = {json.dumps(cmd)}{nl}",
        "args": f"args = [{args_str}]{nl}",
    }
    expected_vals: dict[str, Any] = {"command": cmd, "args": args}

    out_items: list[list[str]] = []
    seen: set[str] = set()
    last_kv_idx: int | None = None
    for kind, key, stmt_lines in items:
        if kind == "kv" and key in desired_lines and key not in seen:
            seen.add(key)
            if _toml_kv_matches(key, stmt_lines, expected_vals[key]):
                out_items.append(stmt_lines)
            else:
                out_items.append([desired_lines[key]])
            last_kv_idx = len(out_items) - 1
        else:
            out_items.append(stmt_lines)
            if kind == "kv":
                last_kv_idx = len(out_items) - 1

    missing = [desired_lines[k] for k in ("command", "args") if k not in seen]
    if missing:
        insert_at = (last_kv_idx + 1) if last_kv_idx is not None else 0
        if insert_at > 0:
            prev = out_items[insert_at - 1]
            if prev and not prev[-1].endswith(("\n", "\r")):
                prev[-1] = prev[-1] + nl
        elif not header_line.endswith(("\n", "\r")):
            header_line = header_line + nl
        for mline in reversed(missing):
            out_items.insert(insert_at, [mline])

    out: list[str] = [header_line]
    for grp in out_items:
        out.extend(grp)
    return out


def _merge_toml(old_text: str | None, cmd: str, args: list[str]) -> str:
    nl = _detect_newline(old_text)
    block = _format_codex_section(cmd, args, nl=nl)
    if old_text is None or not old_text.strip():
        return block
    sections = _split_toml_sections(old_text)
    out_parts: list[str] = []
    replaced = False
    for header, lines in sections:
        if header == ["mcp_servers", SERVER_NAME] and not replaced:
            out_parts.append("".join(_merge_toml_section(lines, cmd, args, nl)))
            replaced = True
            continue
        out_parts.append("".join(lines))
    result = "".join(out_parts)
    if not replaced:
        if result and not result.endswith(("\n", "\r")):
            result += nl
        if result.strip():
            if not (result.endswith("\n\n") or result.endswith("\r\n\r\n")):
                result += nl
        result += block
    return result


def _remove_toml(old_text: str | None) -> str | None:
    if old_text is None:
        return None
    nl = _detect_newline(old_text)
    sections = _split_toml_sections(old_text)
    if not any(_is_our_toml_header(h) for h, _ in sections):
        return old_text
    kept = ["".join(lines) for h, lines in sections if not _is_our_toml_header(h)]
    joined = "".join(kept)
    result = joined.rstrip("\r\n \t") + nl if joined.strip() else ""
    return result if result else None


def _backup(path: Path) -> Path:
    """Copy `path` aside. The first `.bak` (the file as it was before we touched it) is never overwritten."""
    data = path.read_bytes()
    backup = path.with_name(path.name + ".bak")
    if backup.exists() and backup.read_bytes() != data:
        backup = path.with_name(f"{path.name}.bak.{time.strftime('%Y%m%d-%H%M%S')}.{time.time_ns() % 10**9:09d}")
    if not backup.exists():
        backup.write_bytes(data)
    return backup


def _apply_change(path: Path, old_text: str | None, new_text: str | None, *, dry_run: bool,
                  backup_on_modify: bool, root: Path) -> dict[str, Any] | None:
    if old_text == new_text:
        return None
    try:
        display = path.relative_to(root).as_posix()
    except ValueError:
        display = path.as_posix()
    diff = "".join(
        difflib.unified_diff(
            (old_text or "").splitlines(keepends=True),
            (new_text or "").splitlines(keepends=True),
            fromfile=f"a/{display}" if old_text is not None else "/dev/null",
            tofile=f"b/{display}" if new_text is not None else "/dev/null",
        )
    )
    action = "delete" if new_text is None else ("create" if old_text is None else "update")
    backup_path: Path | None = None
    if not dry_run:
        if old_text is not None and backup_on_modify and path.is_file():
            backup_path = _backup(path)
        if new_text is None:
            if path.is_file():
                path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("w", encoding="utf-8", newline="") as fh:
                fh.write(new_text)
    return {
        "path": path.as_posix(),
        "display": display,
        "action": action,
        "backup": backup_path.as_posix() if backup_path else None,
        "diff": diff,
    }


def _plan_client_install(root: Path, client: str, scope: str, home: Path, no_hooks: bool) -> list[tuple[Path, str | None, str | None]]:
    paths = client_paths(root, client, scope, home=home)
    plans: list[tuple[Path, str | None, str | None]] = []

    if client == "claude":
        old_mcp, data_mcp = _load_json(paths["mcp"])
        new_mcp = copy.deepcopy(data_mcp)
        servers = new_mcp.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"expected object for mcpServers in {paths['mcp']}")
        servers[SERVER_NAME] = _merge_mcp_entry(servers.get(SERVER_NAME), _claude_mcp(scope))
        nl = _detect_newline(old_mcp)
        plans.append((paths["mcp"], old_mcp, old_mcp if new_mcp == data_mcp and old_mcp is not None else _dump_json(new_mcp, newline=nl)))

        if not no_hooks:
            old_h, data_h = _load_json(paths["hooks"])
            new_h = copy.deepcopy(data_h)
            cur_hooks = new_h.get("hooks", {})
            if not isinstance(cur_hooks, dict):
                raise ValueError(f"expected object for hooks in {paths['hooks']}")
            new_h["hooks"] = _merge_hooks_dict(cur_hooks, _claude_hooks())
            nl_h = _detect_newline(old_h)
            plans.append((paths["hooks"], old_h, old_h if new_h == data_h and old_h is not None else _dump_json(new_h, newline=nl_h)))

    elif client == "gemini":
        old_s, data_s = _load_json(paths["settings"])
        new_s = copy.deepcopy(data_s)
        servers = new_s.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"expected object for mcpServers in {paths['settings']}")
        servers[SERVER_NAME] = _merge_mcp_entry(servers.get(SERVER_NAME), _gemini_mcp(scope))
        if not no_hooks:
            cur_hooks = new_s.get("hooks", {})
            if not isinstance(cur_hooks, dict):
                raise ValueError(f"expected object for hooks in {paths['settings']}")
            new_s["hooks"] = _merge_hooks_dict(cur_hooks, _gemini_hooks())
        nl_s = _detect_newline(old_s)
        plans.append((paths["settings"], old_s, old_s if new_s == data_s and old_s is not None else _dump_json(new_s, newline=nl_s)))

    elif client == "antigravity":
        old_mcp, data_mcp = _load_json(paths["mcp"])
        new_mcp = copy.deepcopy(data_mcp)
        servers = new_mcp.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"expected object for mcpServers in {paths['mcp']}")
        servers[SERVER_NAME] = _merge_mcp_entry(servers.get(SERVER_NAME), _antigravity_mcp(root, scope))
        nl = _detect_newline(old_mcp)
        plans.append((paths["mcp"], old_mcp, old_mcp if new_mcp == data_mcp and old_mcp is not None else _dump_json(new_mcp, newline=nl)))

        if not no_hooks:
            old_h, data_h = _load_json(paths["hooks"])
            new_h = copy.deepcopy(data_h)
            new_h.update(_antigravity_hooks())
            nl_h = _detect_newline(old_h)
            plans.append((paths["hooks"], old_h, old_h if new_h == data_h and old_h is not None else _dump_json(new_h, newline=nl_h)))

        old_rule = _read_text(paths["rule"])
        plans.append((paths["rule"], old_rule, _match_newline(_antigravity_rule(), old_rule)))

    elif client in ("cursor", "cline"):
        if "mcp" not in paths:
            return plans
        old_mcp, data_mcp = _load_json(paths["mcp"])
        new_mcp = copy.deepcopy(data_mcp)
        servers = new_mcp.setdefault("mcpServers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"expected object for mcpServers in {paths['mcp']}")
        desired = _cursor_mcp(scope) if client == "cursor" else _cline_mcp(root, scope)
        servers[SERVER_NAME] = _merge_mcp_entry(servers.get(SERVER_NAME), desired)
        nl = _detect_newline(old_mcp)
        plans.append((paths["mcp"], old_mcp, old_mcp if new_mcp == data_mcp and old_mcp is not None else _dump_json(new_mcp, newline=nl)))

    elif client == "opencode":
        old_mcp, data_mcp = _load_json(paths["mcp"])
        new_mcp = copy.deepcopy(data_mcp)
        if old_mcp is None and "$schema" not in new_mcp:
            new_mcp["$schema"] = "https://opencode.ai/config.json"
        mcp = new_mcp.setdefault("mcp", {})
        if not isinstance(mcp, dict):
            raise ValueError(f"expected object for mcp in {paths['mcp']}")
        servers = mcp.setdefault("servers", {})
        if not isinstance(servers, dict):
            raise ValueError(f"expected object for mcp.servers in {paths['mcp']}")
        servers[SERVER_NAME] = _merge_mcp_entry(servers.get(SERVER_NAME), _opencode_mcp(scope), managed_keys=("command",))
        nl = _detect_newline(old_mcp)
        plans.append((paths["mcp"], old_mcp, old_mcp if new_mcp == data_mcp and old_mcp is not None else _dump_json(new_mcp, newline=nl)))

    elif client == "codex":
        old_toml = _read_text(paths["mcp"])
        cmd, args = _codex_entry(root, scope)
        plans.append((paths["mcp"], old_toml, _merge_toml(old_toml, cmd, args)))

    return plans


def _clean_empty_json(data: dict[str, Any], *, is_opencode: bool = False) -> dict[str, Any] | None:
    if not data:
        return None
    if is_opencode and set(data.keys()) == {"$schema"}:
        return None
    return data


def _plan_client_uninstall(root: Path, client: str, scope: str, home: Path) -> list[tuple[Path, str | None, str | None]]:
    paths = client_paths(root, client, scope, home=home)
    plans: list[tuple[Path, str | None, str | None]] = []

    if client == "claude":
        old_mcp, data_mcp = _load_json(paths["mcp"])
        if old_mcp is not None:
            new_mcp = copy.deepcopy(data_mcp)
            servers = new_mcp.get("mcpServers")
            if isinstance(servers, dict) and SERVER_NAME in servers:
                servers.pop(SERVER_NAME, None)
                if not servers:
                    new_mcp.pop("mcpServers", None)
                cleaned = _clean_empty_json(new_mcp)
                nl = _detect_newline(old_mcp)
                plans.append((paths["mcp"], old_mcp, _dump_json(cleaned, newline=nl) if cleaned is not None else None))

        old_h, data_h = _load_json(paths["hooks"])
        if old_h is not None and isinstance(data_h.get("hooks"), dict):
            new_h = copy.deepcopy(data_h)
            rem = _remove_hooks_dict(new_h["hooks"])
            if rem != new_h["hooks"]:
                if rem:
                    new_h["hooks"] = rem
                else:
                    new_h.pop("hooks", None)
                cleaned = _clean_empty_json(new_h)
                nl_h = _detect_newline(old_h)
                plans.append((paths["hooks"], old_h, _dump_json(cleaned, newline=nl_h) if cleaned is not None else None))

    elif client == "gemini":
        old_s, data_s = _load_json(paths["settings"])
        if old_s is not None:
            new_s = copy.deepcopy(data_s)
            changed = False
            servers = new_s.get("mcpServers")
            if isinstance(servers, dict) and SERVER_NAME in servers:
                servers.pop(SERVER_NAME, None)
                if not servers:
                    new_s.pop("mcpServers", None)
                changed = True
            if isinstance(new_s.get("hooks"), dict):
                rem = _remove_hooks_dict(new_s["hooks"])
                if rem != new_s["hooks"]:
                    if rem:
                        new_s["hooks"] = rem
                    else:
                        new_s.pop("hooks", None)
                    changed = True
            if changed:
                cleaned = _clean_empty_json(new_s)
                nl_s = _detect_newline(old_s)
                plans.append((paths["settings"], old_s, _dump_json(cleaned, newline=nl_s) if cleaned is not None else None))

    elif client == "antigravity":
        old_mcp, data_mcp = _load_json(paths["mcp"])
        if old_mcp is not None:
            new_mcp = copy.deepcopy(data_mcp)
            servers = new_mcp.get("mcpServers")
            if isinstance(servers, dict) and SERVER_NAME in servers:
                servers.pop(SERVER_NAME, None)
                if not servers:
                    new_mcp.pop("mcpServers", None)
                cleaned = _clean_empty_json(new_mcp)
                nl = _detect_newline(old_mcp)
                plans.append((paths["mcp"], old_mcp, _dump_json(cleaned, newline=nl) if cleaned is not None else None))

        old_h, data_h = _load_json(paths["hooks"])
        if old_h is not None and ANTIGRAVITY_HOOK_GROUP in data_h:
            new_h = copy.deepcopy(data_h)
            new_h.pop(ANTIGRAVITY_HOOK_GROUP, None)
            cleaned = _clean_empty_json(new_h)
            nl_h = _detect_newline(old_h)
            plans.append((paths["hooks"], old_h, _dump_json(cleaned, newline=nl_h) if cleaned is not None else None))

        old_rule = _read_text(paths["rule"])
        if old_rule is not None and "repo-index" in old_rule:
            plans.append((paths["rule"], old_rule, None))

    elif client in ("cursor", "cline"):
        if "mcp" not in paths:
            return plans
        old_mcp, data_mcp = _load_json(paths["mcp"])
        if old_mcp is not None:
            new_mcp = copy.deepcopy(data_mcp)
            servers = new_mcp.get("mcpServers")
            if isinstance(servers, dict) and SERVER_NAME in servers:
                servers.pop(SERVER_NAME, None)
                if not servers:
                    new_mcp.pop("mcpServers", None)
                cleaned = _clean_empty_json(new_mcp)
                nl = _detect_newline(old_mcp)
                plans.append((paths["mcp"], old_mcp, _dump_json(cleaned, newline=nl) if cleaned is not None else None))

    elif client == "opencode":
        old_mcp, data_mcp = _load_json(paths["mcp"])
        if old_mcp is not None and isinstance(data_mcp.get("mcp"), dict):
            new_mcp = copy.deepcopy(data_mcp)
            mcp = new_mcp["mcp"]
            changed = False
            if isinstance(mcp.get("servers"), dict) and SERVER_NAME in mcp["servers"]:
                mcp["servers"].pop(SERVER_NAME, None)
                if not mcp["servers"]:
                    mcp.pop("servers", None)
                changed = True
            if SERVER_NAME in mcp:
                mcp.pop(SERVER_NAME, None)
                changed = True
            if changed:
                if not mcp:
                    new_mcp.pop("mcp", None)
                cleaned = _clean_empty_json(new_mcp, is_opencode=True)
                nl = _detect_newline(old_mcp)
                plans.append((paths["mcp"], old_mcp, _dump_json(cleaned, newline=nl) if cleaned is not None else None))

    elif client == "codex":
        old_toml = _read_text(paths["mcp"])
        if old_toml is not None:
            new_toml = _remove_toml(old_toml)
            if new_toml != old_toml:
                plans.append((paths["mcp"], old_toml, new_toml))

    return plans


def install(root: Path, *, client: str = "auto", scope: str = "project", no_hooks: bool = False,
            dry_run: bool = False, home: Path | None = None) -> dict[str, Any]:
    """Install MCP server config and fail-open hooks for detected or named client(s)."""
    root = Path(root).resolve()
    h = _resolve_home(home)
    if client == "auto":
        targets = detect_clients(root, scope, home=h, check_path=(home is None))
    elif client in CLIENTS:
        targets = [client]
    else:
        raise ValueError(f"unknown client: {client}")

    planned: list[tuple[str, list[tuple[Path, str | None, str | None]]]] = []
    errors: list[dict[str, str]] = []
    notes: list[dict[str, str]] = []
    succeeded_clients: list[str] = []

    for target in targets:
        if target == "cline" and scope == "project":
            notes.append({
                "client": "cline",
                "message": "Cline has no project-level MCP config; re-run with --client cline --scope user.",
            })
            continue
        try:
            client_plans = _plan_client_install(root, target, scope, h, no_hooks)
        except (ValueError, OSError) as exc:
            errors.append({"client": target, "error": str(exc)})
            continue
        planned.append((target, client_plans))

    changes: list[dict[str, Any]] = []
    unchanged: list[str] = []
    for target, client_plans in planned:
        try:
            for path, old_text, new_text in client_plans:
                applied = _apply_change(path, old_text, new_text, dry_run=dry_run, backup_on_modify=True, root=root)
                if applied is None:
                    unchanged.append(path.as_posix())
                else:
                    changes.append({"client": target, **applied})
        except OSError as exc:  # one unwritable file must not stop the other clients
            errors.append({"client": target, "error": str(exc)})
            continue
        succeeded_clients.append(target)
    return {"action": "install", "scope": scope, "dry_run": dry_run, "clients": succeeded_clients,
            "changes": changes, "unchanged": unchanged, "errors": errors, "notes": notes}


def install_observe_hook(root: Path, *, client: str, scope: str = "project",
                         dry_run: bool = False, home: Path | None = None) -> dict[str, Any]:
    """Install only the passive post-tool `observe` hook (no MCP server, read-guard, or rules)."""
    if client not in CLIENTS:
        raise ValueError(f"unknown client: {client}")
    root = Path(root).resolve()
    h = _resolve_home(home)
    paths = client_paths(root, client, scope, home=h)
    plans: list[tuple[Path, str | None, str | None]] = []

    if client == "claude":
        obs = {k: v for k, v in _claude_hooks().items() if k == "PostToolUse"}
        if obs:
            old_h, data_h = _load_json(paths["hooks"])
            new_h = copy.deepcopy(data_h)
            cur_hooks = new_h.get("hooks", {})
            if not isinstance(cur_hooks, dict):
                raise ValueError(f"expected object for hooks in {paths['hooks']}")
            new_h["hooks"] = _merge_hooks_dict(cur_hooks, obs)
            nl_h = _detect_newline(old_h)
            plans.append((paths["hooks"], old_h, old_h if new_h == data_h and old_h is not None else _dump_json(new_h, newline=nl_h)))
    elif client == "gemini":
        obs = {k: v for k, v in _gemini_hooks().items() if k == "AfterTool"}
        if obs:
            old_s, data_s = _load_json(paths["settings"])
            new_s = copy.deepcopy(data_s)
            cur_hooks = new_s.get("hooks", {})
            if not isinstance(cur_hooks, dict):
                raise ValueError(f"expected object for hooks in {paths['settings']}")
            new_s["hooks"] = _merge_hooks_dict(cur_hooks, obs)
            nl_s = _detect_newline(old_s)
            plans.append((paths["settings"], old_s, old_s if new_s == data_s and old_s is not None else _dump_json(new_s, newline=nl_s)))
    elif client == "antigravity":
        group = _antigravity_hooks().get(ANTIGRAVITY_HOOK_GROUP, {})
        obs = {k: v for k, v in group.items() if k == "PostToolUse"}
        if obs:
            old_h, data_h = _load_json(paths["hooks"])
            new_h = copy.deepcopy(data_h)
            new_h[ANTIGRAVITY_HOOK_GROUP] = obs
            nl_h = _detect_newline(old_h)
            plans.append((paths["hooks"], old_h, old_h if new_h == data_h and old_h is not None else _dump_json(new_h, newline=nl_h)))

    changes: list[dict[str, Any]] = []
    for path, old_text, new_text in plans:
        applied = _apply_change(path, old_text, new_text, dry_run=dry_run, backup_on_modify=True, root=root)
        if applied is not None:
            changes.append({"client": client, **applied})
    return {"action": "install-observe", "scope": scope, "dry_run": dry_run,
            "clients": [client] if changes else [], "changes": changes}


def uninstall(root: Path, *, client: str = "auto", scope: str = "project", dry_run: bool = False,
              home: Path | None = None) -> dict[str, Any]:
    """Remove only repo-index entries from client configs."""
    root = Path(root).resolve()
    h = _resolve_home(home)
    if client == "auto":
        targets = list(CLIENTS)
    elif client in CLIENTS:
        targets = [client]
    else:
        raise ValueError(f"unknown client: {client}")

    planned: list[tuple[str, list[tuple[Path, str | None, str | None]]]] = []
    errors: list[dict[str, str]] = []
    notes: list[dict[str, str]] = []
    for target in targets:
        if target == "cline" and scope == "project":
            if client == "cline":
                notes.append({
                    "client": "cline",
                    "message": "Cline has no project-level MCP config; pass --client cline --scope user.",
                })
            continue
        try:
            client_plans = _plan_client_uninstall(root, target, scope, h)
        except (ValueError, OSError) as exc:
            errors.append({"client": target, "error": str(exc)})
            continue
        planned.append((target, client_plans))

    changes: list[dict[str, Any]] = []
    touched_clients: list[str] = []
    for target, client_plans in planned:
        try:
            for path, old_text, new_text in client_plans:
                applied = _apply_change(path, old_text, new_text, dry_run=dry_run, backup_on_modify=True, root=root)
                if applied is not None:
                    if target not in touched_clients:
                        touched_clients.append(target)
                    changes.append({"client": target, **applied})
        except OSError as exc:
            errors.append({"client": target, "error": str(exc)})
    return {"action": "uninstall", "scope": scope, "dry_run": dry_run, "clients": touched_clients,
            "changes": changes, "errors": errors, "notes": notes}


def format_result(res: dict[str, Any]) -> str:
    lines: list[str] = []
    prefix = "[dry-run] " if res.get("dry_run") else ""
    errors = res.get("errors") or []
    notes = res.get("notes") or []
    if not res["clients"] and not res["changes"] and not errors and not notes:
        if res["action"] == "install":
            return f"{prefix}no supported clients detected in {res['scope']} scope (pass --client <name> to choose one)."
        return f"{prefix}no repo-index entries found in {res['scope']} scope."
    for ch in res["changes"]:
        note = f" (backup: {ch['backup']})" if ch.get("backup") else ""
        lines.append(f"{prefix}{ch['action']} [{ch['client']}] {ch['path']}{note}")
        if res.get("dry_run") and ch.get("diff"):
            lines.append(ch["diff"].rstrip("\n"))
    if not res["changes"] and res.get("unchanged"):
        lines.append(f"{prefix}already up to date ({', '.join(res['clients'])})")
    for n in notes:
        lines.append(f"{prefix}note [{n['client']}] {n['message']}")
    for err in errors:
        lines.append(f"{prefix}error [{err['client']}] {err['error']}")
    return "\n".join(lines)
