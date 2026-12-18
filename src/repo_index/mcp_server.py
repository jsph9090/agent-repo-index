"""MCP stdio server (newline-delimited JSON-RPC 2.0) exposing `find`, `status`, `refresh` and `stats`."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any, BinaryIO

from repo_index import __version__, engine, stats

PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")

TOOLS = [
    {
        "name": "find",
        "description": "Search the repository index. Returns file:line snippets; read those line ranges instead "
                       "of whole files.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Keywords or identifiers"},
                "category": {"type": "string", "description": "Only this source category (see status)"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 8},
            },
            "required": ["query"],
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
]


def _call(root: Path, name: str, args: dict[str, Any], agent: str = "") -> str:
    if name == "find":
        query = args.get("query")
        if not isinstance(query, str) or not query.strip():
            raise ValueError("`query` (non-empty string) is required")
        _, hits = engine.find(root, query, category=args.get("category") or None, limit=args.get("limit") or 8)
        stats.record_find(root, query, hits, tool="mcp", agent=agent)
        return engine.format_hits(hits)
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
            return ok({"content": [{"type": "text", "text": _call(root, name, args, (client or {}).get("name", ""))}], "isError": False})
        except Exception as exc:  # noqa: BLE001 - tool errors go to the model, the server keeps running
            text = f"{type(exc).__name__}: {exc}"
            return ok({"content": [{"type": "text", "text": text}], "isError": True})
    return err(-32601, f"method not found: {method}")


def serve(root: Path, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> int:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    client: dict[str, str] = {}  # MCP client name, the agent label in statistics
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
