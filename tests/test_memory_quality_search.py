"""Unit tests for v0.6.0 memory quality, rejected proposals, cross-language search, and person aliases."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import metis
from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.distill import append_proposal, collect_distill_bundle, render_distill_prompt
from metis.doctor import run_doctor
from metis.hooks import build_pre_invocation_context, build_session_context
from metis.onboarding import OnboardingAnswers, initialize_vault, render_vault_agents_markdown
from metis.proposals import (
    REJECTED_SECTION_HEADING,
    RejectedProposalError,
    approve_proposal,
    list_proposals,
    reject_proposal,
)
from metis.search import index_vault, retrieve, search_vault


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class TestRejectedProposalsMemory(unittest.TestCase):
    def test_quote_supported_and_secrets_rejected_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            fixed = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

            append_proposal(
                cfg,
                target="profile",
                summary="Prefers direct technical answers",
                quote="Bana doğrudan ve net teknik yanıtlar ver (ğ ş ü ö ç ı İ)",
                now=fixed,
            )
            pending = list_proposals(cfg, status="pending")
            self.assertEqual(len(pending), 1)
            self.assertEqual(
                pending[0].quote,
                "Bana doğrudan ve net teknik yanıtlar ver (ğ ş ü ö ç ı İ)",
            )

            # Approving carries verbatim quote metadata into target note.
            approve_proposal(cfg, pending[0].id, now=fixed)
            profile_text = cfg.profile_file.read_text(encoding="utf-8")
            self.assertIn("Bana doğrudan ve net teknik yanıtlar ver", profile_text)

            # Secret-containing quotes must fail closed without touching proposals.md.
            before = cfg.proposals_file.read_text(encoding="utf-8")
            for bad_quote in (
                "My key is sk-proj-ABCDEF1234567890abcdef",
                "Use ghp_1234567890abcdefghij1234567890",
                "password=mySuperSecretPassword1",
                "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA\n-----END RSA PRIVATE KEY-----",
            ):
                with self.subTest(bad_quote=bad_quote[:24]):
                    with self.assertRaises(ValueError):
                        append_proposal(
                            cfg,
                            target="profile",
                            summary="Should not be added",
                            quote=bad_quote,
                            now=fixed,
                        )
            self.assertEqual(cfg.proposals_file.read_text(encoding="utf-8"), before)

    def test_reject_moves_to_rejected_section_and_blocks_normalized_reproposal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            cfg = load_config(vault)
            fixed = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)

            append_proposal(
                cfg,
                target="profile",
                summary="Prefers long academic essays.",
                quote="Actually no, inferred from one chat",
                now=fixed,
            )
            append_proposal(
                cfg,
                target="decisions",
                summary="Keep zero external dependencies",
                now=fixed,
            )

            first = list_proposals(cfg, status="pending")[0]
            rej = reject_proposal(cfg, first.id, reason="User prefers concise notes", now=fixed)
            self.assertEqual(rej.proposal.status, "rejected")
            self.assertEqual(rej.rejected_at, "2026-12-08")
            self.assertEqual(rej.proposal.rejected_at, "2026-12-08")
            self.assertEqual(rej.proposal.rejected_reason, "User prefers concise notes")

            raw = cfg.proposals_file.read_text(encoding="utf-8")
            self.assertIn(REJECTED_SECTION_HEADING, raw)
            self.assertLess(raw.index("Keep zero external dependencies"), raw.index(REJECTED_SECTION_HEADING))
            self.assertGreater(raw.index("Prefers long academic essays."), raw.index(REJECTED_SECTION_HEADING))

            # Attempting to re-propose same/normalized summary (even via full path target) is blocked!
            for dup_target, dup_summary in (
                ("profile", "Prefers long academic essays."),
                ("profile", "  prefers   long   academic essays! "),
                ("mind/profile.md", "PREFERS LONG ACADEMIC ESSAYS"),
            ):
                with self.subTest(dup_target=dup_target, dup_summary=dup_summary):
                    with self.assertRaises(RejectedProposalError):
                        append_proposal(cfg, target=dup_target, summary=dup_summary, now=fixed)

            # A distinct new pending proposal is inserted cleanly BEFORE `## Rejected`.
            append_proposal(
                cfg,
                target="profile",
                summary="Prefers bulleted executive summaries",
                now=fixed,
            )
            raw_after = cfg.proposals_file.read_text(encoding="utf-8")
            self.assertLess(
                raw_after.index("Prefers bulleted executive summaries"),
                raw_after.index(REJECTED_SECTION_HEADING),
            )
            self.assertEqual(len(list_proposals(cfg, status="pending")), 2)
            self.assertEqual(len(list_proposals(cfg, status="rejected")), 1)

            # Distill prompt surfaces previously rejected proposals so agents do not re-suggest them.
            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                bundle = collect_distill_bundle(cfg)
                prompt = render_distill_prompt(bundle, cfg)
            self.assertIn("Previously Rejected Proposals", prompt)
            self.assertIn("Prefers long academic essays.", prompt)

    def test_cli_proposals_add_and_rejected_duplicate_returns_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'PropCLI'\n")

            out1 = io.StringIO()
            with redirect_stdout(out1):
                rc1 = cli_main(
                    [
                        "proposals",
                        "add",
                        "--vault",
                        str(vault),
                        "--target",
                        "profile",
                        "--summary",
                        "Uses dark mode everywhere",
                        "--quote",
                        "I always use dark mode",
                        "--json",
                    ]
                )
            self.assertEqual(rc1, 0)
            self.assertEqual(json.loads(out1.getvalue())["quote"], "I always use dark mode")

            out2 = io.StringIO()
            with redirect_stdout(out2):
                rc2 = cli_main(
                    [
                        "proposals",
                        "reject",
                        "1",
                        "--reason",
                        "Not true on mobile",
                        "--vault",
                        str(vault),
                        "--json",
                    ]
                )
            self.assertEqual(rc2, 0)
            rej_data = json.loads(out2.getvalue())
            self.assertEqual(rej_data["rejected_reason"], "Not true on mobile")
            self.assertTrue(rej_data["rejected_at"])

            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_dup = cli_main(
                    [
                        "distill",
                        "propose",
                        "--vault",
                        str(vault),
                        "--target",
                        "profile",
                        "--summary",
                        "uses dark mode everywhere!",
                    ]
                )
            self.assertEqual(rc_dup, 2)
            self.assertIn("refusing to re-propose", err_buf.getvalue())


class TestValidityRejectedExclusion(unittest.TestCase):
    def test_validity_rejected_and_legacy_status_rejected_excluded_from_hooks_and_search(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'ValidityVault'\n")
            _write(
                vault / "mind" / "profile.md",
                "---\nvalidity: rejected\n---\n# Profile\nRejectedProfileTokenXYZ\n",
            )
            _write(
                vault / "mind" / "memory.md",
                "---\nstatus: rejected\n---\n# Memory\nLegacyRejectedMemoryXYZ\n",
            )
            _write(
                vault / "mind" / "state.md",
                "# Active State\nActiveStateTokenOK\n",
            )
            _write(
                vault / "wiki" / "bad-inference.md",
                "---\nvalidity: rejected\n---\n# Bad Inference\nSharedTopicAlpha WrongClaim999\n",
            )
            _write(
                vault / "wiki" / "legacy-bad.md",
                "---\nstatus: rejected\n---\n# Legacy Bad\nSharedTopicAlpha LegacyClaim888\n",
            )
            mutable = _write(
                vault / "wiki" / "good-note.md",
                "# Good Note\nSharedTopicAlpha VerifiedFact111\n",
            )
            _write(
                vault / "wiki" / "index.md",
                "- [[bad-inference]]\n- [[legacy-bad]]\n- [[good-note]]\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                # 1. SessionStart excludes validity: rejected & legacy status: rejected mind files.
                ss_ctx = build_session_context(cfg)
                self.assertIn("ActiveStateTokenOK", ss_ctx)
                self.assertNotIn("RejectedProfileTokenXYZ", ss_ctx)
                self.assertNotIn("LegacyRejectedMemoryXYZ", ss_ctx)

                # 2. Default metis search excludes both validity: rejected and status: rejected.
                res = search_vault(cfg, "SharedTopicAlpha")
                self.assertEqual([h.path for h in res.hits], ["wiki/good-note.md"])

                # 3. PreInvocation also excludes rejected notes.
                pi_ctx = build_pre_invocation_context(cfg, "SharedTopicAlpha")
                self.assertIn("wiki/good-note.md", pi_ctx)
                self.assertNotIn("bad-inference.md", pi_ctx)
                self.assertNotIn("legacy-bad.md", pi_ctx)

                # 4. Opt-in include_rejected=True can still inspect rejected notes when requested.
                res_all = search_vault(cfg, "SharedTopicAlpha", include_rejected=True)
                self.assertEqual(len(res_all.hits), 3)

                # 5. Live disk defense-in-depth even when auto_sync=False!
                _write(
                    mutable,
                    "---\nvalidity: rejected\n---\n# Good Note\nSharedTopicAlpha VerifiedFact111\n",
                )
                res_stale = search_vault(cfg, "SharedTopicAlpha", auto_sync=False)
                self.assertEqual(res_stale.hits, ())

                # 6. `metis doctor` stays healthy after syncing index with rejected notes.
                index_vault(cfg)
                doc = run_doctor(cfg, probe_python=False)
                self.assertFalse(doc.has_issues)
                self.assertEqual(doc.search_index.missing_from_index, 0)


class TestCrossLanguageSearchAndPersonAliases(unittest.TestCase):
    def test_cross_language_search_also_merges_without_duplicates_and_honors_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'BilingualVault'\nlanguage = 'en'\nnote_language = 'tr'\n",
            )
            _write(
                vault / "wiki" / "gizlilik.md",
                "# Gizlilik Politikası\nKişisel notlar ve gizlilik sınırı kuralları.\n",
            )
            _write(
                vault / "wiki" / "privacy-en.md",
                "# Privacy Architecture\nStrict privacy boundary rules for local vaults.\n",
            )
            _write(
                vault / "wiki" / "both.md",
                "# Bilingual Note\nCovers privacy boundary and gizlilik sınırı together.\n",
            )
            _write(
                vault / "private" / "secret-tr.md",
                "# Gizli\nGizlilik sınırı private secret.\n",
            )
            _write(
                vault / "wiki" / "rejected-tr.md",
                "---\nvalidity: rejected\n---\n# Rejected TR\nGizlilik sınırı yanlış çıkarım.\n",
            )
            _write(
                vault / "wiki" / "index.md",
                "- [[gizlilik]] — Gizlilik sınırı\n- [[privacy-en]] — Privacy boundary\n- [[both]] — Privacy & gizlilik\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                self.assertEqual(cfg.note_language, "tr")
                self.assertEqual(cfg.effective_note_language, "tr")

                # SessionStart reflects note_language.
                self.assertIn("- Note language: tr", build_session_context(cfg))

                # FTS5 search with --also merges EN + TR hits cleanly without duplicating `wiki/both.md`.
                res = search_vault(cfg, "privacy boundary", also=("gizlilik sınırı",))
                paths = [h.path for h in res.hits]
                self.assertEqual(len(paths), len(set(paths)))
                self.assertEqual(
                    set(paths),
                    {"wiki/gizlilik.md", "wiki/privacy-en.md", "wiki/both.md", "wiki/index.md"},
                )
                self.assertNotIn("private/secret-tr.md", paths)
                self.assertNotIn("wiki/rejected-tr.md", paths)

                # Index mode also merges --also without duplicate lines.
                idx_res = retrieve(cfg, "privacy", also=("gizlilik",), mode="index")
                self.assertIn("[[gizlilik]]", idx_res.catalog_text)
                self.assertIn("[[privacy-en]]", idx_res.catalog_text)
                self.assertEqual(idx_res.catalog_text.count("[[both]]"), 1)

                # CLI search --also --json + cp1252 stdout check.
                out_json = io.StringIO()
                with redirect_stdout(out_json):
                    rc = cli_main(
                        [
                            "search",
                            "privacy",
                            "--also",
                            "gizlilik",
                            "--vault",
                            str(vault),
                            "--json",
                        ]
                    )
                self.assertEqual(rc, 0)
                payload = json.loads(out_json.getvalue())
                self.assertEqual(payload["also"], ["gizlilik"])
                self.assertEqual(payload["note_language"], "tr")
                self.assertEqual(len(payload["hits"]), 4)

                raw_bytes = io.BytesIO()
                cp1252_stream = io.TextIOWrapper(raw_bytes, encoding="cp1252", errors="strict")
                with mock.patch("sys.stdout", cp1252_stream):
                    rc_txt = cli_main(
                        ["search", "privacy", "--also", "gizlilik", "--vault", str(vault)]
                    )
                cp1252_stream.flush()
                self.assertEqual(rc_txt, 0)

    def test_kind_person_aliases_match_in_search_and_pre_invocation_respecting_privacy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / "wiki" / "people" / "ayse-yilmaz.md",
                "---\n"
                "title: Ayşe Yılmaz\n"
                "kind: person\n"
                "aliases: [Ays, \"Dr. Yılmaz\", \"Şef Ayşe\"]\n"
                "---\n"
                "Design lead on Atlas.\n",
            )
            _write(
                vault / "wiki" / "people" / "kerem.md",
                "---\n"
                "title: Kerem Demir\n"
                "kind: person\n"
                "aliases:\n"
                "  - Kero\n"
                "  - Kerem Bey\n"
                "---\n",
            )
            _write(
                vault / "wiki" / "people" / "private-contact.md",
                "---\n"
                "title: Secret Contact\n"
                "kind: person\n"
                "visibility: private\n"
                "aliases: [PhantomAlias99]\n"
                "---\n"
                "Private person note.\n",
            )
            _write(
                vault / "wiki" / "people" / "rejected-person.md",
                "---\n"
                "title: Wrong Person\n"
                "kind: person\n"
                "validity: rejected\n"
                "aliases: [RejectedAlias77]\n"
                "---\n"
                "Rejected inference.\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault)

                # Inline alias + Turkish diacritic folding works in metis search.
                r1 = search_vault(cfg, "Sef Ayse")
                self.assertEqual([h.path for h in r1.hits], ["wiki/people/ayse-yilmaz.md"])

                # Block-list alias on frontmatter-only note works and produces non-empty snippet.
                r2 = search_vault(cfg, "Kero")
                self.assertEqual([h.path for h in r2.hits], ["wiki/people/kerem.md"])
                self.assertTrue(r2.hits[0].snippet)

                # PreInvocation matches person alias automatically!
                pi = build_pre_invocation_context(cfg, "What did Dr. Yilmaz say about Atlas?")
                self.assertIn("wiki/people/ayse-yilmaz.md", pi)

                # Private person alias NEVER enters search or PreInvocation.
                self.assertEqual(search_vault(cfg, "PhantomAlias99").hits, ())
                self.assertEqual(build_pre_invocation_context(cfg, "PhantomAlias99"), "")

                # Rejected person alias excluded by default.
                self.assertEqual(search_vault(cfg, "RejectedAlias77").hits, ())
                self.assertEqual(build_pre_invocation_context(cfg, "RejectedAlias77"), "")

    def test_template_migration_doc_and_version_boundary(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        self.assertEqual(metis.__version__, "0.10.3")
        self.assertTrue((repo_root / "docs" / "MIGRATION.md").is_file())

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            initialize_vault(vault, OnboardingAnswers(vault_name="V06Test", adapters=()))
            cfg = load_config(vault, require_file=True)
            rendered = render_vault_agents_markdown(cfg)
            self.assertGreaterEqual(len(rendered.splitlines()), 30)
            self.assertLessEqual(len(rendered.splitlines()), 42)
            for token in (
                "metis verify",
                "metis learn",
                "--also",
                "kind: person",
                "direct user statements",
                "inferences",
            ):
                self.assertIn(token, rendered)


if __name__ == "__main__":
    unittest.main()
