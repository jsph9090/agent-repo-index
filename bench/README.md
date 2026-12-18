# Level-3 A/B Benchmark

Measure end-to-end agent outcomes with `repo-index` **OFF** vs **ON** (index built, MCP server + fail-open hooks installed).

> **Cost & safety warning**
>
> Running this benchmark invokes a real headless LLM agent CLI **twice per task** (once with `repo-index` uninstalled, once with `repo-index` installed). That spends real API tokens/quota and lets the agent execute commands in a throwaway workspace.
>
> - Always preview first with `--dry-run`.
> - Start with 1-2 small tasks before running a larger suite.
> - Run headless agents that skip interactive permission prompts only inside a sandboxed container or disposable environment.

## Task file format

Tasks live in a YAML file (`tasks:` list):

```yaml
tasks:
  - id: fix-read-guard          # optional label (defaults to task-1, task-2, ...)
    goal: "Fix ..."             # prompt given to the agent
    repo: "/path/to/repo"       # local directory, git repo, or git URL (relative paths resolve from the YAML file)
    commit: "abc1234"           # optional git ref/commit to check out (defaults to HEAD)
    success_cmd: "pytest -q"    # shell command run after the agent exits; exit 0 = PASS
    timeout: 300                # optional timeout in seconds per arm (default: 300)
```

## Running the benchmark

Preview the plan without running any agent:

```sh
python bench/run.py bench/tasks.example.yaml --dry-run
```

### Claude Code (`claude -p`)

```sh
python bench/run.py tasks.yaml \
  --client claude \
  --agent-cmd 'claude -p "{goal}" --output-format json --permission-mode acceptEdits' \
  --out local/bench-claude.md \
  --json local/bench-claude.json
```

### Gemini CLI (`gemini -p`)

```sh
python bench/run.py tasks.yaml \
  --client gemini \
  --agent-cmd 'gemini -p "{goal}" --output-format json' \
  --out local/bench-gemini.md \
  --json local/bench-gemini.json
```

### Template placeholders

- `{goal}` / `{prompt}`: substituted as a single argument (if omitted from `--agent-cmd`, the goal is sent on stdin).
- On Windows, when the agent is an npm `.cmd` / `.bat` shim, the token holding `{goal}` is left out of the command
  line and the goal is sent on stdin. A flag before it stays, which is right for `claude -p` (a switch) but wrong for
  a flag that takes a value: for Gemini use the stdin form, `--agent-cmd 'gemini --output-format json'`.
- `{repo}` / `{workdir}`: path to the isolated temp workspace for that run.
- `{mode}`: `"on"` or `"off"`.

## What is collected

| Metric | Source |
| --- | --- |
| `Off OK` / `On OK` | Exit code of `success_cmd` (`PASS` when `0`) |
| `Time` | Wall-clock seconds of the agent invocation |
| `Tokens` | Parsed from JSON output when the agent reports token usage (`usage`, `stats.models.*.tokens`, `usageMetadata`), else `n/a` |
| `Files` | Distinct files read from `.repo-index/stats.jsonl` (`observe` hook) or `files_read` in agent JSON, else `n/a` |
| `On Finds/Blocks` | `find` and `read-guard` block counts recorded in `.repo-index/stats.jsonl` |

## Context packing in the ON arm

The ON arm's MCP server offers `find` with `budget_kb` and `goal`, and the `outline` tool; blocks already returned on
a connection are not sent again. The runner does not make the agent use them, so by default the result measures what
the agent does on its own.

To measure packing, tell the ON arm only, for example through a wrapper script that receives `{mode}` and, when it is
`on`, appends this to the agent's instructions: "Search with `repo-index` `find`, pass `budget_kb: 8` and the task as
`goal`." (CLI: `repo-index find --goal "..." --budget-kb 8`.) Keep the task `goal` in the YAML the same for both arms,
and report these runs separately from default runs. `On Files` counts file reads, not code delivered by a packed
`find`, so compare tokens and task success as well.

## Caveats

- LLM runs are stochastic: compare across multiple tasks or repeated trials rather than a single run.
- User-level configs (`~/.claude`, `~/.gemini`, etc.) can affect the **OFF** arm if you have `repo-index` installed globally (`--scope user`). Uninstall user-scope config or run with an isolated `HOME` before benchmarking.
- For clients with hooks (`claude`, `gemini`, `antigravity`), the **OFF** arm installs only the passive `observe` post-tool hook (writing its log outside the workspace) so `Off Files` is comparable without creating `.repo-index/` or enabling MCP/read-guard. Other clients show `n/a` unless their JSON output reports `files_read`.
