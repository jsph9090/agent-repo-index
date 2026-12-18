"""Level-3 A/B benchmark runner: runs a headless agent CLI with repo-index ON vs OFF.

Each task runs twice in isolated throwaway workspaces cloned from the task's repo/commit:
  - off: repo-index uninstalled and no .repo-index/ directory
  - on:  repo-index index built + MCP server and fail-open hooks installed

Usage:
  python bench/run.py bench/tasks.example.yaml --dry-run
  python bench/run.py tasks.yaml --client claude --agent-cmd 'claude -p "{goal}" --output-format json'
  python bench/run.py tasks.yaml --client gemini --agent-cmd 'gemini -p "{goal}" --output-format json'
"""
from __future__ import annotations

import argparse
import contextlib
import json
import os
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT / "src") not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT / "src"))

from repo_index import engine, install, stats  # noqa: E402

DEFAULT_TEMPLATES = {
    "claude": 'claude -p "{goal}" --output-format json',
    "gemini": 'gemini -p "{goal}" --output-format json',
}


def load_tasks(path: Path) -> list[dict[str, Any]]:
    """Load and validate a benchmark tasks YAML file."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    items = raw.get("tasks") if isinstance(raw, dict) else raw
    if not isinstance(items, list) or not items:
        raise ValueError(f"expected non-empty 'tasks' list in {path}")
    tasks: list[dict[str, Any]] = []
    for idx, item in enumerate(items, 1):
        if not isinstance(item, dict):
            raise ValueError(f"task #{idx} must be a mapping")
        goal = str(item.get("goal") or "").strip()
        repo = str(item.get("repo") or "").strip()
        success_cmd = str(item.get("success_cmd") or item.get("verify") or "").strip()
        if not goal or not repo or not success_cmd:
            raise ValueError(f"task #{idx} requires 'goal', 'repo', and 'success_cmd'")
        task_id = str(item.get("id") or f"task-{idx}")
        tasks.append({
            "id": task_id,
            "goal": goal,
            "repo": repo,
            "commit": str(item["commit"]).strip() if item.get("commit") else "HEAD",
            "success_cmd": success_cmd,
            "timeout": int(item.get("timeout") or 300),
        })
    return tasks


def render_command(template: str, variables: dict[str, str], *, resolve_bin: bool = True) -> tuple[list[str], bool]:
    """Tokenize an agent CLI template and substitute placeholders safely without shell expansion."""
    tokens = shlex.split(template, posix=os.name != "nt")
    stripped_tokens: list[str] = []
    for tok in tokens:
        if len(tok) >= 2 and tok[0] == tok[-1] and tok[0] in ('"', "'"):
            tok = tok[1:-1]
        stripped_tokens.append(tok)
    if not stripped_tokens:
        raise ValueError("agent command template is empty")
    resolved = shutil.which(stripped_tokens[0])
    exe = resolved or stripped_tokens[0]
    is_batch = Path(exe).suffix.lower() in (".cmd", ".bat")
    if resolve_bin and resolved:
        stripped_tokens[0] = resolved

    argv: list[str] = []
    used_goal = False
    for tok in stripped_tokens:
        has_goal = "{goal}" in tok or "{prompt}" in tok
        if is_batch and has_goal:
            continue
        if has_goal:
            used_goal = True
        for key, val in variables.items():
            tok = tok.replace(f"{{{key}}}", val)
        argv.append(tok)
    return argv, used_goal


def _json_objects(text: str) -> list[dict[str, Any]]:
    stripped = text.strip()
    if not stripped:
        return []
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return [parsed]
        if isinstance(parsed, list):
            return [x for x in parsed if isinstance(x, dict)]
    except ValueError:
        pass
    objs: list[dict[str, Any]] = []
    for line in stripped.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            obj = json.loads(line)
            if isinstance(obj, dict):
                objs.append(obj)
        except ValueError:
            continue
    return objs


def _int_or_none(val: Any) -> int | None:
    if isinstance(val, bool) or val is None:
        return None
    if isinstance(val, (int, float)):
        return int(val)
    return None


def extract_tokens(stdout: str) -> dict[str, int | None]:
    """Extract token counts from Claude, Gemini, or generic JSON stdout; None when unreported."""
    inp = out = tot = None
    for obj in _json_objects(stdout):
        usage = obj.get("usage")
        if isinstance(usage, dict):
            u_in = _int_or_none(usage.get("input_tokens"))
            if u_in is None:
                u_in = _int_or_none(usage.get("prompt_tokens"))
            u_out = _int_or_none(usage.get("output_tokens"))
            if u_out is None:
                u_out = _int_or_none(usage.get("completion_tokens"))
            cache_c = _int_or_none(usage.get("cache_creation_input_tokens")) or 0
            cache_r = _int_or_none(usage.get("cache_read_input_tokens")) or 0
            u_tot = _int_or_none(usage.get("total_tokens"))
            if u_in is not None or u_out is not None or u_tot is not None:
                inp = (u_in or 0) + cache_c + cache_r if u_in is not None else None
                out = u_out
                tot = u_tot if u_tot is not None else ((inp or 0) + (out or 0))
                continue

        stats_obj = obj.get("stats")
        if isinstance(stats_obj, dict) and isinstance(stats_obj.get("models"), dict):
            g_in = g_out = g_tot = 0
            saw = False
            for m in stats_obj["models"].values():
                if isinstance(m, dict) and isinstance(m.get("tokens"), dict):
                    t = m["tokens"]
                    mi = _int_or_none(t.get("input")) or _int_or_none(t.get("prompt"))
                    mo = _int_or_none(t.get("candidates")) or _int_or_none(t.get("output"))
                    mt = _int_or_none(t.get("total"))
                    if mi is not None or mo is not None or mt is not None:
                        saw = True
                        g_in += mi or 0
                        g_out += mo or 0
                        g_tot += mt if mt is not None else ((mi or 0) + (mo or 0))
            if saw:
                inp, out, tot = g_in, g_out, g_tot
                continue

        um = obj.get("usageMetadata")
        if isinstance(um, dict):
            mi = _int_or_none(um.get("promptTokenCount"))
            mo = _int_or_none(um.get("candidatesTokenCount"))
            mt = _int_or_none(um.get("totalTokenCount"))
            if mi is not None or mo is not None or mt is not None:
                inp, out = mi, mo
                tot = mt if mt is not None else ((mi or 0) + (mo or 0))
                continue

        t_in = _int_or_none(obj.get("input_tokens"))
        t_out = _int_or_none(obj.get("output_tokens"))
        t_tot = _int_or_none(obj.get("total_tokens")) or _int_or_none(obj.get("tokens"))
        if t_in is not None or t_out is not None or t_tot is not None:
            inp, out = t_in, t_out
            tot = t_tot if t_tot is not None else ((t_in or 0) + (t_out or 0))

    return {"input": inp, "output": out, "total": tot}


def extract_files_read(stdout: str, workdir: Path, *, stats_file: Path | None = None) -> tuple[int | None, int, int]:
    """Return (distinct_files_read_or_None, finds, blocks) from observe log and/or agent JSON."""
    finds = blocks = 0
    observed_files: set[str] = set()
    saw_observe = False
    log_path = stats_file if stats_file is not None else (workdir / stats.STATS_REL)
    if log_path.is_file():
        for ev in stats.load_events(workdir, log_path=log_path):
            kind = ev.get("ev")
            if kind == "find":
                finds += 1
            elif kind == "block":
                blocks += 1
            elif kind == "use" and ev.get("tool") == "read":
                saw_observe = True
                for p in ev.get("paths") or []:
                    if isinstance(p, str):
                        observed_files.add(p)
    if saw_observe:
        return len(observed_files), finds, blocks

    for obj in _json_objects(stdout):
        fr = obj.get("files_read")
        if isinstance(fr, list):
            return len(set(str(x) for x in fr)), finds, blocks
        if isinstance(fr, int) and not isinstance(fr, bool):
            return fr, finds, blocks
    return None, finds, blocks


def prepare_workspace(repo_spec: str, commit: str, dest: Path, base_dir: Path) -> None:
    """Create a clean copy/clone of `repo_spec` at `commit` inside `dest`."""
    if commit and commit != "HEAD" and commit.startswith("-"):
        raise ValueError(f"invalid git ref: {commit!r}")
    candidate = (base_dir / repo_spec).resolve() if not Path(repo_spec).is_absolute() else Path(repo_spec)
    if candidate.is_dir():
        if (candidate / ".git").exists():
            subprocess.run(["git", "clone", "--quiet", "--", str(candidate), str(dest)],
                           check=True, capture_output=True, text=True)
            if commit and commit != "HEAD":
                subprocess.run(["git", "-C", str(dest), "checkout", "--quiet", "--end-of-options", commit],
                               check=True, capture_output=True, text=True)
        else:
            shutil.copytree(
                candidate,
                dest,
                dirs_exist_ok=True,
                ignore=shutil.ignore_patterns(".git", ".repo-index", "__pycache__", ".venv"),
            )
    else:
        subprocess.run(["git", "clone", "--quiet", "--", repo_spec, str(dest)],
                       check=True, capture_output=True, text=True)
        if commit and commit != "HEAD":
            subprocess.run(["git", "-C", str(dest), "checkout", "--quiet", "--end-of-options", commit],
                           check=True, capture_output=True, text=True)


def _kill_process_tree(proc: subprocess.Popen[str]) -> None:
    if os.name == "nt":
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                capture_output=True,
                timeout=10,
            )
    else:
        with contextlib.suppress(OSError):
            os.killpg(proc.pid, signal.SIGKILL)
    with contextlib.suppress(OSError):
        proc.kill()


def _run_subprocess(cmd: list[str] | str, *, cwd: Path, input_text: str | None = None,
                    timeout: int, env: dict[str, str], shell: bool = False) -> tuple[int, str, str, bool]:
    kwargs: dict[str, Any] = {
        "cwd": str(cwd),
        "stdin": subprocess.PIPE if input_text is not None else subprocess.DEVNULL,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "env": env,
        "shell": shell,
    }
    if os.name == "nt":
        kwargs["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    proc = subprocess.Popen(cmd, **kwargs)
    try:
        stdout, stderr = proc.communicate(input=input_text, timeout=timeout)
        return proc.returncode, stdout, stderr, False
    except subprocess.TimeoutExpired as exc:
        _kill_process_tree(proc)
        try:
            stdout, stderr = proc.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    with contextlib.suppress(OSError):
                        stream.close()
            with contextlib.suppress(subprocess.TimeoutExpired):
                proc.wait(timeout=5)
            stdout = exc.stdout.decode("utf-8", "replace") if isinstance(exc.stdout, bytes) else (exc.stdout or "")
            stderr = exc.stderr.decode("utf-8", "replace") if isinstance(exc.stderr, bytes) else (exc.stderr or "")
        return -1, stdout or "", stderr or "", True


def run_arm(task: dict[str, Any], arm: str, *, agent_cmd: str, client: str, base_dir: Path,
            dry_run: bool = False, home: Path | None = None) -> dict[str, Any]:
    """Execute one arm ('on' or 'off') of a benchmark task in a fresh temp workspace."""
    if arm not in ("on", "off"):
        raise ValueError(f"arm must be 'on' or 'off', got {arm!r}")

    with tempfile.TemporaryDirectory(prefix=f"bench-{task['id']}-{arm}-", ignore_cleanup_errors=True) as tmp:
        workdir = Path(tmp) / "repo"
        if dry_run:
            argv, used_goal = render_command(
                agent_cmd,
                {"goal": task["goal"], "prompt": task["goal"], "repo": str(workdir),
                 "workdir": str(workdir), "mode": arm},
                resolve_bin=False,
            )
            return {
                "arm": arm,
                "dry_run": True,
                "command": argv,
                "stdin_goal": not used_goal,
                "success": None,
                "wall_s": None,
                "tokens": {"input": None, "output": None, "total": None},
                "files_read": None,
                "finds": 0,
                "blocks": 0,
            }

        prepare_workspace(task["repo"], task["commit"], workdir, base_dir)
        env = dict(os.environ)
        env["REPO_INDEX_ROOT"] = str(workdir)
        off_stats_file: Path | None = None
        if arm == "on":
            env.pop(stats.STATS_FILE_ENV, None)
            engine.refresh(workdir, full=True)
            install.install(workdir, client=client, scope="project", no_hooks=False, dry_run=False, home=home)
        else:
            install.uninstall(workdir, client=client, scope="project", dry_run=False, home=home)
            shutil.rmtree(workdir / ".repo-index", ignore_errors=True)
            install.install_observe_hook(workdir, client=client, scope="project", dry_run=False, home=home)
            off_stats_file = Path(tmp) / "off-observe" / "stats.jsonl"
            env[stats.STATS_FILE_ENV] = str(off_stats_file)

        argv, used_goal = render_command(
            agent_cmd,
            {"goal": task["goal"], "prompt": task["goal"], "repo": str(workdir),
             "workdir": str(workdir), "mode": arm},
            resolve_bin=True,
        )
        t0 = time.monotonic()
        agent_rc, stdout, _stderr, timed_out = _run_subprocess(
            argv,
            cwd=workdir,
            input_text=None if used_goal else task["goal"],
            timeout=task["timeout"],
            env=env,
            shell=False,
        )
        wall_s = round(time.monotonic() - t0, 3)

        verify_rc, _vout, _verr, _vto = _run_subprocess(
            task["success_cmd"],
            cwd=workdir,
            input_text=None,
            timeout=task["timeout"],
            env=env,
            shell=True,
        )
        tokens = extract_tokens(stdout)
        files_read, finds, blocks = extract_files_read(stdout, workdir, stats_file=off_stats_file)
        return {
            "arm": arm,
            "dry_run": False,
            "agent_rc": agent_rc,
            "timed_out": timed_out,
            "verify_rc": verify_rc,
            "success": (not timed_out) and verify_rc == 0,
            "wall_s": wall_s,
            "tokens": tokens,
            "files_read": files_read,
            "finds": finds,
            "blocks": blocks,
        }


def run_benchmark(tasks_path: Path, *, agent_cmd: str, client: str = "claude", dry_run: bool = False,
                  out_md: Path | None = None, out_json: Path | None = None,
                  home: Path | None = None) -> dict[str, Any]:
    """Run A/B benchmark for all tasks in `tasks_path`."""
    tasks = load_tasks(tasks_path)
    base_dir = tasks_path.resolve().parent
    results: list[dict[str, Any]] = []
    for task in tasks:
        off_res = run_arm(task, "off", agent_cmd=agent_cmd, client=client, base_dir=base_dir,
                          dry_run=dry_run, home=home)
        on_res = run_arm(task, "on", agent_cmd=agent_cmd, client=client, base_dir=base_dir,
                         dry_run=dry_run, home=home)
        results.append({"id": task["id"], "goal": task["goal"], "off": off_res, "on": on_res})

    report = {
        "client": client,
        "agent_cmd": agent_cmd,
        "dry_run": dry_run,
        "tasks": results,
        "summary": _summarize(results),
    }
    report["markdown"] = format_table(report)
    if out_md is not None:
        out_md.parent.mkdir(parents=True, exist_ok=True)
        out_md.write_text(report["markdown"] + "\n", encoding="utf-8")
    if out_json is not None:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return report


def _summarize(results: list[dict[str, Any]]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for arm in ("off", "on"):
        arms = [r[arm] for r in results]
        passed = sum(1 for a in arms if a.get("success") is True)
        ran = sum(1 for a in arms if a.get("success") is not None)
        walls = [a["wall_s"] for a in arms if isinstance(a.get("wall_s"), (int, float))]
        toks = [a["tokens"]["total"] for a in arms if a.get("tokens", {}).get("total") is not None]
        reads = [a["files_read"] for a in arms if a.get("files_read") is not None]
        out[arm] = {
            "passed": passed,
            "total": ran,
            "wall_s_total": round(sum(walls), 3) if walls else None,
            "tokens_total": sum(toks) if toks else None,
            "files_read_total": sum(reads) if reads else None,
        }
    return out


def _fmt_num(val: Any, suffix: str = "") -> str:
    return "n/a" if val is None else f"{val}{suffix}"


def _fmt_ok(val: bool | None) -> str:
    if val is None:
        return "dry-run"
    return "PASS" if val else "FAIL"


def format_table(report: dict[str, Any]) -> str:
    """Format A/B results as a Markdown comparison table."""
    if report.get("dry_run"):
        lines = [f"# Dry-run plan (client={report['client']})", ""]
        for row in report["tasks"]:
            lines.append(f"- **{row['id']}**: {row['goal']}")
            lines.append(f"  - off: `{' '.join(row['off']['command'])}`")
            lines.append(f"  - on:  `{' '.join(row['on']['command'])}`")
        return "\n".join(lines)

    lines = [
        "| Task | Off OK | On OK | Off Time | On Time | Off Tokens | On Tokens | Off Files | On Files | On Finds/Blocks |",
        "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in report["tasks"]:
        off, on = row["off"], row["on"]
        lines.append(
            f"| {row['id']} | {_fmt_ok(off['success'])} | {_fmt_ok(on['success'])} | "
            f"{_fmt_num(off['wall_s'], 's')} | {_fmt_num(on['wall_s'], 's')} | "
            f"{_fmt_num(off['tokens']['total'])} | {_fmt_num(on['tokens']['total'])} | "
            f"{_fmt_num(off['files_read'])} | {_fmt_num(on['files_read'])} | "
            f"{on['finds']}/{on['blocks']} |"
        )
    s_off, s_on = report["summary"]["off"], report["summary"]["on"]
    lines.append(
        f"| **Total** | {s_off['passed']}/{s_off['total']} | {s_on['passed']}/{s_on['total']} | "
        f"{_fmt_num(s_off['wall_s_total'], 's')} | {_fmt_num(s_on['wall_s_total'], 's')} | "
        f"{_fmt_num(s_off['tokens_total'])} | {_fmt_num(s_on['tokens_total'])} | "
        f"{_fmt_num(s_off['files_read_total'])} | {_fmt_num(s_on['files_read_total'])} | - |"
    )
    return "\n".join(lines)


def _parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="Level-3 A/B benchmark runner (repo-index ON vs OFF).")
    ap.add_argument("tasks", type=Path, help="YAML file listing benchmark tasks")
    ap.add_argument("--client", choices=install.CLIENTS, default="claude",
                    help="client config to install in the ON arm (default: claude)")
    ap.add_argument("--agent-cmd", help="headless agent CLI template, e.g. 'claude -p \"{goal}\" --output-format json'")
    ap.add_argument("--dry-run", action="store_true", help="print the planned ON/OFF commands without running any agent")
    ap.add_argument("--out", type=Path, help="write Markdown comparison table to this path")
    ap.add_argument("--json", type=Path, help="write full JSON results to this path")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = _parser().parse_args(argv)
    agent_cmd = args.agent_cmd
    if not agent_cmd:
        if not args.dry_run:
            raise SystemExit("--agent-cmd is required unless --dry-run is set")
        agent_cmd = DEFAULT_TEMPLATES.get(args.client, 'agent -p "{goal}"')
    report = run_benchmark(
        args.tasks,
        agent_cmd=agent_cmd,
        client=args.client,
        dry_run=args.dry_run,
        out_md=args.out,
        out_json=args.json,
    )
    print(report["markdown"])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
