"""Unit tests for existing-vault adoption (`metis init --adopt`) and zero-write `--dry-run`."""

from __future__ import annotations

import hashlib
import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, load_config
from metis.onboarding import (
    METIS_BLOCK_END,
    METIS_BLOCK_START,
    OnboardingAnswers,
    collect_interactive_answers,
    discover_vault_layout,
    initialize_vault,
    merge_marked_metis_block,
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, str]]:
    if not root.exists():
        return {}
    snap: dict[str, tuple[str, int, str]] = {".": ("dir", 0, "")}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        if item.is_dir():
            snap[rel] = ("dir", 0, "")
        else:
            raw = item.read_bytes()
            snap[rel] = ("file", len(raw), hashlib.sha256(raw).hexdigest())
    return snap


class TestAdoptAndDryRun(unittest.TestCase):
    def test_adopt_dry_run_makes_zero_writes_and_discovers_obsidian_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "ObsidianBrain"
            _write(vault / ".obsidian" / "app.json", '{"theme": "obsidian"}\n')
            _write(vault / ".git" / "HEAD", "ref: refs/heads/main\n")
            _write(vault / "00-Inbox" / "web-clip.md", "# Web Clip\nSaved article.\n")
            _write(vault / "Wiki" / "graph.md", "# Graph\nKnowledge note.\n")
            _write(vault / "Notes" / "misc.md", "# Misc\nExisting note.\n")
            _write(vault / "Private" / "diary.md", "# Diary\nTop secret.\n")
            _write(vault / "Projects" / "alpha.md", "# Alpha\n")
            _write(vault / "Daily" / "2026-12-01.md", "# Daily\n")
            _write(vault / "Archive" / "old.md", "# Old\n")
            _write(vault / "AGENTS.md", "# My Custom Agent Rules\nKeep me intact.\n")
            _write(vault / "CLAUDE.md", "# My Custom Claude Rules\nKeep me intact too.\n")

            before = _snapshot_tree(vault)

            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(
                    [
                        "init",
                        "--vault",
                        str(vault),
                        "--non-interactive",
                        "--adopt",
                        "--dry-run",
                        "--adapter",
                        "codex",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            # Zero bytes modified anywhere on disk!
            self.assertEqual(_snapshot_tree(vault), before)

            data = json.loads(out.getvalue())
            self.assertTrue(data["dry_run"])
            self.assertTrue(data["adopt"])
            self.assertTrue(data["has_obsidian"])
            self.assertEqual(data["discovered_paths"]["inbox"], "00-Inbox")
            self.assertEqual(data["discovered_paths"]["wiki"], "Wiki")
            self.assertEqual(data["discovered_paths"]["private"], "Private")
            self.assertEqual(data["discovered_paths"]["projects"], "Projects")
            self.assertEqual(data["discovered_paths"]["stream"], "Daily")
            self.assertEqual(data["discovered_paths"]["archive"], "Archive")
            self.assertIn("config.toml", data["created_files"])
            self.assertIn("AGENTS.md", data["updated_files"])
            self.assertIn("CLAUDE.md", data["updated_files"])
            self.assertEqual(data["installed_hooks"], [".codex/hooks.json", ".codex/config.toml"])

            # Text mode `--dry-run` also writes zero bytes and shows readable plan.
            out_txt = io.StringIO()
            with redirect_stdout(out_txt):
                rc_txt = cli_main(
                    [
                        "init",
                        "--vault",
                        str(vault),
                        "--non-interactive",
                        "--adopt",
                        "--dry-run",
                        "--adapter",
                        "none",
                    ]
                )
            self.assertEqual(rc_txt, 0)
            self.assertEqual(_snapshot_tree(vault), before)
            self.assertIn("[DRY RUN", out_txt.getvalue())
            self.assertIn("00-Inbox", out_txt.getvalue())

            # Fresh non-existent vault with `--dry-run` does not even create the root directory.
            nonexistent = Path(tmp) / "never-created"
            res_fresh = initialize_vault(
                nonexistent,
                OnboardingAnswers(vault_name="Ghost", adapters=("antigravity",)),
                dry_run=True,
            )
            self.assertTrue(res_fresh.dry_run)
            self.assertFalse(nonexistent.exists())

    def test_adopt_live_preserves_existing_files_and_integrates_marked_blocks_idempotently(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "ExistingVault"
            obs_file = _write(vault / ".obsidian" / "workspace.json", '{"main": true}\n')
            inbox_note = _write(vault / "00-Inbox" / "clip.md", "# Clip\nUntouched content.\n")
            notes_note = _write(vault / "Notes" / "evergreen.md", "# Evergreen\nMy knowledge.\n")
            private_note = _write(vault / "Private" / "secret.md", "# Secret\nNever touch.\n")
            agents_path = _write(vault / "AGENTS.md", "# User Rules\nAlways keep this top section.\n")
            claude_path = _write(vault / "CLAUDE.md", "# Claude Local Notes\nCustom instructions.\n")

            # Live adopt #1
            out1 = io.StringIO()
            with redirect_stdout(out1):
                rc1 = cli_main(
                    [
                        "init",
                        "--vault",
                        str(vault),
                        "--non-interactive",
                        "--adopt",
                        "--name",
                        "AdoptedBrain",
                        "--language",
                        "tr",
                        "--adapter",
                        "none",
                        "--json",
                    ]
                )
            self.assertEqual(rc1, 0)
            data1 = json.loads(out1.getvalue())
            self.assertFalse(data1["dry_run"])
            self.assertTrue(data1["adopt"])
            self.assertIn("AGENTS.md", data1["updated_files"])
            self.assertIn("CLAUDE.md", data1["updated_files"])

            # Existing vault files and `.obsidian/` are 100% untouched!
            self.assertEqual(obs_file.read_text(encoding="utf-8"), '{"main": true}\n')
            self.assertEqual(inbox_note.read_text(encoding="utf-8"), "# Clip\nUntouched content.\n")
            self.assertEqual(notes_note.read_text(encoding="utf-8"), "# Evergreen\nMy knowledge.\n")
            self.assertEqual(private_note.read_text(encoding="utf-8"), "# Secret\nNever touch.\n")

            # Generated config.toml maps discovered paths (`Notes` -> wiki, `00-Inbox` -> inbox, `Private` -> private).
            cfg = load_config(vault, require_file=True)
            self.assertEqual(cfg.paths.inbox, "00-Inbox")
            self.assertEqual(cfg.paths.wiki, "Notes")
            self.assertEqual(cfg.paths.private, "Private")

            # Existing AGENTS.md & CLAUDE.md preserve user content + append marked Metis block.
            agents_text = agents_path.read_text(encoding="utf-8")
            self.assertIn("# User Rules\nAlways keep this top section.", agents_text)
            self.assertIn(METIS_BLOCK_START, agents_text)
            self.assertIn(METIS_BLOCK_END, agents_text)
            self.assertIn("`00-Inbox/`", agents_text)
            self.assertIn("`Private/`", agents_text)
            self.assertIn("`Notes/index.md`", agents_text)

            claude_text = claude_path.read_text(encoding="utf-8")
            self.assertIn("# Claude Local Notes\nCustom instructions.", claude_text)
            self.assertIn(f"{METIS_BLOCK_START}\n@AGENTS.md\n{METIS_BLOCK_END}", claude_text)

            # Live adopt #2 is 100% idempotent (zero duplicate markers, zero changes).
            agents_before_2 = agents_path.read_bytes()
            claude_before_2 = claude_path.read_bytes()
            config_before_2 = (vault / CONFIG_FILENAME).read_bytes()

            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = cli_main(
                    [
                        "init",
                        "--vault",
                        str(vault),
                        "--non-interactive",
                        "--adopt",
                        "--name",
                        "AdoptedBrain",
                        "--language",
                        "tr",
                        "--adapter",
                        "none",
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)
            data2 = json.loads(out2.getvalue())
            self.assertEqual(data2["updated_files"], [])
            self.assertIn("config.toml", data2["skipped_files"])
            self.assertIn("AGENTS.md", data2["skipped_files"])
            self.assertIn("CLAUDE.md", data2["skipped_files"])
            self.assertEqual(agents_path.read_bytes(), agents_before_2)
            self.assertEqual(claude_path.read_bytes(), claude_before_2)
            self.assertEqual((vault / CONFIG_FILENAME).read_bytes(), config_before_2)

    def test_merge_marked_metis_block_edge_cases(self) -> None:
        # 1. Preserves CRLF and ignores markers inside fenced code blocks.
        existing = (
            "# Docs\r\n"
            "```md\r\n"
            "<!-- metis:start -->\r\n"
            "example\r\n"
            "<!-- metis:end -->\r\n"
            "```\r\n"
        )
        merged, action = merge_marked_metis_block(existing, "Real Metis Rules\n")
        self.assertEqual(action, "appended")
        self.assertIn("\r\n", merged)
        self.assertIn("example\r\n", merged)
        self.assertIn(f"{METIS_BLOCK_START}\r\nReal Metis Rules\r\n{METIS_BLOCK_END}\r\n", merged)

        # Updating existing marked block replaces ONLY inside markers and preserves text before & after.
        with_footer = merged + "\r\n# User Footer\r\nKeep footer.\r\n"
        updated, action2 = merge_marked_metis_block(with_footer, "Updated Rules v2\n")
        self.assertEqual(action2, "updated")
        self.assertIn("Updated Rules v2", updated)
        self.assertNotIn("Real Metis Rules", updated)
        self.assertIn("# User Footer\r\nKeep footer.", updated)

        # Unchanged block returns `"unchanged"`.
        same, action3 = merge_marked_metis_block(updated, "Updated Rules v2\n")
        self.assertEqual(action3, "unchanged")
        self.assertEqual(same, updated)

        # CLAUDE.md already importing `@AGENTS.md` stays unchanged.
        claude_same, c_action = merge_marked_metis_block("@AGENTS.md\n", "@AGENTS.md\n", filename="CLAUDE.md")
        self.assertEqual(c_action, "unchanged")
        self.assertEqual(claude_same, "@AGENTS.md\n")

        # Malformed single/unmatched marker raises ValueError (fail-closed!).
        with self.assertRaises(ValueError):
            merge_marked_metis_block("# Broken\n<!-- metis:start -->\nno end\n", "Rules")

    def test_interactive_onboarding_prompts_adapters_when_omitted_and_respects_explicit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / "00-Inbox" / "a.md", "# A\n")
            _write(vault / "Private" / "p.md", "# P\n")

            # Omitted `--adapter` -> prompts user for adapters (including codex & hermes).
            prompts_seen: list[str] = []
            replies = iter(["MyOS", "Neo", "tr", "", "", "", "codex, hermes", "n"])

            def fake_input(prompt: str) -> str:
                prompts_seen.append(prompt)
                return next(replies)

            answers = collect_interactive_answers(
                vault,
                input_fn=fake_input,
                print_fn=lambda _m: None,
                explicit_adapters=None,
                adopt=True,
            )
            self.assertTrue(any("codex, hermes" in p for p in prompts_seen))
            self.assertEqual(answers.adapters, ("codex", "hermes"))
            self.assertIsNotNone(answers.paths)
            assert answers.paths is not None
            self.assertEqual(answers.paths.inbox, "00-Inbox")
            self.assertEqual(answers.paths.private, "Private")

            # Explicit `--adapter` -> skips adapter question and honors explicit value.
            prompts_seen_2: list[str] = []
            replies_2 = iter(["MyOS", "Neo", "en", "", "", "", "n"])
            answers_2 = collect_interactive_answers(
                vault,
                input_fn=lambda p: (prompts_seen_2.append(p), next(replies_2))[1],
                print_fn=lambda _m: None,
                explicit_adapters=("claude",),
            )
            self.assertFalse(any("Install hooks for adapters" in p for p in prompts_seen_2))
            self.assertEqual(answers_2.adapters, ("claude",))

            # Discovery ignores hidden dot-folders like `.obsidian`.
            _write(vault / ".obsidian" / "app.json", "{}\n")
            disc = discover_vault_layout(vault)
            self.assertTrue(disc.has_obsidian)
            self.assertNotIn(".obsidian", disc.existing_dirs)

    def test_adopt_bug_hunter_regressions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1. Repeated `--adopt` when AGENTS.md did NOT exist initially must NOT duplicate AGENTS.md!
            vault = Path(tmp) / "NoInitialAgents"
            _write(vault / ".obsidian" / "app.json", "{}\n")
            _write(vault / "00-Inbox" / "note.md", "# Note\n")

            res1 = initialize_vault(vault, OnboardingAnswers(vault_name="Obs", adapters=()), adopt=True)
            self.assertIn("AGENTS.md", res1.created_files)
            agents_v1 = (vault / "AGENTS.md").read_text(encoding="utf-8")

            res2 = initialize_vault(vault, OnboardingAnswers(vault_name="Obs", adapters=()), adopt=True)
            self.assertEqual(res2.updated_files, ())
            self.assertIn("AGENTS.md", res2.skipped_files)
            self.assertEqual((vault / "AGENTS.md").read_text(encoding="utf-8"), agents_v1)
            # Preserved config.toml reports empty discovered_paths (no misleading mismatch).
            self.assertEqual(res2.discovered_paths, {})

            # 2. Existing multiline HTML comment with stray ``` must NOT hide real Metis markers.
            tricky = (
                "# Header\n"
                "<!-- comment with stray fence\n"
                "```\n"
                "-->\n\n"
                f"{METIS_BLOCK_START}\nOld Rules\n{METIS_BLOCK_END}\n"
            )
            merged, action = merge_marked_metis_block(tricky, "New Rules\n")
            self.assertEqual(action, "updated")
            self.assertEqual(merged.count(METIS_BLOCK_START), 1)
            self.assertIn("New Rules", merged)
            self.assertNotIn("Old Rules", merged)

            # 3. Symlink/junction at AGENTS.md fails closed (never reads/writes through symlink).
            sym_vault = Path(tmp) / "SymVault"
            _write(sym_vault / "AGENTS.md", "# User\n")
            agents_target = (sym_vault / "AGENTS.md").resolve()
            with mock.patch(
                "metis.onboarding._is_link_or_junction",
                side_effect=lambda p: p.resolve() == agents_target,
            ):
                with self.assertRaises(ValueError):
                    initialize_vault(
                        sym_vault,
                        OnboardingAnswers(vault_name="Sym", adapters=()),
                        adopt=True,
                        dry_run=True,
                    )

            # 4. File colliding with expected directory fails in BOTH dry-run and live mode.
            bad_vault = Path(tmp) / "FileCollision"
            _write(bad_vault / "mind", "not a directory\n")
            with self.assertRaises(ValueError):
                initialize_vault(
                    bad_vault,
                    OnboardingAnswers(vault_name="Bad", adapters=()),
                    dry_run=True,
                )

            # 5. Control chars / newline in vault_name render valid TOML cleanly.
            ctrl_vault = Path(tmp) / "CtrlVault"
            initialize_vault(
                ctrl_vault,
                OnboardingAnswers(vault_name="My\nBrain\t1", adapters=()),
            )
            cfg_ctrl = load_config(ctrl_vault, require_file=True)
            self.assertEqual(cfg_ctrl.vault_name, "My\nBrain\t1")


if __name__ == "__main__":
    unittest.main()
