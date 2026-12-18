# agent-repo-index

A local repository index for AI coding agents. It gives an agent lean, correct context: search first, get
`path:line` anchors, read only those lines. By default: no model calls, no network, no service to run (the one
exception is the [opt-in decision backend](#decision-layer-opt-in)). One Python CLI plus an
MCP server; the per-agent adapters are thin configuration files.

**Why:** agents that open whole files fill their context with text they do not need, and guessing at file names
misses the right place. An index answers "where is it?" in a few hundred tokens.

## Install

Python 3.10+. Install the CLI so that `repo-index` is on `PATH` (every adapter below calls it):

```sh
pipx install git+https://github.com/jsph9090/agent-repo-index
# or
uv tool install git+https://github.com/jsph9090/agent-repo-index
# or, inside a virtual environment
pip install git+https://github.com/jsph9090/agent-repo-index
```

Then wire MCP server config and fail-open hooks into detected AI coding clients (`claude`, `gemini`, `antigravity`,
`cursor`, `codex`, `cline`, `opencode`):

```sh
repo-index install --dry-run            # preview diff without writing files
repo-index install                      # auto-detect clients (project scope; merges JSON/TOML, writes .bak)
repo-index install --client cursor --scope user --no-hooks
repo-index uninstall                    # remove only repo-index entries
```

## Quickstart

```sh
cd your-project
repo-index init                  # optional: writes .repo-index.yaml
repo-index build
repo-index find parse config     # path:line snippets
repo-index status
repo-index install-git-hooks     # optional: refresh after merge, checkout, rebase
```

The index lives in `.repo-index/`, which ignores itself in git. `find` refreshes changed files before searching.

Other commands: `refresh [--quiet] [--if-built]`, `eval [cases.yaml]` (recall, precision and MRR), `mcp`,
`read-guard --format claude|generic|antigravity|exit-code`, `observe`, `stats` (see [Stats](#stats)). All accept `--root`; `REPO_INDEX_ROOT` does the same.

## Context budget

Snippets tell an agent where to look; a budget tells the index how much to hand over.

```sh
repo-index find parse config --budget-kb 8                      # whole code blocks, at most 8 KB
repo-index find --goal "fix parse_config in loader.py" --budget-kb 8
repo-index find parse config --budget-kb 8 --session task-42    # do not repeat what task-42 already got
repo-index outline src/loader.py                                # symbols / headings with line ranges
```

- **`--budget-kb N`** packs the ranked files into N KB (0.5 to 256): functions, methods, class headers and document
  sections are kept whole, one block per file first, then more matching blocks, then neighbouring blocks. A file
  whose block does not fit is listed as a signature outline. The output ends with the ranges that were cut.
- **`--goal`** describes the task: files it names (by path, name or stem) and identifiers it spells (`snake_case`,
  `camelCase`, backticked) rank higher. It can replace the query.
- **`--session ID`** replaces a block already returned to that id with a one-line `path:start-end` reference. A block
  whose content or line numbers changed is sent again. The MCP server does this per connection without being asked,
  so after a context reset read the referenced range, or reconnect. State is in `.repo-index/sessions/`: hashes, paths
  and line numbers only, dropped after 6 idle hours, at most 50 sessions of 2000 blocks each.
- **MCP:** `find` takes `goal` and `budget_kb`; the `outline` tool takes `file`. The read guard suggests `outline`.

Packed text is read from the files through the same secret filter as the index.

Share of the expected files whose content is in the output (history replay, 60 commits per repository; 18 fixed goals
on this one), against the plain snippet listing of v0.2 cut at the same size:

| corpus | 4 KB | 8 KB | 16 KB |
| --- | --- | --- | --- |
| this repository `e52cfe9` | 0.667 to 0.806 | 0.833 to 0.889 | 0.861 to 0.917 |
| pallets/click `656c391` | 0.352 to 0.540 | 0.509 to 0.615 | 0.575 to 0.623 |
| encode/httpx `e347fb5` | 0.346 to 0.561 | 0.521 to 0.662 | 0.577 to 0.671 |

Packed output uses the whole budget (about 16 KB at 16 KB); the snippet listing stops at its 8 files (8.6 to 10.7 KB
on average), and packing looks at 12, so part of the gain at 16 KB is simply more text and more files. Goal boosts
changed recall by -0.010 to +0.032 against packing without them. Reproduce with `python eval/budget.py <repo>`.

## Ranking

`find` fuses two full-text rankings, then applies rules that need no model:

- **Code-aware rerank:** `parse config` also finds `parseConfig` and `parse_config`; a file that defines a matching
  name beats one that only uses it.
- **Git priors:** files that changed together with the top hits, often and recently edited files, and the test (or
  source) partner of a top hit are boosted. A hit added or raised this way says `via co-change` or `via paired-test`.
- **Stale warning:** a hit marked `STALE` changed after it was indexed; read the file itself.

### Measuring it on your repository

```yaml
# .repo-index-eval.yaml
cases:
  - {goal: "read guard misses a shell command", expect: [src/guard.py, tests/test_guard.py]}
```

`repo-index eval` prints recall@k, precision@k (`--k`, default 3 5 10) and MRR. `python eval/replay.py <repo>` in this
source tree replays past commits (goal = commit subject, expected = modified files, index and history = the parent
commit) and prints one row per rule.

Recall@10, v0.1 to v0.2 (60 replayed commits per public repository; 18 fixed goals on this one):

| corpus | v0.1 | v0.2 |
| --- | --- | --- |
| pallets/click `656c391` | 0.533 | 0.604 |
| spf13/cobra `27be414` | 0.856 | 0.881 |
| encode/httpx `e347fb5` | 0.548 | 0.618 |
| expressjs/express `43fca52d` | 0.843 | 0.843 |
| this repository `e52cfe9` | 0.889 | 0.889 |

Commit subjects are short and the samples small, and the default weights were tuned on the listed repositories, so
these numbers are not a clean held-out benchmark: read them as a direction, and measure your own repository.

## Decision layer (opt-in)

Two decisions can use more than the built-in ranking: which candidate files to hand over, and which worker (agent and
model) gets a task. Nothing here runs unless you call it.

### Backends

- **`local`** (default): offline and deterministic. For rerank it is the current ranking; for worker selection it is
  the scoring described below.
- **`jev`**: the external [TypeSafe](https://api.typesafe.ai) System One API (`jev-latest`). It is used only when all
  three hold: the call asks for it (`--rerank jev`, `--backend jev`, or the MCP parameter), the repository config has
  `decision.jev_enabled: true`, and `TYPESAFE_API_KEY` is in the environment. One request, no retries,
  `decision.jev_timeout_s` (5 s). On any failure you get the local result, a warning and a logged reason.

**Privacy: what `jev` sends.**

- Rerank: the goal (or the query when there is no goal), each candidate's path (at most 50) and up to 300 characters
  of its matching snippets.
- Worker selection: the task kind, the goal if you pass one, and for each eligible candidate its agent, model, cost
  tier and `use` / `avoid` text. Outcome history and denylisted candidates are not sent.

Text passes the credential and personal-data filter first, and a recognised live token stops the request. That filter
is pattern-based: do not enable `jev` for content that must not leave the machine. A config file cannot change the
endpoint, but it can set `jev_enabled`, so check `.repo-index.yaml` in a repository you did not write if your key is
in the environment.

### Context rerank

```sh
repo-index find --goal "fix parse_config in loader.py" --rerank jev --budget-kb 8
```

One yes/no question per candidate file, batched in one request. Files below `decision.jev_threshold` (0.5) are dropped
and the rest ordered by probability, before packing. If none passes, the local ranking is shown.

### Worker selection (experimental)

```yaml
# candidates.yaml
candidates:
  - {agent: claude, model: large-model, cost: high, use: cross-module refactors, avoid: typo fixes}
  - {agent: claude, model: small-model, cost: low, use: small fixes and tests}
```

Optional per candidate: `kinds: [docs/*]` (only these kinds) and `prior: 0.6`. `cost` is `low`, `medium`, `high` or a
number.

```sh
repo-index outcome record --task 123 --agent claude --model small-model --kind core/bugfix --verdict approve
repo-index choose-worker --kind core/bugfix --candidates candidates.yaml --explain
```

- **Verdicts only:** `approve`, `request_changes`, `fail`, `timeout`, from a reviewer or coordinator. Do not record a
  worker's own "done". Only `approve` counts as a success.
- **Score:** mean of a Beta posterior per (model, kind): `prior_strength` (6) pseudo-observations at `prior_mean`
  (0.5), plus verdicts that lose half their weight every `half_life_days` (30); minus `cost_weight` (0.1) times the
  relative cost. Ties go to the cheaper candidate, then file order.
- **Denylist:** `decision.denylist: [some-model*]` (model, agent or agent/model globs) is checked before any backend
  sees the candidates and again on the final choice.
- **`jev`** adds `jev_weight` x confidence to the candidate it picks.
- **Similar tasks:** with `store_goal_keywords: true`, `outcome record --goal "..."` keeps up to 12 goal words, and
  `choose-worker --goal` averages the posterior with one over the `knn_neighbors` most similar past tasks.
- **MCP:** `choose_worker` (read-only; the candidates file must be inside the repository) and `record_outcome`.

### Logs

`.repo-index/outcomes.jsonl` holds a time, a hashed task id (short, so not a protection for guessable ids), agent,
model, kind, verdict and optional counts. It holds no task text; goal keywords only if you turn
`store_goal_keywords` on. `.repo-index/decisions.jsonl` holds backend, latency, error, fallback reason, chosen item and
confidence (`REPO_INDEX_STATS=0` turns it off). Neither file is sent anywhere. `repo-index stats` shows calls,
fallback rate, average latency and approve rate by model.

### Evidence

In one small internal evaluation (one repository, few tasks), model re-ranking gave a modest gain: fewer files at
similar recall. Better retrieval mattered more than the ranker. Worker selection is experimental: no benefit to
outcomes has been shown.

## Stats

Does searching first beat not using the tool? `repo-index stats [--since 7d|30d|all] [--by day|agent|tool] [--json]`
(also the read-only `stats` MCP tool) answers from a local log. Example output (illustrative numbers):

```text
repo-index stats (since 7d)
find calls:                42
read-guard blocks:         5 (212.4 KB not read whole)
returned vs full files:    96.3 KB vs 1480.7 KB
est. tokens avoided:       408627
hit-used rate:             38.5% (97/252 returned files)
miss rate:                 18.2% (22/121 opened files)
reads after a block:       9 ranged, 1 whole-file
follow-up searches / task: 1.6
top missed files:
  4x src/settings.py
Caveat: estimated savings assume the agent would otherwise have read the whole files, so they overstate the real savings.
```

**Level 1, estimated savings** (every agent): each `find` (CLI and MCP) records the snippet bytes returned and the
total size of the files holding the hits; each read-guard block records the size of the blocked file. Estimated
tokens avoided = (full - returned + blocked) bytes / `stats.bytes_per_token`.

**Level 2, were the results used** (agents with post-tool hooks): `repo-index observe` reads the hook payload on stdin
and records which files were then read, edited or searched. Activity counts for a `find` made in the previous
`stats.window_minutes`.

- hit-used rate: returned files that were later opened or edited (only for searches whose session a hook observed)
- miss rate: files opened or edited after a search that no search in the window had returned
- reads after a block: ranged against whole-file (a repeated blocked attempt counts as whole-file)
- follow-up searches per task: further `find`, grep and glob calls in one task (searches less than a window apart)

The linking is a heuristic: hooks do not say which `find` a read came from, and parallel sessions in one repository
can be attributed to each other when a `find` was not seen by a hook.

**Setup:** the Claude Code plugin and the Gemini CLI extension wire the observer in; for Antigravity it is the
`PostToolUse` entry in [`hooks.json`](adapters/antigravity/.agents/hooks.json). Any other harness can pipe
`{"tool_name", "tool_input", "cwd", "session_id"}` to `repo-index observe` after a tool call. Agents without hooks
(Codex, Cursor and others through MCP or the CLI) get level 1 only, without block counts. The observer always exits 0
and prints `{}`; it adds little beyond Python's own start-up time, which every hook call pays. It records only in
repositories that already have a `.repo-index/` folder.

**Privacy:** the log is `.repo-index/stats.jsonl` inside your repository (git-ignored, capped at `stats.max_kb` with one
rotated backup). It holds repository-relative paths, byte sizes, counts, timestamps, tool and agent names and a short
hash of the session id. It never holds file content or query text (only the query's length and word count), and
nothing is sent over the network. `stats.enabled: false` in `.repo-index.yaml` or `REPO_INDEX_STATS=0` turns recording
off; delete the file to erase the history.

## Benchmark

The Level-3 A/B benchmark kit in [`bench/`](bench/README.md) compares task success, wall time, reported tokens and
files read with `repo-index` OFF vs ON for any headless agent CLI (`claude -p`, `gemini -p`, or a custom template).

> **Cost warning:** each task runs a real agent twice and spends API quota/tokens. Preview with `--dry-run` first.

```sh
python bench/run.py bench/tasks.example.yaml --dry-run
python bench/run.py tasks.yaml --client claude --agent-cmd 'claude -p "{goal}" --output-format json'
```

See [`bench/README.md`](bench/README.md) for the task file format, `gemini -p` examples and isolation caveats.

## Agent setup

### Claude Code

```text
/plugin marketplace add jsph9090/agent-repo-index
/plugin install repo-index@agent-repo-index
```

The plugin adds the `find-first` skill, a read guard before `Read`/`Bash`/`PowerShell`, an index refresh at session
start (only when an index exists) and the MCP server.
Docs: [manifest](https://code.claude.com/docs/en/plugins/manifest-reference),
[marketplace](https://code.claude.com/docs/en/plugins/marketplace-reference),
[hooks](https://code.claude.com/docs/en/hooks).

### Gemini CLI

```sh
gemini extensions install https://github.com/jsph9090/agent-repo-index
```

Adds the MCP server, `GEMINI.md` context, a `BeforeTool` read guard and a session-start refresh.
Docs: [extensions](https://geminicli.com/docs/extensions/reference/),
[hooks](https://github.com/google-gemini/gemini-cli/blob/main/docs/hooks/reference.md).

### Google Antigravity

Copy [`adapters/antigravity/.agents`](adapters/antigravity/.agents) into your project (merge with existing files)
and set the project path in `mcp_config.json`. For all projects, put the same entries under `~/.gemini/config/`
(`mcp_config.json`, `hooks.json`, `rules/`). Repository-level MCP servers and hooks may stay blocked until you
trust the folder. Docs: [locations](https://antigravity.google/docs/customization-discovery),
[rules](https://antigravity.google/docs/rules), [MCP](https://antigravity.google/docs/mcp),
[hooks](https://antigravity.google/docs/hooks).

### Codex, Cursor, Cline, OpenCode, DeepSeek and others

Append [`adapters/AGENTS.snippet.md`](adapters/AGENTS.snippet.md) to your `AGENTS.md` (or the agent's rules file),
then register the MCP server:

| Agent | Example | Where it goes | Docs |
| --- | --- | --- | --- |
| Codex | [codex.config.toml](adapters/mcp/codex.config.toml) | `~/.codex/config.toml` | [link](https://developers.openai.com/codex/mcp) |
| Cursor | [cursor.mcp.json](adapters/mcp/cursor.mcp.json) | `.cursor/mcp.json` | [link](https://cursor.com/docs/mcp) |
| Cline | [generic.mcp.json](adapters/mcp/generic.mcp.json) | Cline's MCP settings | [link](https://docs.cline.bot/mcp/adding-and-configuring-servers) |
| OpenCode (v2) | [opencode.json](adapters/mcp/opencode.json) | `opencode.json` | [link](https://opencode.ai/docs/mcp-servers) |
| Other MCP clients | [generic.mcp.json](adapters/mcp/generic.mcp.json) | per client | |

- **OpenCode v1** puts servers directly under `mcp`, without the `servers` level.
- **Roo Code:** the extension [has been shut down](https://github.com/RooCodeInc/Roo-Code). Forks that read an
  `mcpServers` JSON can use the generic example.
- **DeepSeek models** need no adapter of their own: use the setup of the agent that runs them. With
  [Claude Code on the DeepSeek API](https://api-docs.deepseek.com/quick_start/agent_integrations/claude_code),
  install the Claude Code plugin above.
- **Harnesses with their own pre-tool hooks** can pipe `{"tool_name", "tool_input", "cwd"}` to
  `repo-index read-guard --format exit-code` (exit 2 and a message on stderr mean "blocked").

## Configuration: `.repo-index.yaml`

Every key is optional. `repo-index init` writes the full default file with comments.

| Key | Default | Meaning |
| --- | --- | --- |
| `respect_gitignore` | `true` | Skip files that git ignores |
| `defaults.ext` / `max_kb` / `weight` | code and docs / `512` / `1.0` | Which files are indexed, size cap, ranking weight |
| `exclude` | backups, vendored, build output | Path globs never indexed |
| `sources` | README, AGENTS, `src`, `docs`, `tests`, rest | Ordered list, first match wins: `path`, `category`, `weight`, `ext`, `max_kb`, `max_age_days`, `max_files`, `include`, `format`, `include_ignored`, `recency`, `family`, `optional` |
| `external_sources` | `[]` | Read-only folders outside the repo |
| `exclude_terms.terms` / `max_line_share` | `[]` / `0.2` | Skip files, or blank lines, that hold these words |
| `redact_patterns` | `[]` | Extra regular expressions to redact |
| `collapse_html_twin` | `true` | Index `page.md` instead of its `page.html` twin |
| `search.chunk_kb` / `snippet_bytes` / `rrf_k` | `4` / `800` / `60` | Chunk size, snippet size, rank fusion constant |
| `rank.identifier_variants` / `definition_boost` | `true` / `0.5` | Identifier spellings; boost for defining files |
| `rank.multi_hit` / `test_penalty` / `legacy_penalty` | `0` / `1.0` / `1.0` | Optional rules, off: they did not help in the measurements |
| `priors.cochange` / `cochange_min` | `0.4` / `2` | Boost for files committed with the top hits |
| `priors.hot` / `hot_half_life_days` | `0.2` / `30` | Boost for recently, often edited files |
| `priors.paired_test` | `0.3` | Surface the test or source partner of a top hit |
| `priors.max_commits` / `max_commit_files` | `500` / `30` | History read (`0` = none); bigger commits are ignored |
| `read_guard.enabled` / `max_whole_read_kb` | `true` / `16` | Block whole-file reads above this size |
| `stats.enabled` / `max_kb` | `true` / `2048` | Local usage log and its size cap |
| `stats.window_minutes` / `bytes_per_token` | `30` / `4` | Linking window; ratio for estimated tokens |
| `decision.*` | off | [Decision layer](#decision-layer-opt-in): `jev_enabled`, `denylist`, scoring weights |

`REPO_INDEX_READ_GUARD=0` turns the guard off for a session.

## Security model

- **The secret filter is pattern-based, not a secret scanner.** Secret-named files are not read, files with a
  recognised live token are not indexed, and values assigned to password, secret, key and token names (and
  `Bearer` values) are redacted. Review what you index before using it on sensitive repositories.
- Known limits: a YAML block scalar (`api_key: |` with the value on the next line) is not redacted; neither is
  `--password value` without `=`. Names such as `pwd` or `token` also redact ordinary code
  (`pwd = os.getcwd()`, `token = next(tokens)`), so search can miss those lines.
- **Links do not widen the index.** Symlinks, junctions and linked directories that resolve outside the repository
  (or outside the external source that holds them) are skipped. A linked folder inside the root is indexed once, under its real
  path when that is listed. `exclude` globs match the path a file was found under, so a junction to a folder that
  discovery does not otherwise list is not covered by them.
- The redaction applies to the index and search results only. It does not stop an agent from reading the file.
- **The read guard is best-effort**, not a security boundary: other programs, scripts, aliases or unusual shell
  syntax can still print a whole file. It allows the call when anything goes wrong.
- `status` (CLI and MCP) returns the absolute path of the repository root, so the model sees it.

## Development

```sh
python -m unittest discover -s tests -v
```

## Roadmap

- measure whether the decision layer improves task outcomes (worker selection is experimental)

## License

[MIT](LICENSE)
