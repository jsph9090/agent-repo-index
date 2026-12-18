---
name: find-first
description: Use before exploring a repository or opening a file you have not located yet. Search the local index first, then read only the returned line ranges.
---

# Find first, read ranges

1. Search before opening anything: the `find` MCP tool, or `repo-index find '<keywords or identifiers>'`.
2. Each hit is `path:line` with a snippet. Read only around those lines (offset/limit, `sed -n '40,160p'`,
   `Get-Content -TotalCount`). Do not read a large file whole.
3. No useful hit: retry with other identifiers or a narrower `category` (`status` lists them), then fall back to
   grep or glob.
4. Lines shown as `[REDACTED:...]` were removed on purpose. Do not try to recover them.

`find` refreshes the index itself. If `repo-index` is not installed, say so and continue with grep.
