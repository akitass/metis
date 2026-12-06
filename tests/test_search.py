"""Unit tests for tiered retrieval (`wiki/index.md` + out-of-vault SQLite FTS5)."""

from __future__ import annotations

import io
import json
import os
import sqlite3
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.search import (
    estimate_tokens,
    format_search_response,
    index_vault,
    retrieve,
    search_vault,
    truncate_to_tokens,
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestSearch(unittest.TestCase):
    def test_index_lives_outside_vault_and_syncs_incrementally(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            n1 = _write(vault / "wiki" / "fts.md", "# SQLite FTS5\nFast local full-text search.\n")
            n2 = _write(vault / "wiki" / "hooks.md", "# Hooks\nCross-platform Python hooks.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault)
                s1 = index_vault(cfg)
                self.assertEqual((s1.total_indexed, s1.added, s1.updated, s1.removed), (2, 2, 0, 0))

                # DB must exist outside vault, never inside vault.
                self.assertTrue(cfg.search_db_path.is_file())
                with self.assertRaises(ValueError):
                    cfg.search_db_path.resolve().relative_to(vault.resolve())
                self.assertEqual(list(vault.rglob("*.sqlite*")), [])

                # Second sync with no edits -> unchanged.
                s2 = index_vault(cfg)
                self.assertEqual((s2.added, s2.updated, s2.removed, s2.unchanged), (0, 0, 0, 2))

                # Edit n1 and remove n2.
                _write(n1, "# SQLite FTS5\nUpdated content with BM25 ranking.\n")
                n2.unlink()
                s3 = index_vault(cfg)
                self.assertEqual((s3.total_indexed, s3.added, s3.updated, s3.removed), (1, 0, 1, 1))

    def test_privacy_never_indexed_and_purged_when_privatized(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / "private" / "secret.md", "# Vault Secret\nTopSecretToken123\n")
            _write(
                vault / "wiki" / "fm-secret.md",
                "---\nvisibility: private\n---\n# Hidden\nHiddenKeyword456\n",
            )
            mutable = _write(
                vault / "wiki" / "project-x.md",
                "# Project X\nUniqueLaunchCode789\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault)
                stats = index_vault(cfg)
                self.assertEqual(stats.total_indexed, 1)

                # Confirm private notes never entered SQLite at all.
                conn = sqlite3.connect(str(cfg.search_db_path))
                try:
                    paths = [r[0] for r in conn.execute("SELECT path FROM documents")]
                finally:
                    conn.close()
                self.assertEqual(paths, ["wiki/project-x.md"])

                # Initially searchable.
                res1 = search_vault(cfg, "UniqueLaunchCode789")
                self.assertEqual(len(res1.hits), 1)
                self.assertEqual(res1.hits[0].path, "wiki/project-x.md")

                # Mark previously public note as private!
                _write(
                    mutable,
                    "---\nvisibility: private\n---\n# Project X\nUniqueLaunchCode789\n",
                )

                # Even with auto_sync=False (stale DB), defense-in-depth blocks it!
                res_stale = search_vault(cfg, "UniqueLaunchCode789", auto_sync=False)
                self.assertEqual(res_stale.hits, ())

                # On next sync, it is completely purged from SQLite.
                stats2 = index_vault(cfg)
                self.assertEqual(stats2.total_indexed, 0)
                self.assertEqual(stats2.removed, 1)

    def test_turkish_diacritics_prefix_and_punctuation_queries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / "wiki" / "guvenlik.md",
                "---\ntags: [gizlilik, mimari]\n---\n# Öğrenme ve Şifre Politikası\n"
                "Kasa yolları config.toml dosyasından çözülür.\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault)

                # ASCII query matches Turkish diacritics (sifre -> Şifre, ogren -> Öğrenme).
                r1 = search_vault(cfg, "sifre ogren")
                self.assertEqual(len(r1.hits), 1)
                self.assertEqual(r1.hits[0].path, "wiki/guvenlik.md")

                # Punctuation like dots/hyphens/quotes must not break FTS5 syntax.
                r2 = search_vault(cfg, 'config.toml "NOT" OR (broken')
                self.assertEqual(len(r2.hits), 1)

                # Tag match works too.
                r3 = search_vault(cfg, "gizli")
                self.assertEqual(len(r3.hits), 1)

    def test_token_budget_enforced_and_truncates_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            for i in range(6):
                _write(
                    vault / "wiki" / f"doc-{i}.md",
                    f"# Document {i}\n" + ("architecture retrieval knowledge " * 30),
                )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault)
                res = search_vault(cfg, "architecture", max_tokens=60)
                self.assertLessEqual(res.tokens_used, 60)
                self.assertTrue(res.truncated)
                self.assertGreaterEqual(len(res.hits), 1)
                self.assertLess(len(res.hits), 6)
                self.assertIn("truncated", format_search_response(res))

                # Edge case: max_tokens=1 never overshoots budget.
                tiny, was_cut = truncate_to_tokens("a b c d e", 1)
                self.assertTrue(was_cut)
                self.assertLessEqual(estimate_tokens(tiny), 1)

    def test_small_vault_wiki_index_mode_creates_no_db(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / "wiki" / "index.md",
                "# Wiki Catalog\n- [[python]] — Stdlib engineering notes\n- [[brand]] — Brand identity\n",
            )
            _write(vault / "wiki" / "python.md", "# Python\n")
            _write(vault / "wiki" / "brand.md", "# Brand\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault)

                # Auto mode with empty query reads wiki/index.md without creating SQLite DB.
                res = retrieve(cfg, "", mode="auto")
                self.assertEqual(res.strategy, "wiki_index")
                self.assertIn("[[python]]", res.catalog_text)
                self.assertFalse(cfg.search_db_path.exists())

                # Explicit index mode filters catalog lines without creating SQLite DB.
                res_idx = retrieve(cfg, "brand", mode="index")
                self.assertEqual(res_idx.strategy, "wiki_index")
                self.assertIn("[[brand]]", res_idx.catalog_text)
                self.assertNotIn("[[python]]", res_idx.catalog_text)
                self.assertFalse(cfg.search_db_path.exists())

    def test_cli_index_and_search_with_custom_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[paths]\nwiki = 'kb'\n[wiki_files]\nindex = 'catalog.md'\n[retrieval]\nmax_tokens = 300\n",
            )
            _write(vault / "kb" / "catalog.md", "- [[alpha]] — Alpha overview\n")
            _write(vault / "kb" / "alpha.md", "# Alpha\nLocal search engine notes.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                buf1 = io.StringIO()
                with redirect_stdout(buf1):
                    rc1 = cli_main(["index", "--vault", str(vault), "--strict", "--json"])
                self.assertEqual(rc1, 0)
                idx_data = json.loads(buf1.getvalue())
                self.assertEqual(idx_data["total_indexed"], 2)

                buf2 = io.StringIO()
                with redirect_stdout(buf2):
                    rc2 = cli_main(["search", "engine", "--vault", str(vault), "--json"])
                self.assertEqual(rc2, 0)
                srch_data = json.loads(buf2.getvalue())
                self.assertEqual(srch_data["strategy"], "fts5")
                self.assertEqual(srch_data["max_tokens"], 300)
                self.assertEqual(srch_data["hits"][0]["path"], "kb/alpha.md")


if __name__ == "__main__":
    unittest.main()
