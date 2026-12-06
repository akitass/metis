"""Unit and edge-case tests for the Metis proposals approval workflow."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, ConfigError, load_config
from metis.distill import append_proposal
from metis.lint import run_lint
from metis.proposals import (
    approve_proposal,
    list_proposals,
    reject_proposal,
    resolve_proposal_target,
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class TestProposals(unittest.TestCase):
    def test_parses_distill_and_simple_variants_ignoring_fences_and_comments(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            fixed = datetime(2026, 12, 6, 10, 0, tzinfo=timezone.utc)

            append_proposal(
                cfg,
                target="profile",
                summary="Prefers concise Turkish replies (with UTF-8)",
                rationale="Observed in 3 sessions; keeps clarity",
                source="stream/2026-12-06-dev.md",
                now=fixed,
            )

            existing = cfg.proposals_file.read_text(encoding="utf-8")
            _write(
                cfg.proposals_file,
                existing
                + "\n".join(
                    [
                        "* [ ] [decisions] Adopt atomic temp-file writes",
                        "- [ ] `[02-projects/app/decisions.md]` Keep schema strict _(2026-12-05)_",
                        "- [x] `[memory]` Already applied fact _[approved: 2026-12-04 -> mind/memory.md]_",
                        "- [-] `[state]` Old focus item _[rejected: 2026-12-04; reason: stale]_",
                        "- [ ] `[profile]` Legacy rejected item _[rejected: 2026-12-03]_",
                        "```markdown",
                        "- [ ] `[profile]` Must be ignored inside backtick fence",
                        "```",
                        "~~~",
                        "- [ ] `[decisions]` Must be ignored inside tilde fence",
                        "~~~",
                        "<!--",
                        "- [ ] `[profile]` Must be ignored inside HTML comment",
                        "-->",
                        "",
                    ]
                ),
            )

            pending = list_proposals(cfg, status="pending")
            self.assertEqual(len(pending), 3)
            self.assertEqual([p.pending_index for p in pending], [1, 2, 3])
            self.assertEqual(pending[0].target, "profile")
            self.assertEqual(
                pending[0].summary,
                "Prefers concise Turkish replies (with UTF-8)",
            )
            self.assertEqual(pending[0].rationale, "Observed in 3 sessions; keeps clarity")
            self.assertEqual(pending[0].source, "stream/2026-12-06-dev.md")
            self.assertEqual(pending[0].created_date, "2026-12-06")
            self.assertEqual(pending[0].line_no, 3)

            self.assertEqual(pending[1].target, "decisions")
            self.assertEqual(pending[1].summary, "Adopt atomic temp-file writes")
            self.assertEqual(pending[1].line_no, 4)

            self.assertEqual(pending[2].target, "02-projects/app/decisions.md")
            self.assertEqual(pending[2].created_date, "2026-12-05")

            approved = list_proposals(cfg, status="approved")
            self.assertEqual(len(approved), 1)
            self.assertIsNone(approved[0].pending_index)
            self.assertEqual(approved[0].target, "memory")

            rejected = list_proposals(cfg, status="rejected")
            self.assertEqual(len(rejected), 2)
            self.assertTrue(all(p.pending_index is None for p in rejected))

            all_items = list_proposals(cfg, status="all")
            self.assertEqual(len(all_items), 6)
            self.assertEqual(len({p.id for p in all_items}), 6)
            self.assertTrue(all(p.id.startswith("p-") and len(p.id) == 10 for p in all_items))

            with self.assertRaises(ValueError):
                list_proposals(cfg, status="invalid")

    def test_duplicate_identical_proposals_get_unique_deterministic_ids(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            _write(
                cfg.proposals_file,
                "# Pending Proposals\n\n"
                "- [ ] `[profile]` Identical preference\n"
                "- [ ] `[profile]` Identical preference\n",
            )
            items = list_proposals(cfg, status="pending")
            self.assertEqual(len(items), 2)
            self.assertNotEqual(items[0].id, items[1].id)
            self.assertEqual(items[0].id, list_proposals(cfg, status="pending")[0].id)

    def test_approve_by_id_and_index_links_source_updates_lint_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / "stream" / "2026-12-06-dev.md", "# Stream\n- Learned X\n")
            _write(vault / "mind" / "profile.md", "")
            _write(vault / "mind" / "decisions.md", "# Decisions\n\n<!-- header -->\n")

            cfg = load_config(vault)
            fixed = datetime(2026, 12, 6, 14, 0, tzinfo=timezone.utc)
            append_proposal(
                cfg,
                target="profile",
                summary="Türkçe yanıtlarda sade ve net üslup tercih et: ğ ş ü ö ç ı İ",
                rationale="Kullanıcı tercihi netleştirildi",
                source="stream/2026-12-06-dev.md",
                now=fixed,
            )
            append_proposal(
                cfg,
                target="decisions",
                summary="Use SQLite FTS5 outside vault",
                rationale="Keep Obsidian folder clean",
                now=fixed,
            )

            self.assertEqual(run_lint(cfg).proposals_count, 2)
            pending = list_proposals(cfg, status="pending")
            first_id = pending[0].id

            # Approve first by ID.
            res1 = approve_proposal(cfg, first_id, now=fixed)
            self.assertFalse(res1.already_processed)
            self.assertTrue(res1.target_updated)
            self.assertTrue(res1.proposals_updated)
            self.assertEqual(res1.proposal.status, "approved")
            self.assertEqual(res1.proposal.id, first_id)

            profile_text = cfg.profile_file.read_text(encoding="utf-8")
            self.assertIn("Türkçe yanıtlarda sade ve net üslup tercih et: ğ ş ü ö ç ı İ", profile_text)
            self.assertIn("rationale: Kullanıcı tercihi netleştirildi", profile_text)
            self.assertIn("[[stream/2026-12-06-dev]]", profile_text)
            self.assertIn(f"<!-- metis-proposal:{first_id} -->", profile_text)

            proposals_text = cfg.proposals_file.read_text(encoding="utf-8")
            self.assertIn(f"- [x] `[profile]`", proposals_text)
            self.assertIn("_[approved: 2026-12-06 -> mind/profile.md]_", proposals_text)

            # Re-approving the already-approved proposal is idempotent (zero duplicates).
            res1_again = approve_proposal(cfg, first_id, now=fixed)
            self.assertTrue(res1_again.already_processed)
            self.assertFalse(res1_again.target_updated)
            self.assertFalse(res1_again.proposals_updated)
            self.assertEqual(cfg.profile_file.read_text(encoding="utf-8"), profile_text)

            # Approve the remaining pending item using 1-based pending index "1".
            res2 = approve_proposal(cfg, "1", now=fixed)
            self.assertFalse(res2.already_processed)
            self.assertTrue(res2.target_updated)
            self.assertIn("Use SQLite FTS5 outside vault", cfg.decisions_file.read_text(encoding="utf-8"))

            # Both approved -> lint sees 0 pending proposals!
            self.assertEqual(run_lint(cfg).proposals_count, 0)

    def test_crash_recovery_when_target_already_has_marker_does_not_duplicate(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            fixed = datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc)
            append_proposal(
                cfg,
                target="decisions",
                summary="Keep runtime state out of vault",
                now=fixed,
            )
            prop = list_proposals(cfg, status="pending")[0]

            # Simulate crash AFTER target write and BEFORE proposals.md update.
            marker = f"<!-- metis-proposal:{prop.id} -->"
            _write(
                cfg.decisions_file,
                f"# Decisions\n\n- Keep runtime state out of vault _(approved: 2026-12-06)_ {marker}\n",
            )
            before_target = cfg.decisions_file.read_text(encoding="utf-8")

            res = approve_proposal(cfg, prop.id, now=fixed)
            self.assertFalse(res.already_processed)
            self.assertFalse(res.target_updated)
            self.assertTrue(res.proposals_updated)
            self.assertEqual(cfg.decisions_file.read_text(encoding="utf-8"), before_target)
            self.assertEqual(cfg.decisions_file.read_text(encoding="utf-8").count(marker), 1)
            self.assertEqual(run_lint(cfg).proposals_count, 0)

    def test_crash_during_target_write_leaves_proposals_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            append_proposal(cfg, target="profile", summary="Use strict UTC timestamps")
            before_proposals = cfg.proposals_file.read_text(encoding="utf-8")

            with mock.patch("metis.proposals.atomic_write_text", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    approve_proposal(cfg, "1")

            self.assertEqual(cfg.proposals_file.read_text(encoding="utf-8"), before_proposals)
            self.assertFalse(cfg.profile_file.exists())

    def test_reject_proposal_leaves_target_untouched_and_blocks_cross_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            fixed = datetime(2026, 12, 6, 15, 0, tzinfo=timezone.utc)
            _write(cfg.profile_file, "# User Profile\n\n- Keep this untouched\n")
            before_profile = cfg.profile_file.read_text(encoding="utf-8")

            append_proposal(cfg, target="profile", summary="Rejected preference", now=fixed)
            append_proposal(cfg, target="decisions", summary="Approved decision", now=fixed)
            items = list_proposals(cfg, status="pending")
            p_rej, p_app = items[0], items[1]

            rej_res = reject_proposal(cfg, p_rej.id, reason="Not accurate", now=fixed)
            self.assertFalse(rej_res.already_processed)
            self.assertFalse(rej_res.target_updated)
            self.assertTrue(rej_res.proposals_updated)
            self.assertEqual(rej_res.proposal.status, "rejected")
            self.assertEqual(cfg.profile_file.read_text(encoding="utf-8"), before_profile)

            proposals_text = cfg.proposals_file.read_text(encoding="utf-8")
            self.assertIn("- [-] `[profile]` Rejected preference", proposals_text)
            self.assertIn("_[rejected: 2026-12-06; reason: Not accurate]_", proposals_text)

            # Re-rejecting is idempotent.
            rej_again = reject_proposal(cfg, p_rej.id, reason="Ignored second reason", now=fixed)
            self.assertTrue(rej_again.already_processed)
            self.assertEqual(cfg.proposals_file.read_text(encoding="utf-8"), proposals_text)

            # Cannot approve a rejected proposal.
            with self.assertRaises(ValueError):
                approve_proposal(cfg, p_rej.id, now=fixed)

            # Approve the remaining pending item by index "1" (since first was rejected).
            approve_proposal(cfg, "1", now=fixed)
            self.assertEqual(run_lint(cfg).proposals_count, 0)

            # Cannot reject an already-approved proposal.
            with self.assertRaises(ValueError):
                reject_proposal(cfg, p_app.id, reason="Too late", now=fixed)

    def test_fail_closed_privacy_and_path_safety_boundaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            outside = Path(tmp) / "outside.md"
            _write(outside, "# Outside\n")
            _write(
                vault / CONFIG_FILENAME,
                "[privacy]\nexclude_paths = [\"secret-area\"]\n",
            )
            _write(vault / "private" / "diary.md", "# Private Diary\n")
            _write(vault / "secret-area" / "notes.md", "# Excluded\n")
            _write(
                vault / "02-projects" / "app" / "secret.md",
                "---\nvisibility: private\n---\n# Secret\n",
            )

            cfg = load_config(vault, require_file=True)

            bad_targets = [
                "",
                "   ",
                "unknown",
                "02-projects/app/not-markdown.txt",
                "../outside.md",
                str(outside),
                "/etc/passwd.md",
                ".obsidian/leak.md",
                "private/diary.md",
                "secret-area/notes.md",
                "02-projects/app/secret.md",
            ]
            for bad in bad_targets:
                with self.subTest(bad_target=bad):
                    with self.assertRaises((ValueError, ConfigError)):
                        resolve_proposal_target(cfg, bad)

            # Private source must NOT leak as a wikilink into target note.
            _write(
                cfg.proposals_file,
                "# Pending Proposals\n\n"
                "- [ ] `[profile]` Safe preference _(2026-12-06; source: private/diary.md)_\n"
                "- [ ] `[02-projects/app/secret.md]` Should fail on approve\n"
                "- [ ] `[../outside.md]` Traversal must fail\n",
            )
            res = approve_proposal(cfg, "1")
            profile_text = cfg.profile_file.read_text(encoding="utf-8")
            self.assertIn("Safe preference", profile_text)
            self.assertNotIn("private/diary", profile_text)
            self.assertTrue(res.proposals_updated)

            with self.assertRaises(ValueError):
                approve_proposal(cfg, "1")  # secret.md target
            with self.assertRaises((ValueError, ConfigError)):
                approve_proposal(cfg, "2")  # ../outside.md target
            self.assertFalse(outside.read_text(encoding="utf-8").endswith("-->\n"))

    def test_private_proposals_file_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            _write(
                cfg.proposals_file,
                "---\nvisibility: private\n---\n- [ ] `[profile]` Secret proposal\n",
            )
            with self.assertRaises(ValueError):
                list_proposals(cfg, status="all")
            with self.assertRaises(ValueError):
                approve_proposal(cfg, "1")
            with self.assertRaises(ValueError):
                reject_proposal(cfg, "1")

            # Also block if proposals path itself is inside private/.
            vault2 = Path(tmp) / "vault2"
            _write(
                vault2 / CONFIG_FILENAME,
                '[paths]\nmind = "private"\n',
            )
            cfg2 = load_config(vault2, require_file=True)
            _write(cfg2.proposals_file, "- [ ] `[profile]` Hidden\n")
            with self.assertRaises(ValueError):
                list_proposals(cfg2, status="pending")

    def test_symlink_target_escaping_or_private_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            outside = Path(tmp) / "outside.md"
            _write(outside, "# Outside\n")
            _write(vault / "private" / "secret.md", "# Secret\n")
            _write(vault / "02-projects" / "app" / "ok.md", "# OK\n")
            cfg = load_config(vault)

            ext_link = vault / "02-projects" / "app" / "escape.md"
            priv_link = vault / "02-projects" / "app" / "priv_link.md"
            try:
                ext_link.symlink_to(outside)
                priv_link.symlink_to(vault / "private" / "secret.md")
            except OSError:
                self.skipTest("Symlinks require elevated privilege on this OS")

            with self.assertRaises((ValueError, ConfigError)):
                resolve_proposal_target(cfg, "02-projects/app/escape.md")
            with self.assertRaises((ValueError, ConfigError)):
                resolve_proposal_target(cfg, "02-projects/app/priv_link.md")

    def test_custom_config_paths_and_cli_roundtrip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[paths]",
                        'mind = "brain"',
                        "[mind_files]",
                        'proposals = "queue.md"',
                        'profile = "me.md"',
                        'decisions = "adr.md"',
                        'memory = "mem.md"',
                        'state = "now.md"',
                    ]
                ),
            )
            _write(vault / "02-projects" / "alpha" / "decisions.md", "# Alpha Decisions\n")
            cfg = load_config(vault, require_file=True)
            _write(
                cfg.proposals_file,
                "# Queue\n\n"
                "- [ ] `[profile]` Türkçe karakterler: ğ ş ü ö ç ı İ\n"
                "- [ ] `[02-projects/alpha/decisions.md]` Use config-driven paths\n"
                "- [ ] `[decisions]` Drop speculative features\n",
            )

            # CLI list --json
            out_list = io.StringIO()
            with redirect_stdout(out_list):
                rc_list = cli_main(
                    ["proposals", "list", "--vault", str(vault), "--strict", "--status", "pending", "--json"]
                )
            self.assertEqual(rc_list, 0)
            list_payload = json.loads(out_list.getvalue())
            self.assertEqual(list_payload["count"], 3)
            p1_id = list_payload["proposals"][0]["id"]
            p2_id = list_payload["proposals"][1]["id"]

            # CLI approve profile & explicit project decision path
            out_app1 = io.StringIO()
            with redirect_stdout(out_app1):
                rc_app1 = cli_main(
                    ["proposals", "approve", p1_id, "--vault", str(vault), "--strict", "--json"]
                )
            self.assertEqual(rc_app1, 0)
            app1_payload = json.loads(out_app1.getvalue())
            self.assertEqual(Path(app1_payload["target_file"]), (vault / "brain" / "me.md").resolve())
            self.assertIn("ğ ş ü ö ç ı İ", (vault / "brain" / "me.md").read_text(encoding="utf-8"))

            out_app2 = io.StringIO()
            with redirect_stdout(out_app2):
                rc_app2 = cli_main(
                    ["proposals", "approve", p2_id, "--vault", str(vault), "--strict", "--json"]
                )
            self.assertEqual(rc_app2, 0)
            self.assertIn(
                "Use config-driven paths",
                (vault / "02-projects" / "alpha" / "decisions.md").read_text(encoding="utf-8"),
            )

            # CLI reject remaining item by index "1" with reason
            out_rej = io.StringIO()
            with redirect_stdout(out_rej):
                rc_rej = cli_main(
                    [
                        "proposals",
                        "reject",
                        "1",
                        "--reason",
                        "Already covered by invariant",
                        "--vault",
                        str(vault),
                        "--strict",
                        "--json",
                    ]
                )
            self.assertEqual(rc_rej, 0)
            rej_payload = json.loads(out_rej.getvalue())
            self.assertEqual(rej_payload["proposal"]["status"], "rejected")
            self.assertFalse((vault / "brain" / "adr.md").exists())

            # CLI error path returns exit code 2
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_err = cli_main(
                    ["proposals", "approve", "p-00000000", "--vault", str(vault), "--strict"]
                )
            self.assertEqual(rc_err, 2)

    def test_bom_html_comment_fence_source_privacy_and_cp1252_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            # Private note whose source reference omits `.md` or includes `#heading` must NOT leak.
            _write(
                vault / "02-projects" / "app" / "secret.md",
                "---\nvisibility: private\n---\n# Secret\n",
            )
            _write(vault / ".git" / "config", "[core]\n")
            cfg = load_config(vault)

            # UTF-8 BOM on line 1 + unclosed fence inside HTML comment + inline comment prefix.
            _write(
                cfg.proposals_file,
                "\ufeff"
                "- [ ] `[profile]` First BOM item _(2026-12-06; source: 02-projects/app/secret#Heading)_\r\n"
                "<!--\r\n```markdown\r\n-->\r\n"
                "<!-- prefix --> - [ ] `[profile]` Should be ignored as uneditable\r\n"
                "- [ ] `[decisions]` Second item _(2026-12-06; source: .git/config)_\r\n"
                "- [ ] `[profile]` Legacy rejected _[rejected: 2026-12-01]_\r\n",
            )

            pending = list_proposals(cfg, status="pending")
            self.assertEqual(len(pending), 2)
            self.assertEqual(pending[0].summary, "First BOM item")
            self.assertEqual(pending[1].summary, "Second item")
            # `lint` agrees with `list_proposals(status="pending")`!
            self.assertEqual(run_lint(cfg).proposals_count, 2)

            approve_proposal(cfg, "1")
            approve_proposal(cfg, "1")
            self.assertEqual(run_lint(cfg).proposals_count, 0)

            prof = cfg.profile_file.read_text(encoding="utf-8")
            dec = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertIn("First BOM item", prof)
            self.assertNotIn("secret", prof)
            self.assertIn("Second item", dec)
            self.assertNotIn(".git", dec)
            # Zero broken wikilinks created in doctor!
            self.assertFalse(run_lint(cfg).has_issues)

            # Simulate cp1252 TextIOWrapper (Windows default) with Turkish characters -> must not crash!
            raw_bytes = io.BytesIO()
            cp1252_stream = io.TextIOWrapper(raw_bytes, encoding="cp1252", errors="strict")
            _write(
                cfg.proposals_file,
                "- [ ] `[profile]` Türkçe — ğ ş ü ö ç ı İ\n",
            )
            with mock.patch("sys.stdout", cp1252_stream):
                rc = cli_main(["proposals", "list", "--vault", str(vault)])
            cp1252_stream.flush()
            self.assertEqual(rc, 0)


if __name__ == "__main__":
    unittest.main()
