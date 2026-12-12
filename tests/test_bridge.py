"""Tests for `metis bridge` (#24) and bridged lifecycle hooks."""

from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.bridge import (
    bridge_python_command,
    bridge_registry_path,
    install_bridge,
    list_bridges,
    remove_bridge,
)
from metis.checkpoints import record_checkpoint
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.hooks import (
    build_bridged_session_context,
    handle_pre_compact,
    handle_pre_invocation,
    handle_session_start,
    handle_stop,
)
from metis.search import estimate_tokens
from metis.sessions import get_session_ledger_path
from metis.tasks import create_task

FIXED_NOW = datetime(2026, 12, 11, 9, 0, tzinfo=timezone.utc)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class _BridgeTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = Path(self._tmp.name)
        self.vault = self.tmp / "vault"
        self.repo = self.tmp / "code" / "metis-repo"
        self.repo.mkdir(parents=True)
        _write(self.vault / CONFIG_FILENAME, "[vault]\nname = 'BridgeOS'\n")
        self._env = mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(self.tmp / "state")})
        self._env.start()
        self.cfg = load_config(self.vault, require_file=True)
        self.vault_posix = self.vault.resolve().as_posix()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()


class TestBridgeInstallListRemove(_BridgeTestBase):
    def test_rejects_vault_root_nested_paths_missing_paths_and_bad_slugs(self) -> None:
        nested = self.vault / "02-projects" / "inner-repo"
        nested.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "vault root"):
            install_bridge(self.cfg, self.vault, project="metis")
        with self.assertRaisesRegex(ValueError, "inside the vault"):
            install_bridge(self.cfg, nested, project="metis")
        with self.assertRaises(FileNotFoundError):
            install_bridge(self.cfg, self.tmp / "missing", project="metis")
        for bad in ("", "has space", '"quoted"', "../escape", "$(rm)"):
            with self.assertRaises(ValueError):
                install_bridge(self.cfg, self.repo, project=bad)
        # Nothing was written for rejected installs.
        self.assertFalse((nested / ".claude").exists())
        self.assertFalse(bridge_registry_path(self.cfg).exists())

    def test_install_preserves_existing_hooks_and_is_idempotent(self) -> None:
        user_claude = {
            "permissions": {"allow": ["Bash(ls)"]},
            "hooks": {
                "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "echo user-stop"}]}],
                "SessionStart": [
                    {
                        "matcher": "",
                        "hooks": [
                            {"type": "command", "command": "python -m metis hook session-start --adapter claude"}
                        ],
                    }
                ],
            },
        }
        _write(self.repo / ".claude" / "settings.local.json", json.dumps(user_claude))
        _write(
            self.repo / ".agents" / "hooks.json",
            json.dumps({"lint-bot": {"Stop": [{"type": "command", "command": "npm run lint"}]}}),
        )
        _write(
            self.repo / ".codex" / "hooks.json",
            json.dumps(
                {
                    "description": "team hooks",
                    "hooks": {
                        "Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "make check"}]}]
                    },
                }
            ),
        )
        _write(self.repo / ".codex" / "config.toml", 'model = "gpt-x"\n')

        result = install_bridge(self.cfg, self.repo, project="metis", python_cmd="python", now=FIXED_NOW)
        install_bridge(self.cfg, self.repo, project="metis", python_cmd="python", now=FIXED_NOW)

        self.assertEqual(result["project"], "metis")
        self.assertEqual(result["adapters"], ["antigravity", "claude", "codex"])
        expected_args = f'--vault "{self.vault_posix}" --project "metis" --bridged'
        self.assertEqual(result["hook_args"], expected_args)

        claude = json.loads((self.repo / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
        self.assertEqual(claude["permissions"], {"allow": ["Bash(ls)"]})
        stop_cmds = [h["command"] for g in claude["hooks"]["Stop"] for h in g["hooks"]]
        self.assertIn("echo user-stop", stop_cmds)
        self.assertEqual(
            stop_cmds.count(f"python -P -m metis hook stop --adapter claude {expected_args}"), 1
        )
        ss_cmds = [h["command"] for g in claude["hooks"]["SessionStart"] for h in g["hooks"]]
        # A pre-existing non-bridged Metis entry is never touched by the bridge.
        self.assertIn("python -m metis hook session-start --adapter claude", ss_cmds)
        self.assertEqual(sum(1 for c in ss_cmds if "--bridged" in c), 1)
        self.assertIn("PreCompact", claude["hooks"])
        self.assertIn("UserPromptSubmit", claude["hooks"])

        agents = json.loads((self.repo / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(agents["lint-bot"], {"Stop": [{"type": "command", "command": "npm run lint"}]})
        self.assertEqual(len(agents["metis-memory"]["PreInvocation"]), 1)
        self.assertIn("--bridged", agents["metis-memory"]["PreInvocation"][0]["command"])

        codex = json.loads((self.repo / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(codex["description"], "team hooks")
        codex_stop = [h["command"] for g in codex["hooks"]["Stop"] for h in g["hooks"]]
        self.assertEqual(codex_stop[0], "make check")
        self.assertEqual(sum(1 for c in codex_stop if "--bridged" in c), 1)
        toml_text = (self.repo / ".codex" / "config.toml").read_text(encoding="utf-8")
        self.assertIn('model = "gpt-x"', toml_text)
        self.assertIn("hooks = true", toml_text)

        bridges = list_bridges(self.cfg)
        self.assertEqual(len(bridges), 1)
        self.assertEqual(bridges[0]["status"], "ok")
        self.assertEqual(bridges[0]["project"], "metis")
        # Registry lives outside the vault.
        registry = bridge_registry_path(self.cfg)
        self.assertTrue(registry.is_file())
        with self.assertRaises(ValueError):
            registry.resolve().relative_to(self.vault.resolve())

        removed = remove_bridge(self.cfg, self.repo)
        self.assertGreaterEqual(removed["removed_entries"], 10)

        claude_after = json.loads((self.repo / ".claude" / "settings.local.json").read_text(encoding="utf-8"))
        self.assertEqual(claude_after["permissions"], {"allow": ["Bash(ls)"]})
        self.assertEqual(
            [h["command"] for g in claude_after["hooks"]["Stop"] for h in g["hooks"]], ["echo user-stop"]
        )
        self.assertEqual(
            [h["command"] for g in claude_after["hooks"]["SessionStart"] for h in g["hooks"]],
            ["python -m metis hook session-start --adapter claude"],
        )
        self.assertNotIn("PreCompact", claude_after["hooks"])
        agents_after = json.loads((self.repo / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(agents_after, {"lint-bot": {"Stop": [{"type": "command", "command": "npm run lint"}]}})
        codex_after = json.loads((self.repo / ".codex" / "hooks.json").read_text(encoding="utf-8"))
        self.assertEqual(
            codex_after,
            {
                "description": "team hooks",
                "hooks": {"Stop": [{"matcher": "", "hooks": [{"type": "command", "command": "make check"}]}]},
            },
        )
        # Pre-existing config.toml is kept (it was not created by the bridge).
        self.assertTrue((self.repo / ".codex" / "config.toml").is_file())
        self.assertEqual(list_bridges(self.cfg), [])
        with self.assertRaises(FileNotFoundError):
            remove_bridge(self.cfg, self.repo)

    def test_remove_deletes_files_created_by_the_bridge(self) -> None:
        install_bridge(self.cfg, self.repo, project="metis", python_cmd="python", now=FIXED_NOW)
        for rel in (".claude/settings.local.json", ".agents/hooks.json", ".codex/hooks.json", ".codex/config.toml"):
            self.assertTrue((self.repo / rel).is_file(), rel)

        remove_bridge(self.cfg, self.repo)
        for rel in (".claude", ".agents", ".codex"):
            self.assertFalse((self.repo / rel).exists(), rel)
        self.assertTrue(self.repo.is_dir())

    def test_invalid_json_is_never_overwritten(self) -> None:
        broken = _write(self.repo / ".claude" / "settings.local.json", "{not json")
        with self.assertRaisesRegex(ValueError, "invalid JSON"):
            install_bridge(self.cfg, self.repo, project="metis", adapters=("claude", "antigravity"))
        self.assertEqual(broken.read_text(encoding="utf-8"), "{not json")
        # Planning failed before any write: the other adapter's file was not created either.
        self.assertFalse((self.repo / ".agents").exists())

    def test_list_reports_missing_hooks_and_missing_repo(self) -> None:
        install_bridge(self.cfg, self.repo, project="metis", adapters=("claude",), python_cmd="python")
        (self.repo / ".claude" / "settings.local.json").write_text("{}", encoding="utf-8")
        self.assertEqual(list_bridges(self.cfg)[0]["status"], "hooks-missing")

        other = self.tmp / "gone-repo"
        other.mkdir()
        install_bridge(self.cfg, other, project="gone", adapters=("claude",), python_cmd="python")
        for path in sorted(other.rglob("*"), reverse=True):
            path.unlink() if path.is_file() else path.rmdir()
        other.rmdir()
        statuses = {Path(b["repo_path"]).name: b["status"] for b in list_bridges(self.cfg)}
        self.assertEqual(statuses["gone-repo"], "repo-missing")
        result = remove_bridge(self.cfg, other)
        self.assertFalse(result["repo_exists"])
        self.assertEqual(len(list_bridges(self.cfg)), 1)

    def test_refuses_codex_hooks_disabled_parent_of_vault_and_foreign_vault(self) -> None:
        _write(self.repo / ".codex" / "config.toml", "[features]\nhooks = false\n")
        with self.assertRaisesRegex(ValueError, "disables Codex hooks"):
            install_bridge(self.cfg, self.repo, project="metis")
        self.assertEqual((self.repo / ".codex" / "config.toml").read_text(encoding="utf-8"), "[features]\nhooks = false\n")
        self.assertFalse((self.repo / ".claude").exists())
        # Without the codex adapter the bridge installs fine and leaves the TOML untouched.
        install_bridge(self.cfg, self.repo, project="metis", adapters=("claude",), python_cmd="python")

        with self.assertRaisesRegex(ValueError, "contains the vault"):
            install_bridge(self.cfg, self.tmp, project="metis")

        other_vault = self.tmp / "vault-b"
        _write(other_vault / CONFIG_FILENAME, "[vault]\nname = 'Other'\n")
        other_cfg = load_config(other_vault, require_file=True)
        with self.assertRaisesRegex(ValueError, "another vault"):
            install_bridge(other_cfg, self.repo, project="metis", adapters=("claude",))
        self.assertEqual(list_bridges(self.cfg)[0]["status"], "ok")

    def test_refuses_non_list_event_values(self) -> None:
        _write(self.repo / ".claude" / "settings.local.json", json.dumps({"hooks": {"Stop": "echo"}}))
        with self.assertRaisesRegex(ValueError, "not a list"):
            install_bridge(self.cfg, self.repo, project="metis", adapters=("claude",))
        _write(self.repo / ".claude" / "settings.local.json", json.dumps({"hooks": ["bad"]}))
        with self.assertRaisesRegex(ValueError, "JSON object"):
            install_bridge(self.cfg, self.repo, project="metis", adapters=("claude",))

    def test_project_change_reaches_every_bridged_adapter(self) -> None:
        install_bridge(self.cfg, self.repo, project="old", adapters=("claude", "antigravity"), python_cmd="python")
        install_bridge(self.cfg, self.repo, project="new", adapters=("claude",), python_cmd="python")
        agents = (self.repo / ".agents" / "hooks.json").read_text(encoding="utf-8")
        claude = (self.repo / ".claude" / "settings.local.json").read_text(encoding="utf-8")
        for text in (agents, claude):
            self.assertIn('--project \\"new\\"', text)
            self.assertNotIn('--project \\"old\\"', text)

    @unittest.skipUnless(sys.platform == "win32", "Windows interpreter path normalization")
    def test_windows_interpreter_path_uses_forward_slashes(self) -> None:
        cmd = bridge_python_command(sys.executable)
        self.assertNotIn("\\", cmd)
        self.assertIn("python", cmd.lower())

    def test_cli_install_list_remove_json_and_boundary_error(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli_main(
                [
                    "bridge", "install", str(self.repo), "--project", "metis", "--vault", str(self.vault),
                    "--adapter", "claude", "--python", "python", "--json",
                ]
            )
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertEqual(payload["adapters"], ["claude"])
        self.assertTrue(payload["installed"][0].endswith("settings.local.json"))

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(cli_main(["bridge", "list", "--vault", str(self.vault), "--json"]), 0)
        self.assertEqual(len(json.loads(out.getvalue())["bridges"]), 1)

        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(
                cli_main(["bridge", "remove", str(self.repo), "--vault", str(self.vault), "--json"]), 0
            )
        self.assertEqual(json.loads(out.getvalue())["removed_entries"], 4)

        err = io.StringIO()
        with redirect_stderr(err), redirect_stdout(io.StringIO()):
            code = cli_main(
                ["bridge", "install", str(self.vault / "mind"), "--project", "x", "--vault", str(self.vault)]
            )
        self.assertEqual(code, 2)
        self.assertIn("error:", err.getvalue())


class TestBridgedHooks(_BridgeTestBase):
    def _seed_vault(self) -> None:
        _write(
            self.vault / "mind" / "rules.md",
            "# Rules\n"
            "- Always answer in Turkish.\n"
            "- [scope: metis] Use stdlib only.\n"
            "- [scope: other-app] Use React hooks.\n",
        )
        _write(self.vault / "mind" / "profile.md", "# Profile\nPrefers concise replies.\n")
        _write(self.vault / "mind" / "memory.md", "# Memory\nVAULT_ONLY_MEMORY_MARKER\n")
        _write(
            self.vault / "02-projects" / "metis.md",
            "---\nproject: metis\n---\n# Metis\nLocal second-brain engine summary.\n",
        )
        _write(
            self.vault / "02-projects" / "secret-plan.md",
            "---\nproject: metis\nvisibility: private\n---\n# Secret\nPRIVATE_PROJECT_MARKER\n",
        )
        _write(self.vault / "private" / "metis.md", "# Private\nPRIVATE_DIR_MARKER\n")
        create_task(self.cfg, task_id="T-1", title="Ship bridge", status="active", project="metis")
        create_task(self.cfg, task_id="T-2", title="Other app work", status="active", project="other-app")
        create_task(
            self.cfg, task_id="T-3", title="PRIVATE_TASK_MARKER", status="active",
            project="metis", visibility="private",
        )
        record_checkpoint(
            self.cfg, summary="Implemented metis bridge registry", session="s1",
            now=FIXED_NOW - timedelta(hours=2),
        )
        record_checkpoint(
            self.cfg, summary="Unrelated newer work on the garden", session="s2",
            now=FIXED_NOW - timedelta(hours=1),
        )

    def test_bridged_session_start_filters_scope_and_enforces_privacy(self) -> None:
        self._seed_vault()
        payload = {"cwd": str(self.repo), "session_id": "bridge-sess-1"}
        out = handle_session_start(
            payload, adapter="claude", explicit_vault=str(self.vault), now=FIXED_NOW,
            project="metis", bridged=True,
        )
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertTrue(ctx.startswith("# Metis Bridged Project Context — BridgeOS [project: metis]"))
        self.assertIn("Always answer in Turkish.", ctx)
        self.assertIn("Use stdlib only.", ctx)
        self.assertNotIn("Use React hooks.", ctx)
        self.assertIn("Prefers concise replies.", ctx)
        self.assertIn("Local second-brain engine summary.", ctx)
        self.assertIn("02-projects/metis.md", ctx)
        self.assertIn("[T-1]", ctx)
        self.assertNotIn("[T-2]", ctx)
        self.assertIn("Implemented metis bridge registry", ctx)
        self.assertNotIn("garden", ctx)
        for marker in (
            "PRIVATE_PROJECT_MARKER", "PRIVATE_DIR_MARKER", "PRIVATE_TASK_MARKER", "VAULT_ONLY_MEMORY_MARKER",
        ):
            self.assertNotIn(marker, ctx)
        self.assertLessEqual(estimate_tokens(ctx), 1200)
        # Bridged sessions never enter the session ledger (no recovery notices for code sessions).
        self.assertFalse(get_session_ledger_path(self.cfg).exists())

    def test_bridged_context_without_slug_keeps_only_global_rules(self) -> None:
        self._seed_vault()
        ctx = build_bridged_session_context(self.cfg, None, now=FIXED_NOW)
        self.assertIn("Always answer in Turkish.", ctx)
        self.assertNotIn("Use stdlib only.", ctx)
        self.assertNotIn("Use React hooks.", ctx)
        self.assertNotIn("[project:", ctx.splitlines()[0])

    def test_bridged_context_token_cap(self) -> None:
        self._seed_vault()
        big = "\n".join(f"- [scope: metis] Rule number {i} with extra words to fill budget." for i in range(400))
        _write(self.vault / "mind" / "rules.md", f"# Rules\n{big}\n")
        _write(self.vault / "02-projects" / "metis.md", "# Metis\n" + ("Summary sentence. " * 800))
        ctx = build_bridged_session_context(self.cfg, "metis", now=FIXED_NOW)
        self.assertLessEqual(estimate_tokens(ctx), 1200)
        self.assertIn("## User Rules", ctx)

        _write(self.vault / CONFIG_FILENAME, "[vault]\nname = 'BridgeOS'\n[retrieval]\nmax_tokens = 300\n")
        small_cfg = load_config(self.vault, require_file=True)
        small_ctx = build_bridged_session_context(small_cfg, "metis", now=FIXED_NOW)
        self.assertLessEqual(estimate_tokens(small_ctx), 300)
        self.assertLessEqual(
            estimate_tokens(build_bridged_session_context(self.cfg, "metis", max_tokens=5000, now=FIXED_NOW)),
            1200,
        )

    def test_project_summary_found_via_index_and_frontmatter(self) -> None:
        _write(self.vault / "02-projects" / "alpha" / "index.md", "# Alpha\nALPHA_INDEX_SUMMARY\n")
        _write(
            self.vault / "02-projects" / "notes" / "beta-overview.md",
            "---\nproject: beta\n---\n# Beta\nBETA_FRONTMATTER_SUMMARY\n",
        )
        self.assertIn("ALPHA_INDEX_SUMMARY", build_bridged_session_context(self.cfg, "alpha", now=FIXED_NOW))
        self.assertIn("BETA_FRONTMATTER_SUMMARY", build_bridged_session_context(self.cfg, "beta", now=FIXED_NOW))

    def test_bridged_pre_invocation_uses_project_scope(self) -> None:
        self._seed_vault()
        payload = {"cwd": str(self.repo), "prompt": "How should the bridge registry work?", "session_id": "b-2"}
        out = handle_pre_invocation(
            payload, adapter="claude", explicit_vault=str(self.vault), project="metis", bridged=True,
        )
        ctx = out["hookSpecificOutput"]["additionalContext"]
        self.assertIn("## Scoped Rules (metis)", ctx)
        self.assertIn("Use stdlib only.", ctx)
        self.assertNotIn("Use React hooks.", ctx)
        self.assertNotIn("PRIVATE_PROJECT_MARKER", ctx)
        self.assertFalse(get_session_ledger_path(self.cfg).exists())

    def test_bridged_stop_ignores_repo_edits_but_gates_vault_edits(self) -> None:
        self._seed_vault()
        src = _write(self.repo / "src" / "main.py", "print('hi')\n")
        base = {"cwd": str(self.repo), "session_id": "bridge-stop-1", "stop_hook_active": False}

        repo_only = dict(base, edited_files=[str(src), "src/main.py", "README.md"], has_edits=True)
        self.assertEqual(
            handle_stop(repo_only, adapter="claude", explicit_vault=str(self.vault), project="metis", bridged=True),
            {},
        )
        # Path-less edit hint: never blocks a bridged coding session.
        self.assertEqual(
            handle_stop(dict(base, has_edits=True), adapter="claude", explicit_vault=str(self.vault), bridged=True),
            {},
        )
        # A vault note touched by someone else (mtime) does not gate a bridged session either.
        _write(self.vault / "01-inbox" / "fresh.md", "# Fresh\n")
        self.assertEqual(
            handle_stop(dict(base), adapter="claude", explicit_vault=str(self.vault), bridged=True), {}
        )

        vault_note = _write(self.vault / "wiki" / "bridge.md", "# Bridge\n")
        vault_edit = dict(base, edited_files=[str(src), str(vault_note)])
        blocked = handle_stop(
            vault_edit, adapter="claude", explicit_vault=str(self.vault), project="metis", bridged=True
        )
        self.assertEqual(blocked.get("decision"), "block")
        self.assertIn(f'--vault "{self.vault.resolve()}"', blocked["reason"])
        self.assertIn("wiki/bridge.md", blocked["reason"])

        record_checkpoint(
            self.cfg, summary="Documented the bridge", session="bridge-stop-1", refs=["wiki/bridge.md"],
            now=datetime.now(timezone.utc) + timedelta(seconds=5),
        )
        self.assertEqual(
            handle_stop(vault_edit, adapter="claude", explicit_vault=str(self.vault), bridged=True), {}
        )
        self.assertFalse(get_session_ledger_path(self.cfg).exists())

    def test_bridged_pre_compact_adds_vault_hints(self) -> None:
        out = handle_pre_compact(
            {"cwd": str(self.repo), "session_id": "pc-1", "trigger": "auto"},
            adapter="claude", explicit_vault=str(self.vault), project="metis", bridged=True,
        )
        self.assertIsInstance(out, str)
        self.assertIn("project `metis`", out)
        self.assertIn(f'metis checkpoint --vault "{self.vault.resolve()}"', out)
        self.assertFalse(get_session_ledger_path(self.cfg).exists())

    def test_cli_hook_session_start_bridged(self) -> None:
        self._seed_vault()
        stdin_payload = json.dumps({"cwd": str(self.repo), "session_id": "cli-bridge"})
        out = io.StringIO()
        with mock.patch("sys.stdin", io.StringIO(stdin_payload)), redirect_stdout(out):
            code = cli_main(
                [
                    "hook", "session-start", "--adapter", "antigravity", "--vault", str(self.vault),
                    "--project", "metis", "--bridged",
                ]
            )
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        ctx = data["injectSteps"][0]["systemMessage"]["systemMessage"]
        self.assertIn("[project: metis]", ctx)
        self.assertNotIn("PRIVATE_PROJECT_MARKER", ctx)


if __name__ == "__main__":
    unittest.main()
