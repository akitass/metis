"""Tests for non-destructive vault upgrades (`metis upgrade`, #32)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.onboarding import OnboardingAnswers, initialize_vault, render_vault_agents_markdown
from metis.lint import run_lint
from metis.search import retrieve
from metis.upgrade import plan_config_sync, upgrade_vault

FIXED_NOW = datetime(2026, 12, 11, 9, 0, 0)

LEGACY_CONFIG = """# Metis Vault Configuration
# My own comment that must survive.

[vault]
name = "Legacy"
language = "tr"

[paths]
mind = "mind"
archive = "04-archive"

[proposals]
protected_files = ["mind/profile.md"]

[retrieval]
max_tokens = 3500
pre_invocation_max_tokens = 800

[compact]
state_max_entries = 7
archive_dir = "mind/archive"

[hooks]
stream_trace = true
require_checkpoint_on_edit = false
"""


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    """Map every file under `root` to `(bytes, mtime_ns)`."""
    snap: dict[str, tuple[bytes, int]] = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            path = Path(dirpath) / name
            snap[path.relative_to(root).as_posix()] = (path.read_bytes(), path.stat().st_mtime_ns)
    return snap


def _dirs(root: Path) -> set[str]:
    return {Path(d).relative_to(root).as_posix() for d, _s, _f in os.walk(root)}


class UpgradeTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.vault = self.base / "vault"
        self.state = self.base / "state"
        self._env = mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(self.state)})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _init(self, adapters: tuple[str, ...] = ("claude",), python_cmd: str = "custom-python") -> None:
        initialize_vault(
            self.vault,
            OnboardingAnswers(vault_name="Demo", adapters=adapters, python_cmd=python_cmd),
        )

    def _upgrade(self, **kwargs):
        kwargs.setdefault("probe_python", False)
        kwargs.setdefault("now", FIXED_NOW)
        return upgrade_vault(self.vault, **kwargs)

    def _make_legacy_claude_settings(self) -> Path:
        path = self.vault / ".claude" / "settings.json"
        data = json.loads(path.read_text(encoding="utf-8"))
        data["hooks"].pop("PreCompact")  # pre-v0.8.0 contract
        data["hooks"]["Stop"].insert(0, {"matcher": "", "hooks": [{"type": "command", "command": "echo user-stop"}]})
        data["permissions"] = {"allow": ["Bash(ls)"]}
        path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
        return path


class TestUpgradeDryRun(UpgradeTestCase):
    def test_dry_run_writes_zero_bytes(self) -> None:
        self._init(adapters=("claude",))
        (self.vault / CONFIG_FILENAME).write_text(LEGACY_CONFIG, encoding="utf-8")
        self._make_legacy_claude_settings()
        (self.vault / "mind" / "handoff.md").unlink()
        (self.vault / "AGENTS.md").write_text("# Custom guide\n", encoding="utf-8")

        before = _snapshot(self.base)
        before_dirs = _dirs(self.base)
        report = self._upgrade(dry_run=True, refresh_guides=True)

        self.assertEqual(_snapshot(self.base), before)
        self.assertEqual(_dirs(self.base), before_dirs)
        self.assertTrue(report.dry_run)
        self.assertEqual(report.config.action, "updated")
        self.assertIn("hooks.shard_stream_by_device", report.config.added_keys)
        self.assertIn("mind/handoff.md", report.created_files)
        claude = next(h for h in report.hooks if h.adapter == "claude")
        self.assertEqual(claude.action, "updated")
        agents = next(g for g in report.guides if g.file == "AGENTS.md")
        self.assertEqual(agents.status, "refreshed")
        self.assertEqual(agents.backup_path, "04-archive/guides-backup-20261211-090000/AGENTS.md.bak")
        self.assertEqual(report.index["status"], "planned")
        self.assertIn("AGENTS.md", report.planned_files)
        self.assertEqual(report.to_dict()["written_files"], [])

    def test_cli_dry_run_json_writes_nothing(self) -> None:
        self._init(adapters=("antigravity", "claude"))
        (self.vault / CONFIG_FILENAME).write_text(LEGACY_CONFIG, encoding="utf-8")
        before = _snapshot(self.base)
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli_main(["upgrade", "--vault", str(self.vault), "--dry-run", "--json", "--no-python-probe"])
        self.assertEqual(code, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["dry_run"])
        self.assertEqual({h["adapter"] for h in payload["hooks"]}, {"antigravity", "claude"})
        self.assertEqual(_snapshot(self.base), before)

    def test_dry_run_without_config_plans_creation_only(self) -> None:
        (self.vault / ".obsidian").mkdir(parents=True)
        (self.vault / "00-Inbox").mkdir()
        (self.vault / "note.md").write_text("# Note\n", encoding="utf-8")
        before = _snapshot(self.base)
        report = self._upgrade(dry_run=True)
        self.assertEqual(_snapshot(self.base), before)
        self.assertEqual(report.config.action, "created")
        self.assertIsNone(report.doctor["ok"])


class TestConfigSchemaSync(UpgradeTestCase):
    def test_missing_keys_injected_and_user_values_preserved(self) -> None:
        self._init(adapters=())
        config_path = self.vault / CONFIG_FILENAME
        config_path.write_text(LEGACY_CONFIG, encoding="utf-8")

        report = self._upgrade()
        self.assertEqual(report.config.action, "updated")
        new_text = config_path.read_text(encoding="utf-8")

        # Every original line survives, in order (append-only).
        new_lines = iter(new_text.splitlines())
        for line in LEGACY_CONFIG.splitlines():
            self.assertIn(line, new_lines)

        parsed = tomllib.loads(new_text)
        self.assertEqual(parsed["vault"]["language"], "tr")
        self.assertEqual(parsed["retrieval"]["max_tokens"], 3500)
        self.assertEqual(parsed["compact"]["state_max_entries"], 7)
        self.assertEqual(parsed["proposals"]["protected_files"], ["mind/profile.md"])
        self.assertIs(parsed["hooks"]["stream_trace"], True)
        self.assertIs(parsed["hooks"]["require_checkpoint_on_edit"], False)
        # Newly injected keys carry defaults; new sections are appended.
        self.assertIs(parsed["hooks"]["shard_stream_by_device"], False)
        self.assertEqual(parsed["compact"]["memory_max_chars"], 4000)
        self.assertEqual(parsed["verify"]["stale_days"], 14)
        self.assertEqual(parsed["paths"]["inbox"], "01-inbox")
        self.assertIn("verify", report.config.added_sections)
        self.assertIn("# Multi-device sync", new_text)

        cfg = load_config(self.vault, require_file=True)
        self.assertEqual(cfg.retrieval.max_tokens, 3500)
        self.assertEqual(cfg.protected_files, ("mind/profile.md",))

        # Idempotent: a second run changes nothing.
        second = self._upgrade()
        self.assertEqual(second.config.action, "unchanged")
        self.assertEqual(config_path.read_text(encoding="utf-8"), new_text)

    def test_crlf_line_endings_are_preserved(self) -> None:
        self._init(adapters=())
        config_path = self.vault / CONFIG_FILENAME
        config_path.write_bytes(LEGACY_CONFIG.replace("\n", "\r\n").encode("utf-8"))
        self._upgrade()
        raw = config_path.read_bytes()
        self.assertNotIn(b"\n", raw.replace(b"\r\n", b""))
        self.assertIn(b"shard_stream_by_device = false\r\n", raw)

    def test_legacy_archive_subdir_does_not_get_archive_dir(self) -> None:
        text = '[compact]\narchive_subdir = "compacted"\n'
        plan = plan_config_sync(self.base, text)
        self.assertNotIn("compact.archive_dir", plan.added_keys)

    def test_dotted_key_section_is_left_for_manual_edit(self) -> None:
        text = 'hooks.stream_trace = true\n\n[vault]\nname = "X"\n'
        plan = plan_config_sync(self.base, text)
        self.assertEqual(plan.action, "updated")
        self.assertFalse(any(key.startswith("hooks.") for key in plan.added_keys))
        self.assertTrue(any("[hooks]" in w for w in plan.warnings))
        self.assertIs(tomllib.loads(plan.new_text)["hooks"]["stream_trace"], True)

    def test_invalid_toml_is_never_touched(self) -> None:
        plan = plan_config_sync(self.base, "[vault\nname = 1\n")
        self.assertEqual(plan.action, "skipped")
        self.assertIsNone(plan.new_text)

    def test_missing_config_is_generated_from_discovered_layout(self) -> None:
        (self.vault / ".obsidian").mkdir(parents=True)
        (self.vault / "00-Inbox").mkdir()
        (self.vault / "Wiki").mkdir()
        report = self._upgrade()
        self.assertEqual(report.config.action, "created")
        cfg = load_config(self.vault, require_file=True)
        self.assertEqual(cfg.paths.inbox, "00-Inbox")
        self.assertEqual(cfg.paths.wiki, "Wiki")
        self.assertTrue((self.vault / "mind" / "memory.md").is_file())
        self.assertTrue((self.vault / "AGENTS.md").is_file())
        self.assertFalse((self.vault / ".claude").exists())


class TestHookRefresh(UpgradeTestCase):
    def test_only_installed_adapters_are_refreshed(self) -> None:
        self._init(adapters=("claude",))
        settings = self._make_legacy_claude_settings()

        report = self._upgrade()
        self.assertEqual([h.adapter for h in report.hooks], ["claude"])
        self.assertEqual(report.hooks[0].source, "detected")
        data = json.loads(settings.read_text(encoding="utf-8"))
        self.assertIn("PreCompact", data["hooks"])
        self.assertEqual(data["permissions"], {"allow": ["Bash(ls)"]})
        stop_commands = [h["command"] for group in data["hooks"]["Stop"] for h in group["hooks"]]
        self.assertIn("echo user-stop", stop_commands)
        self.assertEqual(sum("metis hook stop" in c for c in stop_commands), 1)
        # The existing Python command is reused.
        self.assertTrue(all(c.startswith("custom-python -P -m metis") for c in stop_commands if "metis" in c))
        for other in (".agents", ".codex", ".hermes"):
            self.assertFalse((self.vault / other).exists(), other)

        second = self._upgrade()
        self.assertEqual(second.hooks[0].action, "unchanged")

    def test_explicit_adapter_and_python_override(self) -> None:
        self._init(adapters=("claude",))
        report = self._upgrade(adapters=("antigravity",), python_cmd="other-python")
        self.assertEqual([h.adapter for h in report.hooks], ["antigravity"])
        self.assertEqual(report.hooks[0].source, "explicit")
        agy = json.loads((self.vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
        self.assertTrue(agy["metis-memory"]["Stop"][0]["command"].startswith("other-python -P -m metis"))

    def test_invalid_json_is_never_overwritten(self) -> None:
        self._init(adapters=("claude",))
        settings = self.vault / ".claude" / "settings.json"
        settings.write_text("{ not json", encoding="utf-8")
        report = self._upgrade(adapters=("claude",))
        self.assertEqual(report.hooks[0].action, "skipped")
        self.assertEqual(settings.read_text(encoding="utf-8"), "{ not json")
        self.assertTrue(any("invalid JSON" in w for w in report.warnings))

    def test_codex_hooks_disabled_by_user_is_respected(self) -> None:
        self._init(adapters=("codex",))
        codex_cfg = self.vault / ".codex" / "config.toml"
        codex_cfg.write_text("[features]\nhooks = false\n", encoding="utf-8")
        report = self._upgrade()
        codex = next(h for h in report.hooks if h.adapter == "codex")
        self.assertEqual(codex.action, "skipped")
        self.assertEqual(codex_cfg.read_text(encoding="utf-8"), "[features]\nhooks = false\n")


class TestGuideRefresh(UpgradeTestCase):
    def test_guides_untouched_without_flag(self) -> None:
        self._init(adapters=())
        agents = self.vault / "AGENTS.md"
        agents.write_text("# My own rules\n", encoding="utf-8")
        report = self._upgrade()
        self.assertEqual(agents.read_text(encoding="utf-8"), "# My own rules\n")
        status = {g.file: g.status for g in report.guides}
        self.assertEqual(status, {"AGENTS.md": "update-available", "CLAUDE.md": "unchanged"})
        self.assertIsNone(report.guides_backup_dir)

    def test_refresh_guides_archives_previous_copy_losslessly(self) -> None:
        self._init(adapters=())
        agents = self.vault / "AGENTS.md"
        original = "# My own rules\r\nKeep this byte-exact: ç ğ ş\r\n".encode("utf-8")
        agents.write_bytes(original)

        report = self._upgrade(refresh_guides=True)
        backup = self.vault / "04-archive" / "guides-backup-20261211-090000" / "AGENTS.md.bak"
        self.assertEqual(report.guides_backup_dir, "04-archive/guides-backup-20261211-090000")
        self.assertEqual(backup.read_bytes(), original)
        cfg = load_config(self.vault, require_file=True)
        self.assertEqual(agents.read_text(encoding="utf-8"), render_vault_agents_markdown(cfg))
        # CLAUDE.md already matches the template: no backup, no rewrite.
        self.assertEqual([p.name for p in backup.parent.iterdir()], ["AGENTS.md.bak"])

        # Refreshing again is a no-op and creates no further backups.
        again = self._upgrade(refresh_guides=True)
        self.assertIsNone(again.guides_backup_dir)
        self.assertEqual(len(list((self.vault / "04-archive").iterdir())), 1)

    def test_refresh_guides_updates_only_marked_block(self) -> None:
        self._init(adapters=())
        agents = self.vault / "AGENTS.md"
        agents.write_text(
            "# Team notes\n\nKeep me.\n\n<!-- metis:start -->\nold metis body\n<!-- metis:end -->\n\nFooter stays.\n",
            encoding="utf-8",
        )
        self._upgrade(refresh_guides=True)
        text = agents.read_text(encoding="utf-8")
        self.assertTrue(text.startswith("# Team notes\n\nKeep me.\n"))
        self.assertTrue(text.rstrip().endswith("Footer stays."))
        self.assertNotIn("old metis body", text)
        self.assertIn("Thinking Partner Guide", text)

    def test_missing_guides_are_created_without_flag(self) -> None:
        self._init(adapters=())
        (self.vault / "CLAUDE.md").unlink()
        report = self._upgrade()
        self.assertEqual((self.vault / "CLAUDE.md").read_text(encoding="utf-8"), "@AGENTS.md\n")
        self.assertEqual({g.file: g.status for g in report.guides}["CLAUDE.md"], "created")


    def test_guide_backups_stay_out_of_search_and_lint(self) -> None:
        self._init(adapters=())
        (self.vault / "AGENTS.md").write_text(
            "# Old guide\n\nSee [[nonexistent-note]] and the unique token zqxwvbackup.\n", encoding="utf-8"
        )
        report = self._upgrade(refresh_guides=True)
        self.assertTrue(report.doctor["ok"], report.doctor)
        cfg = load_config(self.vault, require_file=True)
        self.assertFalse(retrieve(cfg, "zqxwvbackup").hits)
        self.assertFalse(run_lint(cfg).broken_links)


class TestUpgradeIndexAndDoctor(UpgradeTestCase):
    def test_live_upgrade_syncs_index_and_reports_doctor(self) -> None:
        self._init(adapters=("antigravity",))
        report = self._upgrade()
        self.assertEqual(report.index["status"], "synced")
        self.assertIn("ok", report.doctor)
        self.assertTrue(report.doctor["ok"], report.doctor)

    def test_sandboxed_index_failure_is_a_warning(self) -> None:
        self._init(adapters=())
        with mock.patch("metis.upgrade.index_vault", side_effect=PermissionError("sandbox")):
            report = self._upgrade()
        self.assertEqual(report.index["status"], "skipped")
        self.assertTrue(any("Could not sync the search index" in w for w in report.warnings))

    def test_cli_text_output(self) -> None:
        self._init(adapters=("claude",))
        out = io.StringIO()
        with redirect_stdout(out), redirect_stderr(io.StringIO()):
            code = cli_main(["upgrade", "--vault", str(self.vault), "--no-python-probe"])
        self.assertEqual(code, 0)
        self.assertIn("Upgraded Metis vault", out.getvalue())
        self.assertIn("Hooks [claude, detected]", out.getvalue())


class TestBugHunterRegressions(UpgradeTestCase):
    """Regressions found by the isolated v0.10.0 bug-hunter review."""

    def _assert_loads_after_upgrade(self, config_body: str) -> None:
        self.vault.mkdir(parents=True, exist_ok=True)
        (self.vault / CONFIG_FILENAME).write_text(config_body, encoding="utf-8")
        before = load_config(self.vault, require_file=True)
        report = self._upgrade()
        after = load_config(self.vault, require_file=True)  # must not raise
        self.assertEqual(after, before)
        self.assertNotIn("proposals.protected_files", report.config.added_keys)
        self.assertNotIn("compact.archive_dir", report.config.added_keys)

    def test_dynamic_defaults_are_not_pinned_hidden_mind(self) -> None:
        self._assert_loads_after_upgrade('[vault]\nname = "T"\n\n[paths]\nmind = ".brain"\n')

    def test_dynamic_defaults_are_not_pinned_non_md_profile(self) -> None:
        self._assert_loads_after_upgrade('[mind_files]\nprofile = "profile.txt"\n')

    def test_dynamic_defaults_are_not_pinned_private_overlap(self) -> None:
        self._assert_loads_after_upgrade('[privacy]\nexclude_paths = ["mind/profile.md"]\n')

    def test_dynamic_defaults_are_not_pinned_trailing_dot_mind(self) -> None:
        self._assert_loads_after_upgrade('[paths]\nmind = "notes v1."\n')

    def test_missing_keys_use_effective_values_from_original_text(self) -> None:
        # Values come from the text being upgraded, not from defaults of an unrelated config.
        plan = plan_config_sync(self.base, '[vault]\nname = "X"\n')
        self.assertEqual(plan.action, "updated")
        after = tomllib.loads(plan.new_text)
        self.assertEqual(after["vault"]["name"], "X")
        self.assertEqual(after["vault"]["language"], "en")

    def test_mixed_line_endings_are_preserved_per_line(self) -> None:
        text = '[vault]\r\nname = "X"\n\n[hooks]\r\nstream_trace = false'
        plan = plan_config_sync(self.base, text)
        self.assertEqual(plan.action, "updated")
        self.assertTrue(plan.new_text.startswith('[vault]\r\nname = "X"\n'))
        self.assertIn("\n[hooks]\r\nstream_trace = false", plan.new_text)

    def test_bom_is_preserved(self) -> None:
        plan = plan_config_sync(self.base, '\ufeff[vault]\nname = "X"\n')
        self.assertTrue(plan.new_text.startswith('\ufeff[vault]\nname = "X"\n'))

    def test_cli_without_vault_refuses_non_vault_cwd(self) -> None:
        repo = self.base / "repo"
        repo.mkdir()
        cwd = os.getcwd()
        os.chdir(repo)
        try:
            err = io.StringIO()
            with redirect_stderr(err), redirect_stdout(io.StringIO()):
                code = cli_main(["upgrade", "--no-python-probe"])
        finally:
            os.chdir(cwd)
        self.assertEqual(code, 2)
        self.assertIn("No Metis vault", err.getvalue())
        self.assertEqual(list(repo.iterdir()), [])

    def test_bridged_hook_files_are_never_rewritten(self) -> None:
        self._init(adapters=())
        agents = self.vault / ".agents" / "hooks.json"
        agents.parent.mkdir()
        body = json.dumps({"metis-memory": {"Stop": [{"type": "command", "command": "py -m metis hook stop --adapter antigravity --vault \"/v\" --project \"demo\" --bridged"}]}})
        agents.write_text(body, encoding="utf-8")
        report = self._upgrade(adapters=("antigravity",))
        self.assertEqual(report.hooks[0].action, "skipped")
        self.assertEqual(agents.read_text(encoding="utf-8"), body)

    def test_adapter_none_cannot_be_combined(self) -> None:
        self._init(adapters=())
        with redirect_stderr(io.StringIO()) as err, redirect_stdout(io.StringIO()):
            code = cli_main(["upgrade", "--vault", str(self.vault), "--adapter", "none", "claude"])
        self.assertEqual(code, 2)
        self.assertFalse((self.vault / ".claude").exists())

    def test_malformed_guide_markers_skip_guide_and_write_nothing_else_first(self) -> None:
        self._init(adapters=("claude",))
        (self.vault / CONFIG_FILENAME).write_text(LEGACY_CONFIG, encoding="utf-8")
        claude_md = self.vault / "CLAUDE.md"
        claude_md.write_text("My notes\n<!-- metis:start -->\nold\n", encoding="utf-8")
        before = _snapshot(self.base)
        dry = self._upgrade(dry_run=True)
        self.assertEqual(_snapshot(self.base), before)
        self.assertEqual({g.file: g.status for g in dry.guides}["CLAUDE.md"], "skipped")
        live = self._upgrade()
        self.assertEqual(claude_md.read_text(encoding="utf-8"), "My notes\n<!-- metis:start -->\nold\n")
        self.assertEqual(live.config.action, "updated")
        self.assertEqual(live.index["status"], "synced")
        self.assertTrue(any("Malformed Metis marker" in w for w in live.warnings))

    def test_claude_merge_keeps_user_handlers_in_shared_group(self) -> None:
        self._init(adapters=())
        settings = self.vault / ".claude" / "settings.json"
        settings.parent.mkdir()
        settings.write_text(json.dumps({"hooks": {
            "SessionStart": [{"matcher": "", "hooks": [
                {"type": "command", "command": "python -m metis hook session-start --adapter claude"},
                {"type": "command", "command": "node my-own-hook.js"},
            ]}],
            "Stop": [{"matcher": "", "hooks": [
                {"type": "command", "command": "python -m metis hook stop --adapter claude"},
                {"type": "command", "command": "echo 'metis hook done' >> log.txt"},
            ]}],
        }}), encoding="utf-8")
        self._upgrade()
        text = settings.read_text(encoding="utf-8")
        self.assertIn("my-own-hook.js", text)
        self.assertIn("metis hook done", text)
        data = json.loads(text)
        starts = [h["command"] for g in data["hooks"]["SessionStart"] for h in g["hooks"]]
        self.assertEqual(sum("metis hook session-start" in c for c in starts), 1)


if __name__ == "__main__":
    unittest.main()
