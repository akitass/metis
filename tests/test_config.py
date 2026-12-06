"""Unit tests for vault configuration loading, validation, and runtime state paths."""

from __future__ import annotations

import os
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest import mock

from metis.config import (
    CONFIG_FILENAME,
    DEFAULT_COMPACT_ARCHIVE_SUBDIR,
    DEFAULT_DECISIONS_MAX_ENTRIES,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MEMORY_MAX_ENTRIES,
    DEFAULT_PRE_INVOCATION_MAX_TOKENS,
    DEFAULT_STATE_MAX_ENTRIES,
    DEFAULT_STREAM_KEEP_DAYS,
    STATE_DIR_ENV_VAR,
    ConfigError,
    VaultPaths,
    find_vault_root,
    load_config,
    render_default_config_toml,
)


class TestConfig(unittest.TestCase):
    def test_defaults_when_config_file_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            cfg = load_config(vault)

            self.assertEqual(cfg.vault_root, vault.resolve())
            self.assertEqual(cfg.assistant_name, "")
            self.assertEqual(cfg.mind_dir, (vault / "mind").resolve())
            self.assertEqual(cfg.stream_dir, (vault / "stream").resolve())
            self.assertEqual(cfg.wiki_dir, (vault / "wiki").resolve())
            self.assertEqual(cfg.inbox_dir, (vault / "01-inbox").resolve())
            self.assertEqual(cfg.projects_dir, (vault / "02-projects").resolve())
            self.assertEqual(cfg.areas_dir, (vault / "03-areas").resolve())
            self.assertEqual(cfg.archive_dir, (vault / "04-archive").resolve())
            self.assertEqual(cfg.private_dir, (vault / "private").resolve())
            self.assertEqual(cfg.profile_file, (vault / "mind" / "profile.md").resolve())
            self.assertEqual(cfg.proposals_file, (vault / "mind" / "proposals.md").resolve())
            self.assertEqual(cfg.wiki_index_file, (vault / "wiki" / "index.md").resolve())
            self.assertIn("private", cfg.privacy.private_visibility_values)
            self.assertEqual(cfg.retrieval.max_tokens, DEFAULT_MAX_TOKENS)
            self.assertEqual(
                cfg.retrieval.pre_invocation_max_tokens,
                DEFAULT_PRE_INVOCATION_MAX_TOKENS,
            )
            self.assertEqual(cfg.compact.state_max_entries, DEFAULT_STATE_MAX_ENTRIES)
            self.assertEqual(cfg.compact.memory_max_entries, DEFAULT_MEMORY_MAX_ENTRIES)
            self.assertEqual(
                cfg.compact.decisions_max_entries,
                DEFAULT_DECISIONS_MAX_ENTRIES,
            )
            self.assertEqual(cfg.compact.stream_keep_days, DEFAULT_STREAM_KEEP_DAYS)
            self.assertEqual(
                cfg.compact.archive_subdir,
                DEFAULT_COMPACT_ARCHIVE_SUBDIR,
            )
            self.assertEqual(
                cfg.compact_archive_dir,
                (vault / "04-archive" / "compacted").resolve(),
            )

    def test_require_file_raises_when_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ConfigError):
                load_config(tmp, require_file=True)

    def test_partial_overrides_merge_with_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "my-vault"
            vault.mkdir()
            (vault / CONFIG_FILENAME).write_text(
                "\n".join(
                    [
                        "[vault]",
                        'name = "CustomBrain"',
                        'language = "tr"',
                        "",
                        "[assistant]",
                        'name = "Atlas"',
                        "",
                        "[paths]",
                        'inbox = "inbox"',
                        'private = "secret-vault"',
                        "",
                        "[privacy]",
                        'exclude_paths = ["finance", "03-areas/health/private-notes.md"]',
                        'private_visibility_values = ["confidential"]',
                        "",
                        "[retrieval]",
                        "max_tokens = 1500",
                        "pre_invocation_max_tokens = 450",
                    ]
                ),
                encoding="utf-8",
            )

            cfg = load_config(vault, require_file=True)
            self.assertEqual(cfg.vault_name, "CustomBrain")
            self.assertEqual(cfg.language, "tr")
            self.assertEqual(cfg.assistant_name, "Atlas")
            self.assertEqual(cfg.inbox_dir, (vault / "inbox").resolve())
            self.assertEqual(cfg.private_dir, (vault / "secret-vault").resolve())
            # Unspecified paths remain defaults.
            self.assertEqual(cfg.wiki_dir, (vault / "wiki").resolve())
            self.assertEqual(cfg.mind_dir, (vault / "mind").resolve())
            # Hard floor: "private" stays enforced alongside custom visibility values.
            self.assertIn("private", cfg.privacy.private_visibility_values)
            self.assertIn("confidential", cfg.privacy.private_visibility_values)
            self.assertEqual(len(cfg.private_paths), 3)
            self.assertEqual(cfg.retrieval.max_tokens, 1500)
            self.assertEqual(cfg.retrieval.pre_invocation_max_tokens, 450)

    def test_invalid_pre_invocation_max_tokens_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            for bad_val in ("0", "-10", "true"):
                (vault / CONFIG_FILENAME).write_text(
                    f"[retrieval]\npre_invocation_max_tokens = {bad_val}\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError):
                    load_config(vault)

    def test_path_traversal_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / CONFIG_FILENAME).write_text(
                '[paths]\nwiki = "../outside"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(vault)

    def test_absolute_path_in_config_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            abs_dir = (Path(tmp) / "other").resolve().as_posix()
            (vault / CONFIG_FILENAME).write_text(
                f'[paths]\ninbox = "{abs_dir}"\n',
                encoding="utf-8",
            )
            with self.assertRaises(ConfigError):
                load_config(vault)

    def test_invalid_toml_raises_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp)
            (vault / CONFIG_FILENAME).write_text("[paths\ninbox = 'x'", encoding="utf-8")
            with self.assertRaises(ConfigError):
                load_config(vault)

    def test_find_vault_root_walks_upward(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            nested = vault / "02-projects" / "demo"
            nested.mkdir(parents=True)
            (vault / CONFIG_FILENAME).write_text("[vault]\nname = 'Test'\n", encoding="utf-8")
            note = nested / "plan.md"
            note.write_text("# Plan\n", encoding="utf-8")

            self.assertEqual(find_vault_root(nested), vault.resolve())
            self.assertEqual(find_vault_root(note), vault.resolve())

    def test_runtime_state_dir_is_outside_vault(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_base = Path(tmp) / "state-base"
            vault.mkdir()
            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_base)}):
                cfg = load_config(vault)
                state_dir = cfg.runtime_state_dir
                with self.assertRaises(ValueError):
                    state_dir.relative_to(vault.resolve())
                self.assertTrue(str(state_dir).startswith(str(state_base.resolve())))

    def test_runtime_state_dir_inside_vault_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            inside = vault / ".state"
            inside.mkdir(parents=True)
            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(inside)}):
                cfg = load_config(vault)
                with self.assertRaises(ConfigError):
                    _ = cfg.runtime_state_dir

    def test_render_default_config_toml_roundtrip(self) -> None:
        rendered_empty = render_default_config_toml(vault_name="BlankAssistant")
        parsed_empty = tomllib.loads(rendered_empty)
        self.assertEqual(parsed_empty["assistant"]["name"], "")

        rendered = render_default_config_toml(
            vault_name="DemoVault",
            language="tr",
            assistant_name="Atlas",
            paths=VaultPaths(inbox="00-inbox"),
        )
        parsed = tomllib.loads(rendered)
        self.assertEqual(parsed["vault"]["name"], "DemoVault")
        self.assertEqual(parsed["vault"]["language"], "tr")
        self.assertEqual(parsed["assistant"]["name"], "Atlas")
        self.assertEqual(parsed["paths"]["inbox"], "00-inbox")
        self.assertEqual(parsed["retrieval"]["max_tokens"], DEFAULT_MAX_TOKENS)
        self.assertEqual(
            parsed["retrieval"]["pre_invocation_max_tokens"],
            DEFAULT_PRE_INVOCATION_MAX_TOKENS,
        )
        self.assertEqual(parsed["compact"]["state_max_entries"], DEFAULT_STATE_MAX_ENTRIES)
        self.assertEqual(parsed["compact"]["memory_max_entries"], DEFAULT_MEMORY_MAX_ENTRIES)
        self.assertEqual(
            parsed["compact"]["decisions_max_entries"],
            DEFAULT_DECISIONS_MAX_ENTRIES,
        )
        self.assertEqual(parsed["compact"]["stream_keep_days"], DEFAULT_STREAM_KEEP_DAYS)
        self.assertEqual(
            parsed["compact"]["archive_subdir"],
            DEFAULT_COMPACT_ARCHIVE_SUBDIR,
        )

    def test_compact_config_overrides_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            (vault / CONFIG_FILENAME).write_text(
                "\n".join(
                    [
                        "[paths]",
                        'archive = "old-vault"',
                        "[compact]",
                        "state_max_entries = 10",
                        "memory_max_entries = 25",
                        "decisions_max_entries = 30",
                        "stream_keep_days = 7",
                        'archive_subdir = "history/compacted"',
                    ]
                ),
                encoding="utf-8",
            )
            cfg = load_config(vault, require_file=True)
            self.assertEqual(cfg.compact.state_max_entries, 10)
            self.assertEqual(cfg.compact.memory_max_entries, 25)
            self.assertEqual(cfg.compact.decisions_max_entries, 30)
            self.assertEqual(cfg.compact.stream_keep_days, 7)
            self.assertEqual(cfg.compact.archive_subdir, "history/compacted")
            self.assertEqual(
                cfg.compact_archive_dir,
                (vault / "old-vault" / "history" / "compacted").resolve(),
            )

            for key in (
                "state_max_entries",
                "memory_max_entries",
                "decisions_max_entries",
                "stream_keep_days",
            ):
                for bad_val in ("0", "-5", "true"):
                    (vault / CONFIG_FILENAME).write_text(
                        f"[compact]\n{key} = {bad_val}\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_config(vault)

            abs_subdir = (Path(tmp) / "outside").resolve().as_posix()
            for bad_subdir in ("../escape", "sub/../escape", ".", "/root", abs_subdir, ""):
                (vault / CONFIG_FILENAME).write_text(
                    f'[compact]\narchive_subdir = "{bad_subdir}"\n',
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError):
                    load_config(vault)


if __name__ == "__main__":
    unittest.main()
