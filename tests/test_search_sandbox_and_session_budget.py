"""v0.7.1 regression tests: sandbox-safe search (#27), conversational query
sanitization + concept-coverage ranking (#19), and SessionStart budget
redistribution + health warning (#28)."""

from __future__ import annotations

import os
import sqlite3
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from metis import search as search_mod
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.hooks import build_pre_invocation_context, build_session_context
from metis.search import _tokenize_query, estimate_tokens, index_vault, search_vault
from metis.tasks import create_task

FIXED_NOW = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _blocked_open_db(*_args, **_kwargs):
    raise sqlite3.OperationalError("unable to open database file")


def _blocked_permission(*_args, **_kwargs):
    raise PermissionError("sandbox: out-of-vault access denied")


class _VaultCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        root = Path(self._tmp.name)
        self.vault = root / "vault"
        self.state_dir = root / "state"
        _write(self.vault / CONFIG_FILENAME, '[vault]\nname = "SandboxVault"\n')
        env = mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(self.state_dir)})
        env.start()
        self.addCleanup(env.stop)

    def cfg(self):
        return load_config(self.vault, require_file=True)


class TestSandboxSafeSearch(_VaultCase):
    def _write_privacy_fixture(self) -> None:
        _write(self.vault / "wiki" / "public.md", "# Sandbox Retrieval\nSharedKeyword public note.\n")
        _write(self.vault / "private" / "secret.md", "# Secret\nSharedKeyword PrivateLeak111\n")
        _write(
            self.vault / "wiki" / "fm-private.md",
            "---\nvisibility: private\n---\n# Hidden\nSharedKeyword PrivateLeak222\n",
        )

    def test_in_memory_fallback_when_persistent_db_blocked(self) -> None:
        self._write_privacy_fixture()
        cfg = self.cfg()
        with mock.patch.object(search_mod, "_open_db", side_effect=_blocked_open_db):
            resp = search_vault(cfg, "SharedKeyword")
        self.assertIsNone(resp.index_stats)
        self.assertEqual([h.path for h in resp.hits], ["wiki/public.md"])
        rendered = " ".join(f"{h.path} {h.title} {h.snippet}" for h in resp.hits)
        self.assertNotIn("PrivateLeak", rendered)
        self.assertFalse(cfg.search_db_path.exists())

        # Private notes are unreachable even by their unique tokens in `:memory:` mode.
        with mock.patch.object(search_mod, "_open_db", side_effect=_blocked_permission):
            self.assertEqual(search_vault(cfg, "PrivateLeak111").hits, ())
            self.assertEqual(search_vault(cfg, "PrivateLeak222").hits, ())

    def test_readonly_fallback_uses_existing_index_without_writes(self) -> None:
        self._write_privacy_fixture()
        cfg = self.cfg()
        index_vault(cfg)
        db_path = cfg.search_db_path
        before = (db_path.stat().st_mtime_ns, db_path.read_bytes())

        with mock.patch.object(search_mod, "_open_db", side_effect=_blocked_permission), mock.patch.object(
            search_mod, "_open_in_memory_db", side_effect=AssertionError("should use ?mode=ro")
        ):
            resp = search_vault(cfg, "SharedKeyword")
        self.assertEqual([h.path for h in resp.hits], ["wiki/public.md"])
        self.assertEqual((db_path.stat().st_mtime_ns, db_path.read_bytes()), before)

    def test_corrupt_index_falls_back_to_memory(self) -> None:
        self._write_privacy_fixture()
        cfg = self.cfg()
        _write(cfg.search_db_path, "not a sqlite database")
        with mock.patch.object(search_mod, "_open_db", side_effect=_blocked_open_db):
            resp = search_vault(cfg, "SharedKeyword")
        self.assertEqual([h.path for h in resp.hits], ["wiki/public.md"])

    def test_explicit_index_stays_strict(self) -> None:
        self._write_privacy_fixture()
        cfg = self.cfg()
        with mock.patch.object(search_mod, "_open_db", side_effect=_blocked_open_db):
            with self.assertRaises(sqlite3.OperationalError):
                index_vault(cfg)


class TestQuerySanitization(unittest.TestCase):
    def test_apostrophe_suffixes_stopwords_and_short_tokens(self) -> None:
        terms = _tokenize_query(
            "Tamam v0.7.0'dan itibaren yapacağımız geliştirmeler ile başlayalım; "
            "promptları ver geliştirici agent'e atayım"
        )
        joined = " ".join(terms)
        self.assertIn('"agent"*', terms)
        self.assertIn('"v0 7 0"', terms)
        for noise in ('"dan"', '"e"', '"7"', '"0"', '"ile"', '"Tamam"', '"itibaren"'):
            self.assertNotIn(noise, joined)
        self.assertIn('("geliştirmeler"* OR "geliştirme"*)', terms)

        self.assertEqual(_tokenize_query("Claude’a sor"), ['("Claude"* OR "Clau"*)', '"sor"*'])
        self.assertEqual(_tokenize_query("the hooks and a x"), ['"hooks"*'])
        self.assertEqual(_tokenize_query('"ve bir" için'), ['"ve bir"'])

    def test_all_stopwords_or_single_chars_are_kept(self) -> None:
        self.assertEqual(_tokenize_query("ve bir"), ['"ve"*', '"bir"*'])
        self.assertEqual(_tokenize_query("o"), ['"o"'])
        self.assertEqual(_tokenize_query("T-PUB-1"), ['"T PUB 1"'])

    def test_stem_prefix_for_long_words(self) -> None:
        self.assertEqual(_tokenize_query("projesini"), ['("projesini"* OR "proje"*)'])
        self.assertEqual(_tokenize_query("hafızasını"), ['("hafızasını"* OR "hafıza"*)'])
        self.assertEqual(_tokenize_query("hook"), ['"hook"*'])


class TestConceptCoverageRanking(_VaultCase):
    def test_turkish_inflected_noun_matches_root_note(self) -> None:
        _write(self.vault / "wiki" / "proje.md", "# Proje Planı\nProje kapsamı ve takvim.\n")
        _write(self.vault / "wiki" / "other.md", "# Unrelated\nNothing here.\n")
        resp = search_vault(self.cfg(), "projesini")
        self.assertEqual([h.path for h in resp.hits], ["wiki/proje.md"])

    def test_multi_concept_note_outranks_repeated_single_token(self) -> None:
        _write(
            self.vault / "wiki" / "noisy.md",
            "# Agent Log\n" + " ".join(["agent"] * 25) + "\n",
        )
        _write(
            self.vault / "wiki" / "target.md",
            "# Hafıza Mimarisi\nMetis hafıza katmanı, agent oturumları için compact kuralları.\n"
            + "Ek açıklama paragrafı. " * 20
            + "\n",
        )
        cfg = self.cfg()
        resp = search_vault(cfg, "metis hafıza agent zzqunknownword")
        self.assertEqual(resp.hits[0].path, "wiki/target.md")

        ctx = build_pre_invocation_context(
            cfg,
            "Tamam bu agent'e metis hafıza için zzqunknownword ver",
            max_tokens=400,
        )
        self.assertIn("wiki/target.md", ctx)
        if "wiki/noisy.md" in ctx:
            self.assertLess(ctx.index("wiki/target.md"), ctx.index("wiki/noisy.md"))


class TestSessionStartBudget(_VaultCase):
    def _write_mind(self, profile_lines: int) -> None:
        _write(self.vault / "mind" / "rules.md", "# Rules\n- Be concise.\n")
        _write(self.vault / "mind" / "memory.md", "# Memory\n- Core fact.\n")
        body = "\n".join(f"- Profile detail number {i} about preferences." for i in range(profile_lines))
        _write(self.vault / "mind" / "profile.md", f"# Profile\n{body}\n- ProfileEndMarker\n")

    def test_unused_headroom_flows_to_profile(self) -> None:
        self._write_mind(profile_lines=18)
        cfg = self.cfg()
        create_task(cfg, task_id="T-1", title="Ship release", status="active")
        ctx = build_session_context(cfg, max_tokens=600, now=FIXED_NOW)
        self.assertIn("ProfileEndMarker", ctx)
        self.assertIn("## Open Tasks", ctx)
        self.assertNotIn("Health warning", ctx)
        self.assertLessEqual(estimate_tokens(ctx), 600)

    def test_health_warning_on_genuine_truncation(self) -> None:
        self._write_mind(profile_lines=60)
        cfg = self.cfg()
        ctx = build_session_context(cfg, max_tokens=300, now=FIXED_NOW)
        lines = ctx.splitlines()
        pending_idx = next(i for i, ln in enumerate(lines) if ln.startswith("- Pending queue:"))
        self.assertTrue(lines[pending_idx + 1].startswith("- Health warning: truncated: User Profile"))
        self.assertEqual(sum(1 for ln in lines if ln.startswith("- Health warning:")), 1)
        self.assertNotIn("ProfileEndMarker", ctx)
        self.assertLessEqual(estimate_tokens(ctx), 300)

    def test_health_warning_on_compact_overflow_without_writes(self) -> None:
        cards = "\n\n".join(
            f"## 2026-12-{day:02d} 10:00 · claude · s{day:07d}\n- Card {day}." for day in range(1, 13)
        )
        handoff = _write(self.vault / "mind" / "handoff.md", f"# Handoff\n\n{cards}\n")
        before = handoff.read_bytes()
        cfg = self.cfg()
        ctx = build_session_context(cfg, max_tokens=4000, now=FIXED_NOW)
        self.assertIn(
            "- Health warning: compact threshold exceeded: mind/handoff.md (run 'metis maintain')",
            ctx,
        )
        self.assertEqual(handoff.read_bytes(), before)
        self.assertFalse(cfg.compact_archive_dir.exists())

    def test_private_overflow_is_never_reported(self) -> None:
        cards = "\n\n".join(
            f"## 2026-12-{day:02d} 10:00 · claude · s{day:07d}\n- Card {day}." for day in range(1, 13)
        )
        _write(self.vault / "mind" / "handoff.md", f"---\nvisibility: private\n---\n# Handoff\n\n{cards}\n")
        ctx = build_session_context(self.cfg(), max_tokens=4000, now=FIXED_NOW)
        self.assertNotIn("Health warning", ctx)


if __name__ == "__main__":
    unittest.main()
