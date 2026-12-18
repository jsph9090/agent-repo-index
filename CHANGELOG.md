# Changelog

## v0.4.1 - 2026-12-18

- Windows home resolution reads `USERPROFILE` directly, so `install --scope user` behaves the same on every
  platform and the test suite passes on Linux and macOS.

## v0.4.0 - 2026-12-18

- Opt-in decision layer with two backends: `local` (default, offline, deterministic) and `jev` (needs
  `decision.jev_enabled` and `TYPESAFE_API_KEY`; no retries, falls back to local with a warning).
- `find --rerank jev` (MCP `rerank`): filter and reorder candidate files before packing.
- `outcome record` and `choose-worker` (MCP `record_outcome`, `choose_worker`): worker selection from reviewer
  verdicts (decayed Beta posterior per model and kind, cost weight, optional similar-task scoring, denylist,
  `--explain`). Experimental.
- Decision log `.repo-index/decisions.jsonl`; `stats` gains a Decisions section.
- `install` / `uninstall`: the first `.bak` is never overwritten (later backups are timestamped), and a write error
  is reported for its client while the others continue.
- `bench/README.md`: how to pass the goal to npm shims on Windows.

## v0.3.0 - 2026-12-18

- `find --budget-kb N` (MCP `budget_kb`): whole syntactic blocks packed into a byte budget, signature outline when a
  block does not fit, and the cut ranges listed.
- `find --goal "..."` (MCP `goal`): boosts the files and identifiers the task names.
- `find --session ID`, and automatically per MCP connection: blocks already returned become one-line references.
- `outline <file>` command and MCP tool; the read-guard message suggests it.
- `outline`, packing and the stale check only read files that resolve inside the repo or their external source;
  `outline` also honours `exclude` and `exclude_terms` path rules.
- Security: discovery no longer indexes files reached through a Windows junction or a linked directory that leads
  outside the repo or the external source.
- Discovery indexes each real directory once, so link loops inside the root no longer multiply entries.
- `eval/budget.py` measures recall within a budget. Against the v0.2 snippet listing at 4 KB: click 0.352 to 0.540,
  httpx 0.346 to 0.561, this repository 0.667 to 0.806.
- `repo-index install` and `repo-index uninstall`: detect AI coding clients (`claude`, `gemini`, `antigravity`,
  `cursor`, `codex`, `cline`, `opencode`), merge MCP config and fail-open hooks from the repository adapters with
  `.bak` backups, `--scope project|user`, `--no-hooks`, `--dry-run` diff, idempotent updates and clean uninstall.
- Level-3 A/B benchmark kit in `bench/` (`run.py`, `tasks.example.yaml`, `README.md` with cost warning and
  `claude -p` / `gemini -p` examples).
- `observe`: match `repo-index__find` and other common MCP tool namespaces.
- `stats`: serialize log rotation at the size boundary across threads and processes.

## v0.2.1 - 2026-12-18

- Local usage statistics in `.repo-index/stats.jsonl` (no content, no query text, nothing sent; `stats.enabled`
  or `REPO_INDEX_STATS=0` turns it off).
- `repo-index stats` and a read-only `stats` MCP tool: estimated tokens avoided, hit-used and miss rate, reads
  after a read-guard block, follow-up searches.
- `repo-index observe` post-tool hook, wired into the Claude Code plugin, the Gemini CLI extension and the
  Antigravity hooks example.

## v0.2.0 - 2026-12-18

- Code-aware rerank: identifier spellings (`parse config` ~ `parseConfig` ~ `parse_config`), definition over
  reference.
- Git-history priors: co-change with the top hits, decayed hot-file boost, source and test pairing. History is cached
  in `.repo-index/history.json` and extended with new commits only.
- `find` marks hits whose file changed since indexing as `STALE`.
- `eval` reports recall@k, precision@k and MRR; cases may use `goal:`; new `--k`. `eval/replay.py` measures each
  rule on past commits.
- New config sections `rank:` and `priors:` (query time; changing them needs no rebuild).
- Antigravity read-guard hook also matches `view_file`.
- Implemented but off by default because recall dropped or did not improve: multi-hit boost, test down-rank,
  legacy/vendor down-rank.
- Recall@10 against v0.1: click 0.533 to 0.604, cobra 0.856 to 0.881, httpx 0.548 to 0.618, express and this
  repository unchanged.

## v0.1.0 - 2026-12-18

First release.

- `repo-index` CLI: `init`, `build`, `refresh`, `find`, `status`, `eval`, `install-git-hooks`, `read-guard`, `mcp`.
- SQLite FTS5 index with a JSON fallback; incremental refresh; no model calls.
- MCP stdio server with `find`, `status` and `refresh`.
- Credential filter: secret-named files skipped, live tokens skip the file, assigned secrets, `token`,
  `private_key` and `Bearer` values redacted.
- Read guard for Claude Code, Gemini CLI, Antigravity and exit-code harnesses.
- Claude Code plugin and marketplace, Gemini CLI extension, Antigravity and generic MCP examples.
