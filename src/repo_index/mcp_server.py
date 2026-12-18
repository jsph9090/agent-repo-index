"""MCP stdio server (newline-delimited JSON-RPC 2.0) exposing `find`, `outline`, `status`, `refresh`, `stats`,
`choose_worker` and `record_outcome`."""
from __future__ import annotations

import json
import sys
import uuid
from pathlib import Path
from typing import Any, BinaryIO

from repo_index import __version__, engine, stats, workers

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")

TOOLS = [
    {
        "name": "find",
        "description": "Search the repository index. Returns file:line snippets; read those line ranges instead "
                       "of whole files. With budget_kb, returns whole code blocks packed into that size. Blocks "
                       "already returned on this connection are referenced, not repeated.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords or identifiers"},
                "category": {"type": "string", "description": "Only this source category (see status)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                "goal": {"type": "string", "description": "The task at hand: files and identifiers it names rank "
                                                          "higher. Enough on its own, without query"},
                "budget_kb": {"type": "number", "minimum": 0.5, "maximum": 256},
                "rerank": {"type": "string", "enum": ["local", "jev"],
                           "description": "Filter / reorder files with a decision backend. jev is opt-in in the "
                                          "repo config and sends the goal, paths and short snippets to an "
                                          "external API"},
            },
        },
    },
    {
        "name": "outline",
        "description": "Symbols / headings of one file with line ranges, to choose what to read.",
        "inputSchema": {
            "type": "object",
            "properties": {"file": {"type": "string", "description": "Repository-relative path"}},
            "required": ["file"],
        },
    },
    {
        "name": "status",
        "description": "Freshness and size of the repository index.",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "refresh",
        "description": "Update the index (incremental unless full=true).",
        "inputSchema": {"type": "object", "properties": {"full": {"type": "boolean", "default": False}}},
    },
    {
        "name": "stats",
        "description": "Local usage statistics: estimated savings and whether search results were used (read-only).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "since": {"type": "string", "description": "<days>d or all", "default": "all"},
                "by": {"type": "string", "enum": ["day", "agent", "tool"]},
            },
        },
    },
    {
        "name": "choose_worker",
        "description": "Pick a worker (agent / model) for a task kind from recorded reviewer verdicts (read-only).",
        "annotations": {"readOnlyHint": True},
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "description": "domain/kind, e.g. backend/bugfix"},
                "candidates": {"type": "string", "description": "Repository-relative YAML file of candidates"},
                "goal": {"type": "string"},
                "backend": {"type": "string", "enum": ["local", "jev"], "default": "local",
                            "description": "jev is opt-in and sends the goal and candidate guidance to an external API"},
                "explain": {"type": "boolean", "default": False},
            },
            "required": ["kind", "candidates"],
        },
    },
    {
        "name": "record_outcome",
        "description": "Record the verdict of a reviewer or coordinator on a finished task. Never record a worker's "
                       "report about its own work.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {"type": "string", "description": "Task id (stored hashed)"},
                "agent": {"type": "string"},
                "model": {"type": "string"},
                "kind": {"type": "string"},
                "verdict": {"type": "string", "enum": ["approve", "request_changes", "fail", "timeout"]},
                "files_opened": {"type": "integer", "minimum": 0},
                "tokens": {"type": "integer", "minimum": 0},
                "goal": {"type": "string", "description": "Kept as keywords only, and only if the repo opted in"},
            },
            "required": ["task", "agent", "model", "kind", "verdict"],
        },
    },
]


def _call(root: Path, name: str, args: dict[str, Any], agent: str = "", session: str = "") -> str:
    if name == "find":
        query, goal = (v if isinstance(v, str) and v.strip() else None for v in (args.get("query"), args.get("goal")))
        if not (query or goal):
            raise ValueError("`query` or `goal` (non-empty string) is required")
        budget = args.get("budget_kb")
        res = engine.find_context(root, query, goal=goal, budget_kb=budget, session=session,
                                  category=args.get("category") or None, limit=args.get("limit") or None,
                                  rerank=args.get("rerank") or None)
        stats.record_find(root, query or goal, res["returned"], tool="mcp", agent=agent)
        return "\n".join([*(f"warning: {note}" for note in res["warnings"]), res["text"]])
    if name == "choose_worker":
        base = root.resolve()
        path = (base / str(args.get("candidates") or "")).resolve()
        if not path.is_relative_to(base) or not path.is_file():
            raise ValueError("`candidates` must be a file inside the repository")
        res = workers.choose(root, kind=args.get("kind"), candidates=path, goal=args.get("goal") or None,
                             backend=args.get("backend") or "local")
        text = workers.format_choice(res, explain=bool(args.get("explain")))
        return f"warning: {res['warning']}\n{text}" if res["warning"] else text
    if name == "record_outcome":
        fields = ("task", "agent", "model", "kind", "verdict", "files_opened", "tokens", "goal")
        row = workers.record(root, **{k: args.get(k) for k in fields})
        return f"recorded {row['verdict']} for {row['agent']}/{row['model']} on {row['kind']} (task {row['task']})"
    if name == "outline":
        return engine.outline(root, str(args.get("file") or ""))
    if name == "stats":
        return stats.format_report(stats.report(root, since=str(args.get("since") or "all"), by=args.get("by") or None))
    if name == "status":
        return json.dumps(engine.status(root), ensure_ascii=False, indent=1)
    return json.dumps(engine.refresh(root, full=bool(args.get("full"))), ensure_ascii=False, indent=1)


def handle(root: Path, msg: Any, client: dict[str, str] | None = None) -> dict[str, Any] | None:
    """Response for one JSON-RPC message; None for notifications and client responses."""
    if not isinstance(msg, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "invalid request"}}
    method, rid = msg.get("method"), msg.get("id")
    if not method or "id" not in msg:
        return None
    params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

    def ok(result: dict[str, Any]) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": rid, "result": result}

    def err(code: int, message: str) -> dict[str, Any]:
        return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}

    if method == "initialize":
        asked = params.get("protocolVersion")
        info = params.get("clientInfo")
        if client is not None and isinstance(info, dict):
            client["name"] = str(info.get("name") or "")
        return ok({
            "protocolVersion": asked if asked in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[-1],
            "capabilities": {"tools": {}},
            "serverInfo": {"name": "repo-index", "version": __version__},
        })
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        name = params.get("name")
        if name not in [t["name"] for t in TOOLS]:
            return err(-32602, f"unknown tool: {name}")
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
        try:
            return ok({"content": [{"type": "text", "text": _call(root, name, args, (client or {}).get("name", ""), (client or {}).get("session", ""))}], "isError": False})
        except Exception as exc:  # noqa: BLE001 - tool errors go to the model, the server keeps running
            text = f"{type(exc).__name__}: {exc}"
            return ok({"content": [{"type": "text", "text": text}], "isError": True})
    return err(-32601, f"method not found: {method}")


def serve(root: Path, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    # MCP client name (the agent label in statistics) and the "already sent" session of this connection
    client: dict[str, str] = {"session": f"mcp-{uuid.uuid4().hex}"}
    for line in iter(stdin.readline, b""):
        if not line.strip():
            continue
        try:
            msg = json.loads(line.decode("utf-8-sig"))
        except (ValueError, RecursionError):
            reply: Any = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle(root, msg, client)  # an array (batch) is not an object: one -32600
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False).encode("utf-8", "replace") + b"\n")
            stdout.flush()
    return 0
