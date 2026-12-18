"""`repo-index` command line (argparse)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any

from repo_index import __version__

if TYPE_CHECKING:
    import argparse

# Other modules are imported where they are used: the `observe` hook has to start fast.

ROOT_ENV = "REPO_INDEX_ROOT"


def _parser() -> argparse.ArgumentParser:
    import argparse

    from repo_index import evaluate
    from repo_index.config import CONFIG_NAME

    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--root", default=argparse.SUPPRESS,
                        help=f"repository root (default: ${ROOT_ENV}, else the enclosing git repo / config folder)")
    ap = argparse.ArgumentParser(prog="repo-index", description="Zero-LLM local repository index.", parents=[common])
    ap.add_argument("--version", action="version", version=__version__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, help_: str) -> argparse.ArgumentParser:
        return sub.add_parser(name, help=help_, parents=[common])

    add("init", f"write {CONFIG_NAME}").add_argument("--force", action="store_true")
    add("build", "full rebuild")
    p = add("refresh", "incremental update")
    p.add_argument("--quiet", action="store_true")
    p.add_argument("--if-built", action="store_true", help="do nothing when there is no index yet")
    p = add("find", "search")
    p.add_argument("query", nargs="*")
    p.add_argument("--category")
    p.add_argument("--limit", type=int, help="files (default 8; 12 with --budget-kb)")
    p.add_argument("--json", action="store_true")
    p.add_argument("--no-refresh", action="store_true")
    add("status", "index freshness").add_argument("--json", action="store_true")
    p = add("eval", "recall / precision / MRR on a cases file")
    p.add_argument("cases", nargs="?", help=f"YAML cases file (default: {evaluate.DEFAULT_CASES})")
    p.add_argument("--json", action="store_true")
    p.add_argument("--min-top3", type=float, help="exit 1 when the top-3 percentage is lower")
    p.add_argument("--k", type=int, action="append", help="cut-off for recall/precision (repeatable; 3 5 10)")
    add("install-git-hooks", "refresh after merge / checkout / rebase")
    p = add("read-guard", "pre-tool hook: block whole-file reads of large text files (JSON on stdin)")
    p.add_argument("--format", choices=("claude", "generic", "antigravity", "exit-code"), default="claude")
    add("observe", "post-tool hook: record which files the agent used (JSON on stdin)")
    p = add("stats", "estimated savings and use of search results, from the local log")
    p.add_argument("--since", default="all", help="<days>d or all (e.g. 7d, 30d)")
    p.add_argument("--by", choices=("day", "agent", "tool"))
    p.add_argument("--json", action="store_true")
    add("mcp", "MCP stdio server")

    # --- context budget: extra `find` options and `outline` ---
    find_parser = sub.choices["find"]
    find_parser.add_argument("--goal", help="task at hand: boost the files / identifiers it names (query optional)")
    find_parser.add_argument("--budget-kb", type=float, help="pack whole code blocks into at most this many KB")
    find_parser.add_argument("--session", help="do not repeat what this session id already received")
    add("outline", "symbols / headings of a file with line ranges").add_argument("file")
    find_parser.add_argument("--rerank", choices=("local", "jev"),
                             help="decision backend that filters / reorders the files (jev is opt-in)")
    # --- decision layer ---
    p = add("outcome", "record a reviewer verdict on a worker's task")
    p.add_argument("action", choices=("record",))
    p.add_argument("--task", required=True, help="task id (stored hashed)")
    p.add_argument("--agent", required=True)
    p.add_argument("--model", required=True)
    p.add_argument("--kind", required=True, help="domain/kind, e.g. backend/bugfix")
    p.add_argument("--verdict", required=True, choices=("approve", "request_changes", "fail", "timeout"))
    p.add_argument("--files-opened", type=int)
    p.add_argument("--tokens", type=int)
    p.add_argument("--goal", help="only its keywords are kept, and only with decision.store_goal_keywords")
    p = add("choose-worker", "pick a worker for a task kind from recorded verdicts")
    p.add_argument("--kind", required=True)
    p.add_argument("--candidates", required=True, help="YAML file of agent / model / cost / use / avoid")
    p.add_argument("--goal")
    p.add_argument("--backend", choices=("local", "jev"), default="local")
    p.add_argument("--explain", action="store_true")
    p.add_argument("--json", action="store_true")
    # --- end context budget ---
    # --- install / uninstall ---
    p = add("install", "configure MCP server and fail-open hooks for AI coding clients")
    p.add_argument("--client", choices=("auto", "claude", "gemini", "antigravity", "cursor", "codex", "cline", "opencode"),
                   default="auto")
    p.add_argument("--scope", choices=("project", "user"), default="project")
    p.add_argument("--no-hooks", action="store_true")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    p = add("uninstall", "remove repo-index MCP server and hooks from AI coding clients")
    p.add_argument("--client", choices=("auto", "claude", "gemini", "antigravity", "cursor", "codex", "cline", "opencode"),
                   default="auto")
    p.add_argument("--scope", choices=("project", "user"), default="project")
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--json", action="store_true")
    return ap


def _dump(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=1))


def _run(args: argparse.Namespace) -> int:
    if args.cmd == "observe":
        from repo_index import observe

        return observe.run(getattr(args, "root", None))

    from repo_index import engine, evaluate, guard, hooks, mcp_server, stats
    from repo_index.config import CONFIG_NAME, write_config
    from repo_index.util import data_dir, find_root

    if args.cmd == "read-guard":
        code, out, err = guard.guard_handle(sys.stdin.buffer.read().decode("utf-8", "replace"), args.format)
        sys.stdout.write(out)
        sys.stderr.write(err)
        return code

    explicit = getattr(args, "root", None) or os.environ.get(ROOT_ENV)
    root = Path(explicit).resolve() if explicit else find_root()
    if not root.is_dir():
        raise RuntimeError(f"not a directory: {root}")

    if args.cmd == "init":
        written = write_config(root, force=args.force)
        data_dir(root)
        print(f"{'wrote' if written else 'kept existing'} {(root / CONFIG_NAME).as_posix()}")
    elif args.cmd in ("build", "refresh"):
        if args.cmd == "refresh" and args.if_built and not engine.is_built(root):
            return 0
        res = engine.refresh(root, full=args.cmd == "build")
        if not getattr(args, "quiet", False):
            _dump(res)
        return 1 if res["status"] == "busy" and args.cmd == "build" else 0
    elif args.cmd == "find":
        query = " ".join(args.query)
        res = engine.find_context(root, query, goal=args.goal, budget_kb=args.budget_kb, session=args.session,
                                  category=args.category, limit=args.limit, auto_refresh=not args.no_refresh,
                                  rerank=args.rerank)
        for note in res["warnings"]:
            print(f"repo-index: warning: {note}", file=sys.stderr)
        stats.record_find(root, query or args.goal or "", res["returned"], tool="cli")
        if args.json:
            out = {"engine": res["engine"], "hits": res["hits"]}
            _dump(out if args.budget_kb is None else {**out, "text": res["text"]})
        else:
            print(res["text"])
        return 0 if res["hits"] else 1
    elif args.cmd == "outcome":
        from repo_index import workers

        row = workers.record(root, task=args.task, agent=args.agent, model=args.model, kind=args.kind,
                             verdict=args.verdict, files_opened=args.files_opened, tokens=args.tokens, goal=args.goal)
        print(f"recorded {row['verdict']} for {row['agent']}/{row['model']} on {row['kind']} (task {row['task']})")
    elif args.cmd == "choose-worker":
        from repo_index import workers

        res = workers.choose(root, kind=args.kind, candidates=Path(args.candidates), goal=args.goal,
                             backend=args.backend)
        if res["warning"]:
            print(f"repo-index: warning: {res['warning']}", file=sys.stderr)
        if args.json:
            _dump(res)
        else:
            print(workers.format_choice(res, explain=args.explain))
        return 0 if res["chosen"] else 1
    # --- context budget ---
    elif args.cmd == "outline":
        print(engine.outline(root, args.file))
    # --- end context budget ---
    elif args.cmd == "stats":
        res = stats.report(root, since=args.since, by=args.by)
        if args.json:
            _dump(res)
        else:
            print(stats.format_report(res))
    elif args.cmd == "status":
        res = engine.status(root)
        if args.json:
            _dump(res)
        else:
            print("\n".join(f"{k}: {v}" for k, v in res.items()))
    elif args.cmd == "eval":
        path = Path(args.cases) if args.cases else root / evaluate.DEFAULT_CASES
        ks = tuple(sorted({max(1, min(k, 50)) for k in args.k or (3, 5, 10)}))
        res = evaluate.evaluate(root, evaluate.load_cases(path), ks)
        if args.json:
            _dump(res)
        else:
            for row in res["cases"]:
                print(f"{row['rank'] or 'MISS'}\t{row['q']}")
            print(f"queries={res['queries']} top1={res['top1_pct']}% top3={res['top3_pct']}% engine={res['engine']}")
            print(" ".join(f"{key}={value}" for key, value in res["metrics"].items()))
        return 1 if args.min_top3 is not None and res["top3_pct"] < args.min_top3 else 0
    elif args.cmd == "install-git-hooks":
        res = hooks.install(root)
        for key, items in res.items():
            for item in items:
                print(f"{key}: {item}")
        return 1 if res["skipped"] else 0
    elif args.cmd == "mcp":
        return mcp_server.serve(root)
    # --- install / uninstall ---
    elif args.cmd in ("install", "uninstall"):
        from repo_index import install

        res = (install.install(root, client=args.client, scope=args.scope, no_hooks=args.no_hooks,
                               dry_run=args.dry_run)
               if args.cmd == "install"
               else install.uninstall(root, client=args.client, scope=args.scope, dry_run=args.dry_run))
        if args.json:
            _dump(res)
        else:
            out = install.format_result(res)
            if out:
                print(out)
        return 2 if res.get("errors") else 0
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        reconfigure: Any = getattr(stream, "reconfigure", None)
        if reconfigure:
            reconfigure(encoding="utf-8", errors="replace")
    words = sys.argv[1:] if argv is None else argv
    if words == ["observe"]:  # hook fast path: no argument parser, no search engine
        from repo_index import observe

        return observe.run()
    import re
    import sqlite3

    import yaml

    args = _parser().parse_args(argv)
    try:
        return _run(args)
    except (OSError, ValueError, RuntimeError, sqlite3.Error, yaml.YAMLError, re.error) as exc:
        print(f"repo-index: {exc}", file=sys.stderr)
        return 2
