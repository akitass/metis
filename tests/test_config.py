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
    DEFAULT_COMPACT_ARCHIVE_DIR,
    DEFAULT_COMPACT_ARCHIVE_SUBDIR,
    DEFAULT_DECISIONS_MAX_CHARS,
    DEFAULT_DECISIONS_MAX_ENTRIES,
    DEFAULT_HANDOFF_MAX_CHARS,
    DEFAULT_HANDOFF_MAX_ENTRIES,
    DEFAULT_MAX_TOKENS,
    DEFAULT_MEMORY_MAX_CHARS,
    DEFAULT_MEMORY_MAX_ENTRIES,
    DEFAULT_PRE_INVOCATION_MAX_TOKENS,
    DEFAULT_STATE_MAX_CHARS,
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
            self.assertEqual(cfg.compact.handoff_max_entries, DEFAULT_HANDOFF_MAX_ENTRIES)
            self.assertEqual(cfg.compact.memory_max_entries, DEFAULT_MEMORY_MAX_ENTRIES)
            self.assertEqual(
                cfg.compact.decisions_max_entries,
                DEFAULT_DECISIONS_MAX_ENTRIES,
            )
            self.assertEqual(cfg.compact.state_max_chars, DEFAULT_STATE_MAX_CHARS)
            self.assertEqual(cfg.compact.handoff_max_chars, DEFAULT_HANDOFF_MAX_CHARS)
            self.assertEqual(cfg.compact.memory_max_chars, DEFAULT_MEMORY_MAX_CHARS)
            self.assertEqual(cfg.compact.decisions_max_chars, DEFAULT_DECISIONS_MAX_CHARS)
            self.assertEqual(cfg.compact.stream_keep_days, DEFAULT_STREAM_KEEP_DAYS)
            self.assertEqual(
                cfg.compact.archive_dir,
                DEFAULT_COMPACT_ARCHIVE_DIR,
            )
            self.assertEqual(cfg.compact.archive_subdir, "")
            self.assertEqual(
                cfg.compact_archive_dir,
                (vault / "mind" / "archive").resolve(),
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
            paths=VaultPaths(mind="core", inbox="00-inbox"),
        )
        parsed = tomllib.loads(rendered)
        self.assertEqual(parsed["vault"]["name"], "DemoVault")
        self.assertEqual(parsed["vault"]["language"], "tr")
        self.assertEqual(parsed["assistant"]["name"], "Atlas")
        self.assertEqual(parsed["paths"]["inbox"], "00-inbox")
        self.assertEqual(
            parsed["proposals"]["protected_files"],
            ["core/profile.md", "core/decisions.md"],
        )
        self.assertEqual(parsed["retrieval"]["max_tokens"], DEFAULT_MAX_TOKENS)
        self.assertEqual(
            parsed["retrieval"]["pre_invocation_max_tokens"],
            DEFAULT_PRE_INVOCATION_MAX_TOKENS,
        )
        self.assertEqual(parsed["compact"]["state_max_entries"], DEFAULT_STATE_MAX_ENTRIES)
        self.assertEqual(parsed["compact"]["handoff_max_entries"], DEFAULT_HANDOFF_MAX_ENTRIES)
        self.assertEqual(parsed["compact"]["memory_max_entries"], DEFAULT_MEMORY_MAX_ENTRIES)
        self.assertEqual(
            parsed["compact"]["decisions_max_entries"],
            DEFAULT_DECISIONS_MAX_ENTRIES,
        )
        self.assertEqual(parsed["compact"]["state_max_chars"], DEFAULT_STATE_MAX_CHARS)
        self.assertEqual(parsed["compact"]["handoff_max_chars"], DEFAULT_HANDOFF_MAX_CHARS)
        self.assertEqual(parsed["compact"]["memory_max_chars"], DEFAULT_MEMORY_MAX_CHARS)
        self.assertEqual(parsed["compact"]["decisions_max_chars"], DEFAULT_DECISIONS_MAX_CHARS)
        self.assertIn("0 = disabled", rendered)
        self.assertEqual(parsed["compact"]["stream_keep_days"], DEFAULT_STREAM_KEEP_DAYS)
        self.assertEqual(parsed["compact"]["archive_dir"], "core/archive")
        self.assertNotIn("archive_subdir", parsed["compact"])
        self.assertEqual(parsed_empty["compact"]["archive_dir"], "mind/archive")

        with tempfile.TemporaryDirectory() as tmp:
            vault_rt = Path(tmp) / "roundtrip"
            vault_rt.mkdir()
            (vault_rt / CONFIG_FILENAME).write_text(rendered, encoding="utf-8")
            cfg_rt = load_config(vault_rt, require_file=True)
            self.assertEqual(cfg_rt.compact.archive_dir, "core/archive")
            self.assertEqual(cfg_rt.compact_archive_dir, (vault_rt / "core" / "archive").resolve())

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

            for key in ("archive_dir", "archive_subdir"):
                abs_subdir = (Path(tmp) / "outside").resolve().as_posix()
                for bad_subdir in ("../escape", "sub/../escape", ".", "/root", abs_subdir, ""):
                    (vault / CONFIG_FILENAME).write_text(
                        f'[compact]\n{key} = "{bad_subdir}"\n',
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_config(vault)
                for bad_type in ("123", "true"):
                    (vault / CONFIG_FILENAME).write_text(
                        f"[compact]\n{key} = {bad_type}\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError):
                        load_config(vault)

    def test_compact_archive_dir_defaults_custom_mind_and_legacy_precedence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()

            # 1) Custom paths.mind without explicit archive_dir dynamically resolves <mind>/archive.
            (vault / CONFIG_FILENAME).write_text('[paths]\nmind = "core"\n', encoding="utf-8")
            cfg_mind = load_config(vault, require_file=True)
            self.assertEqual(cfg_mind.compact.archive_dir, "")
            self.assertEqual(cfg_mind.compact.archive_subdir, "")
            self.assertEqual(cfg_mind.compact_archive_dir, (vault / "core" / "archive").resolve())

            # 2) Explicit [compact].archive_dir resolves relative to vault root.
            (vault / CONFIG_FILENAME).write_text(
                '[compact]\narchive_dir = "custom/history"\n',
                encoding="utf-8",
            )
            cfg_explicit = load_config(vault, require_file=True)
            self.assertEqual(cfg_explicit.compact.archive_dir, "custom/history")
            self.assertEqual(cfg_explicit.compact_archive_dir, (vault / "custom" / "history").resolve())

            # 3) Legacy config with archive_subdir (without archive_dir) keeps resolving under paths.archive.
            for legacy_sub in (DEFAULT_COMPACT_ARCHIVE_SUBDIR, "vault-history"):
                (vault / CONFIG_FILENAME).write_text(
                    f'[compact]\narchive_subdir = "{legacy_sub}"\n',
                    encoding="utf-8",
                )
                cfg_legacy = load_config(vault, require_file=True)
                self.assertEqual(cfg_legacy.compact.archive_dir, "")
                self.assertEqual(cfg_legacy.compact.archive_subdir, legacy_sub)
                self.assertEqual(
                    cfg_legacy.compact_archive_dir,
                    (vault / "04-archive" / legacy_sub).resolve(),
                )

            # 4) When both archive_dir and legacy archive_subdir are set, archive_dir wins.
            (vault / CONFIG_FILENAME).write_text(
                '[compact]\narchive_dir = "custom/history"\narchive_subdir = "compacted"\n',
                encoding="utf-8",
            )
            cfg_both = load_config(vault, require_file=True)
            self.assertEqual(cfg_both.compact.archive_dir, "custom/history")
            self.assertEqual(cfg_both.compact.archive_subdir, "compacted")
            self.assertEqual(cfg_both.compact_archive_dir, (vault / "custom" / "history").resolve())

    def test_protected_files_defaults_custom_overrides_and_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()

            # 1) Missing config.toml -> defaults to mind/profile.md and mind/decisions.md.
            cfg_default = load_config(vault)
            self.assertEqual(cfg_default.protected_files, ("mind/profile.md", "mind/decisions.md"))
            self.assertEqual(
                cfg_default.protected_file_paths,
                (cfg_default.profile_file, cfg_default.decisions_file),
            )

            # 2) Legacy v0.3.0 config with custom mind paths and no [proposals] table stays compatible.
            (vault / CONFIG_FILENAME).write_text(
                '[paths]\nmind = "brain"\n[mind_files]\nprofile = "me.md"\ndecisions = "adr.md"\n',
                encoding="utf-8",
            )
            cfg_legacy = load_config(vault, require_file=True)
            self.assertEqual(cfg_legacy.protected_files, ("brain/me.md", "brain/adr.md"))

            # 3) Explicit custom protected_files including mind/memory.md and arbitrary relative path.
            (vault / CONFIG_FILENAME).write_text(
                "\n".join(
                    [
                        "[proposals]",
                        'protected_files = ["mind/profile.md", "mind/decisions.md", "mind/memory.md", "wiki/charter.md", "./mind/memory.md"]',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg_custom = load_config(vault, require_file=True)
            self.assertEqual(
                cfg_custom.protected_files,
                ("mind/profile.md", "mind/decisions.md", "mind/memory.md", "wiki/charter.md"),
            )

            # 4) Explicit empty protected_files = [] is honored (not replaced with defaults).
            (vault / CONFIG_FILENAME).write_text("[proposals]\nprotected_files = []\n", encoding="utf-8")
            cfg_empty = load_config(vault, require_file=True)
            self.assertEqual(cfg_empty.protected_files, ())
            self.assertEqual(cfg_empty.protected_file_paths, ())

            # 5) Invalid traversal, absolute paths, directories, self-protection, private/hidden,
            #    non-.md, NTFS ADS, empty strings, or non-list values raise ConfigError.
            (vault / "wiki").mkdir(exist_ok=True)
            (vault / "wiki" / "dir.md").mkdir(exist_ok=True)
            abs_file = (Path(tmp) / "outside.md").resolve().as_posix()
            for bad_toml in (
                '[proposals]\nprotected_files = ["../outside.md"]\n',
                f'[proposals]\nprotected_files = ["{abs_file}"]\n',
                '[proposals]\nprotected_files = [""]\n',
                '[proposals]\nprotected_files = "mind/profile.md"\n',
                '[proposals]\nprotected_files = ["wiki"]\n',
                '[proposals]\nprotected_files = ["wiki/dir.md"]\n',
                '[proposals]\nprotected_files = ["mind/proposals.md"]\n',
                '[proposals]\nprotected_files = ["private/secret.md"]\n',
                '[proposals]\nprotected_files = [".obsidian/app.md"]\n',
                '[proposals]\nprotected_files = ["config.toml"]\n',
                '[proposals]\nprotected_files = ["wiki/a.md:stream.md"]\n',
            ):
                (vault / CONFIG_FILENAME).write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError, msg=f"Should reject: {bad_toml}"):
                    load_config(vault, require_file=True)

            # 6) `metis config` CLI JSON exposes configured `protected_files`.
            import io
            import json
            from contextlib import redirect_stdout
            from metis.__main__ import main as cli_main

            (vault / CONFIG_FILENAME).write_text(
                '[proposals]\nprotected_files = ["mind/profile.md", "mind/memory.md"]\n',
                encoding="utf-8",
            )
            out_cfg = io.StringIO()
            with redirect_stdout(out_cfg):
                rc_cfg = cli_main(["config", "--vault", str(vault), "--strict"])
            self.assertEqual(rc_cfg, 0)
            self.assertEqual(
                json.loads(out_cfg.getvalue())["protected_files"],
                ["mind/profile.md", "mind/memory.md"],
            )

    def test_optional_wiki_index_allows_empty_and_preserves_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()

            # Default remains "index.md" when omitted.
            cfg_default = load_config(vault)
            self.assertEqual(cfg_default.wiki_files.index, "index.md")
            self.assertEqual(cfg_default.wiki_index_file, (vault / "wiki" / "index.md").resolve())

            # Explicit empty or whitespace-only string disables wiki index.
            for raw_val in ('""', '"   "'):
                (vault / CONFIG_FILENAME).write_text(
                    f"[wiki_files]\nindex = {raw_val}\n",
                    encoding="utf-8",
                )
                cfg_disabled = load_config(vault, require_file=True)
                self.assertEqual(cfg_disabled.wiki_files.index, "")
                self.assertIsNone(cfg_disabled.wiki_index_file)

            # Non-string, traversal, or directory-only values are still rejected.
            for bad_toml in (
                "[wiki_files]\nindex = false\n",
                "[wiki_files]\nindex = 123\n",
                '[wiki_files]\nindex = "../../outside.md"\n',
                '[wiki_files]\nindex = "."\n',
            ):
                (vault / CONFIG_FILENAME).write_text(bad_toml, encoding="utf-8")
                with self.assertRaises(ConfigError, msg=f"Should reject: {bad_toml}"):
                    load_config(vault, require_file=True)

    def test_compact_char_caps_zero_legacy_validation_and_to_dict(self) -> None:
        import io
        import json
        from contextlib import redirect_stdout
        from metis.__main__ import main as cli_main

        self.assertEqual(DEFAULT_HANDOFF_MAX_CHARS, 3200)
        self.assertEqual(DEFAULT_STATE_MAX_CHARS, 3200)
        self.assertEqual(DEFAULT_MEMORY_MAX_CHARS, 4000)
        self.assertEqual(DEFAULT_DECISIONS_MAX_CHARS, 8000)

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()

            # 1) Legacy config.toml with [compact] omitting *_max_chars falls back to defaults.
            (vault / CONFIG_FILENAME).write_text(
                "[compact]\nstate_max_entries = 15\n",
                encoding="utf-8",
            )
            cfg_legacy = load_config(vault, require_file=True)
            self.assertEqual(cfg_legacy.compact.state_max_entries, 15)
            self.assertEqual(cfg_legacy.compact.state_max_chars, DEFAULT_STATE_MAX_CHARS)
            self.assertEqual(cfg_legacy.compact.handoff_max_chars, DEFAULT_HANDOFF_MAX_CHARS)
            self.assertEqual(cfg_legacy.compact.memory_max_chars, DEFAULT_MEMORY_MAX_CHARS)
            self.assertEqual(cfg_legacy.compact.decisions_max_chars, DEFAULT_DECISIONS_MAX_CHARS)

            # 2) Positive overrides and 0 (disabled) are both accepted.
            (vault / CONFIG_FILENAME).write_text(
                "\n".join(
                    [
                        "[compact]",
                        "state_max_chars = 0",
                        "handoff_max_chars = 1600",
                        "memory_max_chars = 0",
                        "decisions_max_chars = 12000",
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            cfg_custom = load_config(vault, require_file=True)
            self.assertEqual(cfg_custom.compact.state_max_chars, 0)
            self.assertEqual(cfg_custom.compact.handoff_max_chars, 1600)
            self.assertEqual(cfg_custom.compact.memory_max_chars, 0)
            self.assertEqual(cfg_custom.compact.decisions_max_chars, 12000)

            # 3) VaultConfig.to_dict() serializes all compact fields cleanly as JSON.
            serialized = json.loads(json.dumps(cfg_custom.to_dict()))
            self.assertEqual(
                serialized["compact"],
                {
                    "state_max_entries": DEFAULT_STATE_MAX_ENTRIES,
                    "handoff_max_entries": DEFAULT_HANDOFF_MAX_ENTRIES,
                    "memory_max_entries": DEFAULT_MEMORY_MAX_ENTRIES,
                    "decisions_max_entries": DEFAULT_DECISIONS_MAX_ENTRIES,
                    "state_max_chars": 0,
                    "handoff_max_chars": 1600,
                    "memory_max_chars": 0,
                    "decisions_max_chars": 12000,
                    "stream_keep_days": DEFAULT_STREAM_KEEP_DAYS,
                    "archive_dir": DEFAULT_COMPACT_ARCHIVE_DIR,
                    "archive_subdir": "",
                },
            )

            # 4) `metis config` CLI command still outputs valid JSON with exit code 0.
            out_cfg = io.StringIO()
            with redirect_stdout(out_cfg):
                rc = cli_main(["config", "--vault", str(vault), "--strict"])
            self.assertEqual(rc, 0)
            cli_payload = json.loads(out_cfg.getvalue())
            self.assertEqual(cli_payload["vault_root"], str(vault.resolve()))
            self.assertEqual(
                cli_payload["compact_archive_dir"],
                str((vault / "mind" / "archive").resolve()),
            )
            self.assertEqual(
                serialized["compact_archive_dir"],
                str((vault / "mind" / "archive").resolve()),
            )

            # 5) Negative, boolean, float, and string values are rejected with ConfigError.
            for key in (
                "state_max_chars",
                "handoff_max_chars",
                "memory_max_chars",
                "decisions_max_chars",
            ):
                for bad_val in ("-1", "-500", "true", "false", "12.5", '"3200"'):
                    (vault / CONFIG_FILENAME).write_text(
                        f"[compact]\n{key} = {bad_val}\n",
                        encoding="utf-8",
                    )
                    with self.assertRaises(ConfigError, msg=f"Should reject {key}={bad_val}"):
                        load_config(vault, require_file=True)

            # 6) Hardened subdir validation rejects control chars, colons, trailing dots/spaces,
            #    and render_default_config_toml normalizes trailing slashes on paths.mind.
            for bad_sub in ('"mind:ads"', '"mind\\u0000x"', '"mind."', '"mind "', '"sub./x"'):
                (vault / CONFIG_FILENAME).write_text(
                    f"[compact]\narchive_dir = {bad_sub}\n",
                    encoding="utf-8",
                )
                with self.assertRaises(ConfigError, msg=f"Should reject archive_dir={bad_sub}"):
                    load_config(vault, require_file=True)

            rendered_slash = render_default_config_toml(paths=VaultPaths(mind="./mind/"))
            self.assertIn('archive_dir = "mind/archive"', rendered_slash)
            self.assertIn('protected_files = ["mind/profile.md", "mind/decisions.md"]', rendered_slash)
            self.assertNotIn("mind//", rendered_slash)


if __name__ == "__main__":
    unittest.main()
