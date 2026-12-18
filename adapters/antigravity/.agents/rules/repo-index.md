---
trigger: always_on
description: "Search the repository index before reading files."
---

## Repository search (repo-index)

- Before exploring or opening a file, search: the `find` MCP tool, or `repo-index find '<keywords>'`.
- Read only the returned line ranges (offset/limit or a ranged command), never a large file whole.
- No useful hit: try other identifiers, then grep. Do not try to recover `[REDACTED:...]` text.
