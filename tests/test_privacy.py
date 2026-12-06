"""Unit tests for frontmatter parsing and the hard privacy boundary."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from metis.config import CONFIG_FILENAME, load_config
from metis.frontmatter import parse_frontmatter
from metis.privacy import PrivacyGuard


class TestFrontmatter(unittest.TestCase):
    def test_parses_standard_frontmatter_with_quotes_and_comments(self) -> None:
        text = (
            "\ufeff---\r\n"
            'title: "Hello # World"\r\n'
            "visibility: 'private' # sensitive\r\n"
            "tags: [alpha, 'beta']\r\n"
            "draft: false\r\n"
            "---\r\n"
            "# Body\r\n"
        )
        res = parse_frontmatter(text)
        self.assertTrue(res.has_frontmatter)
        self.assertTrue(res.closed)
        self.assertEqual(res.data["title"], "Hello # World")
        self.assertEqual(res.data["visibility"], "private")
        self.assertEqual(res.data["tags"], ["alpha", "beta"])
        self.assertIs(res.data["draft"], False)
        self.assertEqual(res.body.strip(), "# Body")

    def test_parses_block_list(self) -> None:
        text = "---\nvisibility:\n  - internal\n  - private\n---\nBody\n"
        res = parse_frontmatter(text)
        self.assertEqual(res.data["visibility"], ["internal", "private"])

    def test_no_frontmatter_when_dashes_not_on_line_one(self) -> None:
        text = "\n---\nvisibility: private\n---\n"
        res = parse_frontmatter(text)
        self.assertFalse(res.has_frontmatter)
        self.assertEqual(res.data, {})


class TestPrivacyGuard(unittest.TestCase):
    def _make_vault(self, tmp: str, config_text: str | None = None) -> Path:
        vault = Path(tmp) / "vault"
        vault.mkdir()
        if config_text is not None:
            (vault / CONFIG_FILENAME).write_text(config_text, encoding="utf-8")
        return vault

    def test_blocks_default_private_dir_and_nested_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(tmp)
            secret = vault / "private" / "journal" / "diary.md"
            secret.parent.mkdir(parents=True)
            secret.write_text("# My Secret\n", encoding="utf-8")

            public = vault / "wiki" / "python.md"
            public.parent.mkdir(parents=True)
            public.write_text("# Python\n", encoding="utf-8")

            guard = PrivacyGuard(load_config(vault))
            self.assertTrue(guard.is_private_path(secret))
            self.assertTrue(guard.is_private_file(secret))
            self.assertIsNone(guard.read_public_text(secret))

            self.assertFalse(guard.is_private_path(public))
            self.assertFalse(guard.is_private_file(public))
            self.assertEqual(guard.read_public_text(public), "# Python\n")

    def test_blocks_custom_private_dir_and_exclude_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(
                tmp,
                "\n".join(
                    [
                        "[paths]",
                        'private = "vault-secret"',
                        "[privacy]",
                        'exclude_paths = ["03-areas/finance", "03-areas/health.md"]',
                    ]
                ),
            )
            f1 = vault / "vault-secret" / "a.md"
            f2 = vault / "03-areas" / "finance" / "taxes.md"
            f3 = vault / "03-areas" / "health.md"
            f4 = vault / "03-areas" / "brand.md"
            for f in (f1, f2, f3, f4):
                f.parent.mkdir(parents=True, exist_ok=True)
                f.write_text("# Note\n", encoding="utf-8")

            guard = PrivacyGuard(load_config(vault))
            self.assertTrue(guard.is_private_file(f1))
            self.assertTrue(guard.is_private_file(f2))
            self.assertTrue(guard.is_private_file(f3))
            self.assertFalse(guard.is_private_file(f4))

            found = list(guard.iter_public_markdown())
            self.assertEqual(found, [f4.resolve()])

    def test_blocks_frontmatter_visibility_private_variants(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(tmp)
            guard = PrivacyGuard(load_config(vault))

            variants = [
                "---\nvisibility: private\n---\nSecret",
                '---\nVisibility: "PRIVATE"\n---\nSecret',
                "\ufeff---\r\nvisibility: 'private' # do not index\r\n---\r\nSecret",
                "---\nvisibility: [team, private]\n---\nSecret",
                "---\nvisibility:\n  - private\n---\nSecret",
                # Unclosed frontmatter still fails closed:
                "---\nvisibility: private\nno closing fence here",
            ]
            for idx, content in enumerate(variants):
                note = vault / "wiki" / f"secret-{idx}.md"
                note.parent.mkdir(parents=True, exist_ok=True)
                note.write_text(content, encoding="utf-8")
                self.assertTrue(
                    guard.is_private_file(note),
                    msg=f"Expected variant {idx} to be blocked",
                )
                self.assertIsNone(guard.read_public_text(note))

    def test_body_mention_of_visibility_private_is_not_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(tmp)
            note = vault / "wiki" / "privacy-spec.md"
            note.parent.mkdir(parents=True)
            note.write_text(
                "---\nvisibility: public\n---\nDocumenting `visibility: private` rule.\n",
                encoding="utf-8",
            )
            guard = PrivacyGuard(load_config(vault))
            self.assertFalse(guard.is_private_file(note))
            self.assertIsNotNone(guard.read_public_text(note))

    def test_private_floor_cannot_be_disabled_via_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(
                tmp,
                "[privacy]\nprivate_visibility_values = []\n",
            )
            note = vault / "wiki" / "still-private.md"
            note.parent.mkdir(parents=True)
            note.write_text("---\nvisibility: private\n---\nHidden\n", encoding="utf-8")
            guard = PrivacyGuard(load_config(vault))
            self.assertTrue(guard.is_private_file(note))

    def test_iter_public_markdown_skips_hidden_and_binary_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(tmp)
            (vault / ".obsidian").mkdir()
            (vault / ".obsidian" / "workspace.md").write_text("# Hidden\n", encoding="utf-8")
            (vault / ".git").mkdir()
            (vault / ".git" / "COMMIT_EDITMSG.md").write_text("# Git\n", encoding="utf-8")
            (vault / "private").mkdir()
            (vault / "private" / "x.md").write_text("# Private\n", encoding="utf-8")

            wiki = vault / "wiki"
            wiki.mkdir()
            good = wiki / "good.md"
            good.write_text("# Good\n", encoding="utf-8")
            bad_utf8 = wiki / "corrupt.md"
            bad_utf8.write_bytes(b"\xff\xfe\x00\x80")
            fm_priv = wiki / "fm-priv.md"
            fm_priv.write_text("---\nvisibility: private\n---\nNo\n", encoding="utf-8")

            guard = PrivacyGuard(load_config(vault))
            self.assertEqual(list(guard.iter_public_markdown()), [good.resolve()])
            self.assertEqual(list(guard.iter_public_markdown("wiki")), [good.resolve()])
            self.assertEqual(list(guard.iter_public_markdown("private")), [])

    def test_path_outside_vault_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(tmp)
            outside = Path(tmp) / "outside.md"
            outside.write_text("# Outside\n", encoding="utf-8")
            guard = PrivacyGuard(load_config(vault))
            self.assertTrue(guard.is_private_path(outside))
            self.assertTrue(guard.is_private_file(outside))
            self.assertIsNone(guard.read_public_text(outside))

    def test_symlink_into_private_blocked_when_supported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(tmp)
            secret = vault / "private" / "secret.md"
            secret.parent.mkdir(parents=True)
            secret.write_text("# Secret\n", encoding="utf-8")

            link = vault / "wiki" / "alias.md"
            link.parent.mkdir(parents=True)
            try:
                os.symlink(secret, link)
            except (OSError, NotImplementedError):
                self.skipTest("Symlinks require elevated privilege on this OS")

            guard = PrivacyGuard(load_config(vault))
            self.assertTrue(guard.is_private_path(link))
            self.assertTrue(guard.is_private_file(link))
            self.assertEqual(list(guard.iter_public_markdown()), [])

    def test_aliased_ancestor_vault_root_allows_public_and_blocks_private(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as tmp:
            vault = self._make_vault(tmp)
            public = vault / "wiki" / "note.md"
            public.parent.mkdir(parents=True)
            public.write_text("# Public\n", encoding="utf-8")
            secret = vault / "private" / "secret.md"
            secret.parent.mkdir(parents=True)
            secret.write_text("# Secret\n", encoding="utf-8")

            guard = PrivacyGuard(load_config(vault))
            real_resolve = Path.resolve
            resolved_vault = vault.resolve()
            # Simulate an OS alias above vault_root (e.g. macOS /var -> /private/var or Windows 8.3 short path).
            alias_vault = Path(tmp) / "ALIAS~1" / "vault"
            alias_public = alias_vault / "wiki" / "note.md"
            alias_secret = alias_vault / "private" / "secret.md"
            alias_outside = Path(tmp) / "ALIAS~1" / "outside.md"

            def fake_resolve(self_path: Path, *args: object, **kwargs: object) -> Path:
                if self_path == alias_vault:
                    return resolved_vault
                if self_path == alias_public:
                    return public.resolve()
                if self_path == alias_secret:
                    return secret.resolve()
                return real_resolve(self_path, *args, **kwargs)  # type: ignore[arg-type]

            with mock.patch.object(Path, "resolve", fake_resolve):
                self.assertFalse(guard.is_private_path(alias_public))
                self.assertTrue(guard.is_private_path(alias_secret))
                self.assertTrue(guard.is_private_path(alias_outside))


if __name__ == "__main__":
    unittest.main()
