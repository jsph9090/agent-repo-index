# Changelog

## v0.1.0 - 2026-12-18

First release.

- `repo-index` CLI: `init`, `build`, `refresh`, `find`, `status`, `eval`, `install-git-hooks`, `read-guard`, `mcp`.
- SQLite FTS5 index with a JSON fallback; incremental refresh; no model calls.
- MCP stdio server with `find`, `status` and `refresh`.
- Credential filter: secret-named files skipped, live tokens skip the file, assigned secrets, `token`,
  `private_key` and `Bearer` values redacted.
- Read guard for Claude Code, Gemini CLI, Antigravity and exit-code harnesses.
- Claude Code plugin and marketplace, Gemini CLI extension, Antigravity and generic MCP examples.
