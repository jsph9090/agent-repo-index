"""Adapter files parse, stay in step with the package version and only call real CLI commands."""
import json
import unittest

from _path import REPO
from repo_index import __version__
from repo_index.cli import _parser


def load(rel):
    return json.loads((REPO / rel).read_text(encoding="utf-8"))


def commands(node):
    """Every `repo-index ...` argv in a parsed config."""
    if isinstance(node, list):
        for item in node:
            yield from commands(item)
    elif isinstance(node, dict):
        cmd = node.get("command")
        if isinstance(cmd, list):
            yield cmd
        elif isinstance(cmd, str):
            yield cmd.split() + node.get("args", [])
        for value in node.values():
            yield from commands(value)


class AdapterTests(unittest.TestCase):
    def test_json_configs_call_real_commands(self):
        files = ["gemini-extension.json", "hooks/hooks.json", "plugins/repo-index/.claude-plugin/plugin.json",
                 "plugins/repo-index/hooks/hooks.json"]
        files += [p.relative_to(REPO).as_posix() for p in (REPO / "adapters").rglob("*.json")]
        for rel in files:
            found = list(commands(load(rel)))
            self.assertTrue(found, rel)
            for argv in found:
                self.assertEqual(argv[0], "repo-index", rel)
                _parser().parse_args(argv[1:])  # exits on an unknown command or option

    def test_antigravity_matcher_covers_every_guarded_tool(self):
        hooks = load("adapters/antigravity/.agents/hooks.json")["repo-index-read-guard"]["PreToolUse"]
        self.assertLessEqual({"view_file", "read_file", "run_command"}, set(hooks[0]["matcher"].split("|")))

    def test_versions_and_marketplace_source(self):
        for rel in ("gemini-extension.json", "plugins/repo-index/.claude-plugin/plugin.json"):
            self.assertEqual(load(rel)["version"], __version__, rel)
        for plugin in load(".claude-plugin/marketplace.json")["plugins"]:
            manifest = load(f"{plugin['source']}/.claude-plugin/plugin.json")
            self.assertEqual(manifest["name"], plugin["name"])


if __name__ == "__main__":
    unittest.main()
