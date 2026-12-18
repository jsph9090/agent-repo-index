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
        os.environ.pop("CLINE_MCP_SETTINGS_PATH", None)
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
        res = install.install(self.project, client="cursor", scope="project", home=self.home)
        self.assertEqual(len(res["errors"]), 1)
        self.assertEqual(res["errors"][0]["client"], "cursor")
        self.assertEqual(res["changes"], [])
        self.assertEqual(bad.read_text(encoding="utf-8"), "{broken json")

        env = {**ENV, "HOME": str(self.home), "USERPROFILE": str(self.home)}
        proc = subprocess.run(
            [sys.executable, "-m", "repo_index", "--root", str(self.project), "install", "--client", "cursor"],
            env=env, capture_output=True, text=True, timeout=60,
        )
        self.assertEqual(proc.returncode, 2)
        self.assertIn("error [cursor]", proc.stdout)

    def test_codex_toml_preserves_user_keys_subtables_and_blank_lines(self):
        codex_path = self.home / ".codex" / "config.toml"
        codex_path.parent.mkdir(parents=True)
        orig_toml = (
            "[mcp_servers.repo-index]\n"
            'command = "old-repo-index"\n'
            'args = ["mcp"]\n'
            "startup_timeout_sec = 30\n"
            'cwd = "/custom"\n'
            "\n"
            "[mcp_servers.repo-index.env]\n"
            'PATH = "/opt/bin"\n'
            "\n"
            "[profiles.fast]\n"
            'approval_policy = "never"\n'
        )
        codex_path.write_text(orig_toml, encoding="utf-8")

        res = install.install(self.project, client="codex", scope="user", home=self.home)
        self.assertEqual(len(res["changes"]), 1)
        merged = codex_path.read_text(encoding="utf-8")
        self._assert_valid_toml(merged)
        self.assertIn('command = "repo-index"', merged)
        self.assertIn("startup_timeout_sec = 30", merged)
        self.assertIn('cwd = "/custom"', merged)
        self.assertIn("[mcp_servers.repo-index.env]\nPATH = \"/opt/bin\"\n\n[profiles.fast]", merged)
        self.assertIn('cwd = "/custom"\n\n[mcp_servers.repo-index.env]', merged)

        # Idempotent when user keys/subtables are present
        res2 = install.install(self.project, client="codex", scope="user", home=self.home)
        self.assertEqual(res2["changes"], [])

    def test_json_clients_preserve_user_keys(self):
        cursor_cfg = self.project / ".cursor" / "mcp.json"
        cursor_cfg.parent.mkdir(parents=True)
        cursor_cfg.write_text(json.dumps({
            "mcpServers": {
                "repo-index": {
                    "command": "old-cmd",
                    "args": ["mcp"],
                    "env": {"FOO": "bar"},
                    "cwd": "/custom",
                    "timeout": 30000,
                    "startup_timeout_sec": 30,
                }
            }
        }, indent=2) + "\n", encoding="utf-8")

        oc_cfg = self.project / "opencode.json"
        oc_cfg.write_text(json.dumps({
            "mcp": {
                "servers": {
                    "repo-index": {
                        "type": "local",
                        "command": ["old-cmd", "mcp"],
                        "cwd": "/my/cwd",
                        "timeout": 5000,
                        "environment": {"A": "1"},
                    }
                }
            }
        }, indent=2) + "\n", encoding="utf-8")

        install.install(self.project, client="cursor", scope="project", home=self.home)
        c_entry = json.loads(cursor_cfg.read_text(encoding="utf-8"))["mcpServers"]["repo-index"]
        self.assertEqual(c_entry["command"], "repo-index")
        self.assertEqual(c_entry["args"], ["mcp", "--root", "${workspaceFolder}"])
        self.assertEqual(c_entry["env"], {"FOO": "bar"})
        self.assertEqual(c_entry["cwd"], "/custom")
        self.assertEqual(c_entry["timeout"], 30000)
        self.assertEqual(c_entry["startup_timeout_sec"], 30)

        install.install(self.project, client="opencode", scope="project", home=self.home)
        oc_entry = json.loads(oc_cfg.read_text(encoding="utf-8"))["mcp"]["servers"]["repo-index"]
        self.assertEqual(oc_entry["command"], ["repo-index", "mcp"])
        self.assertEqual(oc_entry["cwd"], "/my/cwd")
        self.assertEqual(oc_entry["timeout"], 5000)
        self.assertEqual(oc_entry["environment"], {"A": "1"})

        # Idempotent second pass leaves both untouched
        self.assertEqual(install.install(self.project, client="cursor", scope="project", home=self.home)["changes"], [])
        self.assertEqual(install.install(self.project, client="opencode", scope="project", home=self.home)["changes"], [])

    def test_resolve_home_windows_and_posix(self):
        msys_home = self.home / "msys_home"
        real_profile = self.home / "real_profile"
        msys_home.mkdir()
        real_profile.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(msys_home), "USERPROFILE": str(real_profile)}):
            with mock.patch("repo_index.install._is_windows", return_value=True):
                self.assertEqual(install._resolve_home(None), real_profile.resolve())
            with mock.patch("repo_index.install._is_windows", return_value=False):
                self.assertEqual(install._resolve_home(None), msys_home.resolve())
            self.assertEqual(install._resolve_home(self.home), self.home.resolve())

    def test_cline_paths_env_override_and_project_scope(self):
        # Undocumented ~/.cline/mcp.json is ignored; default is ~/.cline/data/settings/cline_mcp_settings.json
        legacy = self.home / ".cline" / "mcp.json"
        legacy.parent.mkdir(parents=True)
        legacy.write_text("{}", encoding="utf-8")
        expected_default = self.home / ".cline" / "data" / "settings" / "cline_mcp_settings.json"
        self.assertEqual(install.client_paths(self.project, "cline", "user", home=self.home)["mcp"], expected_default)

        # CLINE_MCP_SETTINGS_PATH override is honored first
        override = self.home / "custom_cline" / "settings.json"
        with mock.patch.dict(os.environ, {"CLINE_MCP_SETTINGS_PATH": str(override)}):
            install.install(self.project, client="cline", scope="user", home=self.home)
        self.assertTrue(override.is_file())
        self.assertIn("repo-index", json.loads(override.read_text(encoding="utf-8"))["mcpServers"])

        # Project scope has no config file, prints clear message pointing to --scope user, writes nothing
        self.assertEqual(install.client_paths(self.project, "cline", "project", home=self.home), {})
        (self.project / ".clinerules").write_text("rule\n", encoding="utf-8")
        self.assertNotIn("cline", install.detect_clients(self.project, "project", home=self.home))

        auto_res = install.install(self.project, client="auto", scope="project", home=self.home)
        self.assertEqual(auto_res["changes"], [])
        self.assertFalse((self.project / ".cline" / "mcp.json").exists())

        proj_res = install.install(self.project, client="cline", scope="project", home=self.home)
        self.assertEqual(proj_res["changes"], [])
        self.assertIn("--scope user", install.format_result(proj_res))
        self.assertFalse((self.project / ".cline" / "mcp.json").exists())

    def test_uninstall_creates_backup_on_modify_and_delete(self):
        claude_user = self.home / ".claude.json"
        claude_user.write_text(json.dumps({"mcpServers": {"other": {"command": "o"}}}, indent=2) + "\n", encoding="utf-8")
        install.install(self.project, client="claude", scope="user", home=self.home)
        pre_uninstall = claude_user.read_text(encoding="utf-8")
        install.uninstall(self.project, client="claude", scope="user", home=self.home)
        self.assertEqual(max(claude_user.parent.glob(".claude.json.bak*"), key=lambda p: len(p.name)).read_text(encoding="utf-8"),
                         pre_uninstall)

        cursor_cfg = self.project / ".cursor" / "mcp.json"
        install.install(self.project, client="cursor", scope="project", home=self.home)
        pre_del = cursor_cfg.read_text(encoding="utf-8")
        install.uninstall(self.project, client="cursor", scope="project", home=self.home)
        self.assertFalse(cursor_cfg.exists())
        self.assertEqual(cursor_cfg.with_name("mcp.json.bak").read_text(encoding="utf-8"), pre_del)

    def test_preserves_lf_and_crlf_line_endings(self):
        codex_path = self.home / ".codex" / "config.toml"
        codex_path.parent.mkdir(parents=True)
        with codex_path.open("w", encoding="utf-8", newline="") as fh:
            fh.write("[profiles.fast]\napproval_policy = \"never\"\n")
        install.install(self.project, client="codex", scope="user", home=self.home)
        self.assertNotIn(b"\r\n", codex_path.read_bytes())

        cursor_cfg = self.project / ".cursor" / "mcp.json"
        cursor_cfg.parent.mkdir(parents=True)
        with cursor_cfg.open("w", encoding="utf-8", newline="") as fh:
            fh.write('{\r\n  "mcpServers": {\r\n    "other": {"command": "x"}\r\n  }\r\n}\r\n')
        install.install(self.project, client="cursor", scope="project", home=self.home)
        raw = cursor_cfg.read_bytes()
        self.assertIn(b"\r\n", raw)
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))

    def test_bom_jsonc_and_plan_all_then_apply(self):
        # UTF-8 BOM in .cursor/mcp.json loads cleanly
        cursor_cfg = self.project / ".cursor" / "mcp.json"
        cursor_cfg.parent.mkdir(parents=True)
        cursor_cfg.write_bytes(b'\xef\xbb\xbf{"mcpServers": {"other": {"command": "x"}}}\n')

        # JSONC in .gemini/settings.json fails per-client while cursor & codex still succeed
        gem_cfg = self.project / ".gemini" / "settings.json"
        gem_cfg.parent.mkdir(parents=True)
        gem_cfg.write_text('{\n  // comment\n  "theme": "dark"\n}\n', encoding="utf-8")
        (self.project / ".codex").mkdir(parents=True)

        # Broken second file in claude prevents partial write of .mcp.json
        claude_hooks = self.project / ".claude" / "settings.json"
        claude_hooks.parent.mkdir(parents=True)
        claude_hooks.write_text("{bad json", encoding="utf-8")

        res = install.install(self.project, client="auto", scope="project", home=self.home)
        err_clients = {e["client"] for e in res["errors"]}
        self.assertEqual(err_clients, {"claude", "gemini"})
        self.assertFalse((self.project / ".mcp.json").exists())
        self.assertIn("// comment", gem_cfg.read_text(encoding="utf-8"))
        self.assertIn("repo-index", json.loads(cursor_cfg.read_text(encoding="utf-8-sig"))["mcpServers"])
        self.assertTrue((self.project / ".codex" / "config.toml").is_file())
        out_txt = install.format_result(res)
        self.assertIn("error [gemini]", out_txt)
        self.assertIn("error [claude]", out_txt)

    def test_first_backup_is_never_overwritten(self):
        cfg = self.project / ".cursor" / "mcp.json"
        cfg.parent.mkdir(exist_ok=True)
        cfg.write_text('{"mcpServers": {}}', encoding="utf-8")
        install.install(self.project, client="cursor", home=self.home)
        install.uninstall(self.project, client="cursor", home=self.home)
        self.assertEqual(cfg.with_name("mcp.json.bak").read_text(encoding="utf-8"), '{"mcpServers": {}}')
        self.assertEqual(len(list(cfg.parent.glob("mcp.json.bak.*"))), 1)

    def test_write_error_is_reported_and_other_clients_continue(self):
        real = install._apply_change

        def flaky(path, *args, **kwargs):
            if ".cursor" in path.as_posix():
                raise PermissionError("read-only")
            return real(path, *args, **kwargs)

        with mock.patch.object(install, "_apply_change", flaky):
            (self.project / ".cursor").mkdir()
            (self.project / ".gemini").mkdir()
            with mock.patch.object(install, "detect_clients", return_value=["cursor", "gemini"]):
                res = install.install(self.project, home=self.home)
        self.assertEqual([e["client"] for e in res["errors"]], ["cursor"])
        self.assertEqual(res["clients"], ["gemini"])
        self.assertTrue(any(c["client"] == "gemini" for c in res["changes"]))

    def test_antigravity_no_hooks_still_installs_rule(self):
        base = self.project / ".agents"
        install.install(self.project, client="antigravity", scope="project", no_hooks=True, home=self.home)
        self.assertTrue((base / "mcp_config.json").is_file())
        self.assertTrue((base / "rules" / "repo-index.md").is_file())
        self.assertFalse((base / "hooks.json").exists())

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
