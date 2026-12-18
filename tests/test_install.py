"""Tests for `repo-index install` and `repo-index uninstall` on temp HOME/project fixtures."""
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _path import ENV
from repo_index import install

try:
    import tomllib
except ImportError:  # Python 3.10
    tomllib = None


class InstallTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.project = base / "project"
        self.home = base / "home"
        self.project.mkdir()
        self.home.mkdir()
        patch_env = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.home),
                "USERPROFILE": str(self.home),
                "APPDATA": str(self.home / "AppData" / "Roaming"),
                "XDG_CONFIG_HOME": str(self.home / ".config"),
            },
        )
        patch_env.start()
        self.addCleanup(patch_env.stop)
        patch_which = mock.patch("repo_index.install.shutil.which", return_value=None)
        patch_which.start()
        self.addCleanup(patch_which.stop)

    def _assert_valid_toml(self, text: str) -> None:
        if tomllib is not None:
            tomllib.loads(text)

    def test_claude_merge_backup_idempotent_and_uninstall(self):
        mcp_path = self.project / ".mcp.json"
        orig_mcp = json.dumps({"mcpServers": {"other": {"command": "other-mcp"}}, "note": "keep"}, indent=2) + "\n"
        mcp_path.write_text(orig_mcp, encoding="utf-8")

        hooks_path = self.project / ".claude" / "settings.json"
        hooks_path.parent.mkdir(parents=True)
        orig_hooks = json.dumps({
            "model": "sonnet",
            "hooks": {
                "PreToolUse": [{"matcher": "Write", "hooks": [{"type": "command", "command": "my-linter"}]}]
            },
        }, indent=2) + "\n"
        hooks_path.write_text(orig_hooks, encoding="utf-8")

        res1 = install.install(self.project, client="claude", scope="project", home=self.home)
        self.assertEqual(len(res1["changes"]), 2)
        self.assertEqual(mcp_path.with_name(".mcp.json.bak").read_text(encoding="utf-8"), orig_mcp)
        self.assertEqual(hooks_path.with_name("settings.json.bak").read_text(encoding="utf-8"), orig_hooks)

        merged_mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
        self.assertEqual(merged_mcp["note"], "keep")
        self.assertIn("other", merged_mcp["mcpServers"])
        self.assertIn("repo-index", merged_mcp["mcpServers"])

        merged_hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertEqual(merged_hooks["model"], "sonnet")
        pre = merged_hooks["hooks"]["PreToolUse"]
        self.assertEqual(len(pre), 2)
        self.assertEqual(pre[0]["hooks"][0]["command"], "my-linter")
        self.assertIn("PostToolUse", merged_hooks["hooks"])
        self.assertIn("SessionStart", merged_hooks["hooks"])

        # Idempotent second install
        res2 = install.install(self.project, client="claude", scope="project", home=self.home)
        self.assertEqual(res2["changes"], [])
        self.assertEqual(len(res2["unchanged"]), 2)

        # Uninstall removes only repo-index entries
        ures = install.uninstall(self.project, client="claude", scope="project", home=self.home)
        self.assertEqual(len(ures["changes"]), 2)
        after_mcp = json.loads(mcp_path.read_text(encoding="utf-8"))
        self.assertEqual(after_mcp, {"mcpServers": {"other": {"command": "other-mcp"}}, "note": "keep"})
        after_hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertEqual(after_hooks["model"], "sonnet")
        self.assertEqual(list(after_hooks["hooks"].keys()), ["PreToolUse"])
        self.assertEqual(len(after_hooks["hooks"]["PreToolUse"]), 1)
        self.assertEqual(after_hooks["hooks"]["PreToolUse"][0]["hooks"][0]["command"], "my-linter")

    def test_gemini_user_scope_and_no_hooks(self):
        settings = self.home / ".gemini" / "settings.json"
        settings.parent.mkdir(parents=True)
        orig = json.dumps({"theme": "dark", "mcpServers": {"keep": {"command": "k"}}}, indent=2)
        settings.write_text(orig, encoding="utf-8")

        install.install(self.project, client="gemini", scope="user", no_hooks=True, home=self.home)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data["theme"], "dark")
        self.assertIn("keep", data["mcpServers"])
        self.assertEqual(data["mcpServers"]["repo-index"]["args"], ["mcp"])
        self.assertNotIn("hooks", data)

        # Now install with hooks
        install.install(self.project, client="gemini", scope="user", no_hooks=False, home=self.home)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(set(data["hooks"].keys()), {"BeforeTool", "AfterTool", "SessionStart"})

        install.uninstall(self.project, client="gemini", scope="user", home=self.home)
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertEqual(data, {"theme": "dark", "mcpServers": {"keep": {"command": "k"}}})

    def test_antigravity_project_and_user_scopes(self):
        for scope, base in (("project", self.project / ".agents"), ("user", self.home / ".gemini" / "config")):
            base.mkdir(parents=True, exist_ok=True)
            (base / "hooks.json").write_text(json.dumps({"user-hook": {"PreToolUse": []}}), encoding="utf-8")

            install.install(self.project, client="antigravity", scope=scope, home=self.home)
            mcp = json.loads((base / "mcp_config.json").read_text(encoding="utf-8"))
            args = mcp["mcpServers"]["repo-index"]["args"]
            if scope == "project":
                self.assertEqual(args, ["mcp", "--root", self.project.as_posix()])
            else:
                self.assertEqual(args, ["mcp"])
            hooks = json.loads((base / "hooks.json").read_text(encoding="utf-8"))
            self.assertIn("user-hook", hooks)
            self.assertIn(install.ANTIGRAVITY_HOOK_GROUP, hooks)
            self.assertTrue((base / "rules" / "repo-index.md").is_file())

            install.uninstall(self.project, client="antigravity", scope=scope, home=self.home)
            self.assertFalse((base / "mcp_config.json").exists())
            self.assertEqual(json.loads((base / "hooks.json").read_text(encoding="utf-8")), {"user-hook": {"PreToolUse": []}})
            self.assertFalse((base / "rules" / "repo-index.md").exists())

    def test_cursor_cline_and_opencode_fixtures(self):
        # Cursor
        cursor_cfg = self.project / ".cursor" / "mcp.json"
        cursor_cfg.parent.mkdir(parents=True)
        cursor_cfg.write_text(json.dumps({"mcpServers": {"other": {"command": "x"}}}), encoding="utf-8")
        install.install(self.project, client="cursor", scope="project", home=self.home)
        c_data = json.loads(cursor_cfg.read_text(encoding="utf-8"))
        self.assertEqual(set(c_data["mcpServers"]), {"other", "repo-index"})
        install.uninstall(self.project, client="cursor", scope="project", home=self.home)
        self.assertEqual(json.loads(cursor_cfg.read_text(encoding="utf-8")), {"mcpServers": {"other": {"command": "x"}}})

        # Cline user VS Code fixture
        vscode_cline = (self.home / "AppData" / "Roaming" / "Code" / "User" / "globalStorage" /
                        "saoudrizwan.claude-dev" / "settings" / "cline_mcp_settings.json")
        vscode_cline.parent.mkdir(parents=True)
        vscode_cline.write_text(json.dumps({"mcpServers": {"existing": {"command": "e"}}}), encoding="utf-8")
        install.install(self.project, client="cline", scope="user", home=self.home)
        cl_data = json.loads(vscode_cline.read_text(encoding="utf-8"))
        self.assertEqual(set(cl_data["mcpServers"]), {"existing", "repo-index"})
        install.uninstall(self.project, client="cline", scope="user", home=self.home)
        self.assertEqual(json.loads(vscode_cline.read_text(encoding="utf-8")), {"mcpServers": {"existing": {"command": "e"}}})

        # OpenCode project + user
        oc_proj = self.project / "opencode.json"
        oc_proj.write_text(json.dumps({"theme": "nord", "mcp": {"servers": {"foo": {"type": "local"}}}}), encoding="utf-8")
        install.install(self.project, client="opencode", scope="project", home=self.home)
        oc_data = json.loads(oc_proj.read_text(encoding="utf-8"))
        self.assertEqual(oc_data["theme"], "nord")
        self.assertEqual(set(oc_data["mcp"]["servers"]), {"foo", "repo-index"})
        install.uninstall(self.project, client="opencode", scope="project", home=self.home)
        self.assertEqual(json.loads(oc_proj.read_text(encoding="utf-8")),
                         {"theme": "nord", "mcp": {"servers": {"foo": {"type": "local"}}}})

    def test_codex_toml_merge_preserves_comments_and_sections(self):
        codex_path = self.home / ".codex" / "config.toml"
        codex_path.parent.mkdir(parents=True)
        orig_toml = (
            "# user codex config\n"
            'model = "gpt-5"\n'
            'notes = """\n'
            "[not_a_section]\n"
            '"""\n\n'
            "[mcp_servers.other]\n"
            'command = "other-tool"\n'
            'args = ["serve"]\n\n'
            "[profiles.fast]\n"
            'approval_policy = "never"\n'
        )
        codex_path.write_text(orig_toml, encoding="utf-8")

        install.install(self.project, client="codex", scope="user", home=self.home)
        merged = codex_path.read_text(encoding="utf-8")
        self._assert_valid_toml(merged)
        self.assertIn("# user codex config", merged)
        self.assertIn("[mcp_servers.other]", merged)
        self.assertIn("[profiles.fast]", merged)
        self.assertIn("[mcp_servers.repo-index]", merged)
        self.assertEqual(codex_path.with_name("config.toml.bak").read_text(encoding="utf-8"), orig_toml)

        # Idempotent
        res2 = install.install(self.project, client="codex", scope="user", home=self.home)
        self.assertEqual(res2["changes"], [])

        # Uninstall leaves original content cleanly
        install.uninstall(self.project, client="codex", scope="user", home=self.home)
        uninstalled = codex_path.read_text(encoding="utf-8")
        self._assert_valid_toml(uninstalled)
        self.assertNotIn("[mcp_servers.repo-index]", uninstalled)
        self.assertIn("[mcp_servers.other]", uninstalled)
        self.assertIn("[profiles.fast]", uninstalled)
        self.assertIn("# user codex config", uninstalled)

    def test_dry_run_prints_diff_and_leaves_disk_untouched(self):
        cursor_cfg = self.project / ".cursor" / "mcp.json"
        cursor_cfg.parent.mkdir(parents=True)
        orig = json.dumps({"mcpServers": {"other": {"command": "x"}}}, indent=2) + "\n"
        cursor_cfg.write_text(orig, encoding="utf-8")

        res = install.install(self.project, client="cursor", scope="project", dry_run=True, home=self.home)
        self.assertEqual(len(res["changes"]), 1)
        self.assertIn("+    \"repo-index\"", res["changes"][0]["diff"])
        self.assertEqual(cursor_cfg.read_text(encoding="utf-8"), orig)
        self.assertFalse(cursor_cfg.with_name("mcp.json.bak").exists())

        txt = install.format_result(res)
        self.assertIn("[dry-run]", txt)
        self.assertIn("--- a/.cursor/mcp.json", txt)

    def test_auto_detection_distinguishes_antigravity_from_gemini(self):
        (self.home / ".gemini" / "config").mkdir(parents=True)
        (self.project / ".cursor").mkdir(parents=True)
        (self.project / ".codex").mkdir(parents=True)

        detected = install.detect_clients(self.project, "project", home=self.home)
        self.assertEqual(detected, ["antigravity", "cursor", "codex"])
        self.assertNotIn("gemini", detected)

        res = install.install(self.project, client="auto", scope="project", home=self.home)
        self.assertEqual(res["clients"], ["antigravity", "cursor", "codex"])

    def test_invalid_json_does_not_clobber_file(self):
        bad = self.project / ".cursor" / "mcp.json"
        bad.parent.mkdir(parents=True)
        bad.write_text("{broken json", encoding="utf-8")
        with self.assertRaises(ValueError):
            install.install(self.project, client="cursor", scope="project", home=self.home)
        self.assertEqual(bad.read_text(encoding="utf-8"), "{broken json")

    def test_cli_install_and_uninstall_isolated_home(self):
        (self.project / ".cursor").mkdir()
        env = {
            **ENV,
            "HOME": str(self.home),
            "USERPROFILE": str(self.home),
            "APPDATA": str(self.home / "AppData" / "Roaming"),
            "XDG_CONFIG_HOME": str(self.home / ".config"),
        }
        r1 = subprocess.run(
            [sys.executable, "-m", "repo_index", "--root", str(self.project), "install", "--client", "cursor", "--dry-run"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertIn("[dry-run]", r1.stdout)
        self.assertFalse((self.project / ".cursor" / "mcp.json").exists())

        r2 = subprocess.run(
            [sys.executable, "-m", "repo_index", "--root", str(self.project), "install", "--client", "cursor"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertTrue((self.project / ".cursor" / "mcp.json").is_file())

        r3 = subprocess.run(
            [sys.executable, "-m", "repo_index", "--root", str(self.project), "uninstall", "--client", "cursor"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(r3.returncode, 0, r3.stderr)
        self.assertFalse((self.project / ".cursor" / "mcp.json").exists())


if __name__ == "__main__":
    unittest.main()
