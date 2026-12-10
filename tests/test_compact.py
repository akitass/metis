"""Unit and edge-case tests for lossless verbatim vault compaction."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.compact import (
    _extract_entry_month,
    _extract_entry_timestamp,
    compact_vault,
    format_compact_report,
)
from metis.config import CONFIG_FILENAME, load_config


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class TestCompact(unittest.TestCase):
    def test_compacts_bullet_entries_verbatim_and_is_idempotent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nstate_max_entries = 3\nmemory_max_entries = 2\ndecisions_max_entries = 2\n",
            )
            bullets = [
                "- Entry 1: oldest item with Turkish chars ğ ş ü ö ç ı İ\n  indented continuation line",
                "* Entry 2: asterisk item\n  ```python\n  - nested fake bullet inside fence\n  ```",
                "- Entry 3: middle item",
                "- Entry 4: recent item",
                "- Entry 5: newest item",
            ]
            _write(
                vault / "mind" / "state.md",
                "---\ntags: [state]\n---\n# Active State\n\n<!-- header -->\n\n"
                + "\n".join(bullets)
                + "\n",
            )

            cfg = load_config(vault, require_file=True)
            now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
            r1 = compact_vault(cfg, now=now)
            self.assertEqual(r1.total_archived_entries, 2)
            self.assertEqual(len(r1.mind_results), 1)
            res = r1.mind_results[0]
            self.assertEqual(res.file, "mind/state.md")
            self.assertEqual(res.archive_file, "mind/archive/state-2026-12.md")
            self.assertEqual(res.archive_files, ("mind/archive/state-2026-12.md",))
            self.assertEqual(res.total_entries, 5)
            self.assertEqual(res.archived_entries, 2)
            self.assertEqual(res.kept_entries, 3)
            self.assertEqual(res.already_archived, 0)
            self.assertTrue(res.changed)

            main_text = cfg.state_file.read_text(encoding="utf-8")
            self.assertIn("---\ntags: [state]\n---", main_text)
            self.assertIn("# Active State", main_text)
            self.assertNotIn("Entry 1", main_text)
            self.assertNotIn("Entry 2", main_text)
            self.assertIn("Entry 3", main_text)
            self.assertIn("Entry 4", main_text)
            self.assertIn("Entry 5", main_text)

            archive_path = cfg.compact_archive_dir / "state-2026-12.md"
            archive_text = archive_path.read_text(encoding="utf-8")
            self.assertTrue(archive_text.startswith("# Archive — mind/state.md (2026-12)\n\n"))
            self.assertEqual(archive_text.count("<!-- metis-entry:"), 2)
            self.assertIn("Entry 1: oldest item with Turkish chars ğ ş ü ö ç ı İ", archive_text)
            self.assertIn("indented continuation line", archive_text)
            self.assertIn("- nested fake bullet inside fence", archive_text)
            self.assertFalse((vault / "04-archive").exists())

            # Re-running produces zero changes and zero duplicates.
            r2 = compact_vault(cfg, now=now)
            self.assertEqual(r2.total_archived_entries, 0)
            self.assertFalse(r2.mind_results[0].changed)
            self.assertEqual(r2.mind_results[0].archive_files, ())
            self.assertEqual(archive_path.read_text(encoding="utf-8"), archive_text)

            # Simulate crash recovery: re-add Entry 1+2 back into state.md while archive already has markers.
            _write(
                cfg.state_file,
                "# Active State\n\n" + "\n".join(bullets) + "\n",
            )
            r3 = compact_vault(cfg, now=now)
            self.assertEqual(r3.mind_results[0].archived_entries, 0)
            self.assertEqual(r3.mind_results[0].already_archived, 2)
            self.assertEqual(r3.mind_results[0].archive_files, ("mind/archive/state-2026-12.md",))
            self.assertEqual(archive_path.read_text(encoding="utf-8"), archive_text)

    def test_compacts_h2_sections_ignoring_fenced_headings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\ndecisions_max_entries = 2\n",
            )
            content = "\n".join(
                [
                    "# Decisions",
                    "",
                    "```markdown",
                    "## Fake heading inside preamble code block",
                    "```",
                    "",
                    "## 2026-10-01 Decision One",
                    "### Context",
                    "Use stdlib only.",
                    "```python",
                    "## Fake heading inside entry 1 code block",
                    "```",
                    "",
                    "## 2026-11-01 Decision Two",
                    "Keep index outside vault.",
                    "",
                    "## 2026-12-01 Decision Three",
                    "Support UTF-8 everywhere: ğ ş ü ö ç ı İ.",
                    "",
                ]
            )
            _write(vault / "mind" / "decisions.md", content)

            cfg = load_config(vault, require_file=True)
            report = compact_vault(cfg)
            self.assertEqual(report.total_archived_entries, 1)
            res = report.mind_results[0]
            self.assertEqual(res.total_entries, 3)
            self.assertEqual(res.archived_entries, 1)
            self.assertEqual(res.kept_entries, 2)
            self.assertEqual(res.archive_file, "mind/archive/decisions-2026-10.md")
            self.assertEqual(res.archive_files, ("mind/archive/decisions-2026-10.md",))

            kept_text = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertIn("## Fake heading inside preamble code block", kept_text)
            self.assertNotIn("## 2026-10-01 Decision One", kept_text)
            self.assertIn("## 2026-11-01 Decision Two", kept_text)
            self.assertIn("## 2026-12-01 Decision Three", kept_text)

            archive_text = (cfg.compact_archive_dir / "decisions-2026-10.md").read_text(encoding="utf-8")
            self.assertIn("## 2026-10-01 Decision One", archive_text)
            self.assertIn("### Context", archive_text)
            self.assertIn("## Fake heading inside entry 1 code block", archive_text)

    def test_crash_safety_archive_failure_leaves_main_file_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\nmemory_max_entries = 1\n")
            original = "# Memory\n\n- Fact A\n- Fact B\n- Fact C\n"
            _write(vault / "mind" / "memory.md", original)
            cfg = load_config(vault, require_file=True)

            with mock.patch("metis.compact.atomic_write_text", side_effect=OSError("io failure")):
                with self.assertRaises(OSError):
                    compact_vault(cfg)

            self.assertEqual(cfg.memory_file.read_text(encoding="utf-8"), original)

    def test_stream_compaction_moves_old_keeps_new_and_handles_collisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\nstream_keep_days = 14\n")
            now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
            # Cutoff = 2026-12-01 (< cutoff moved, >= cutoff kept).
            old1 = _write(vault / "stream" / "2026-11-20-dev.md", "# Old\n- line 1 (ğ ş ü)\n")
            old_dup = _write(vault / "stream" / "2026-11-10-dup.md", "# Dup\n- same content\n")
            old_diff = _write(
                vault / "stream" / "2026-11-05-diff.md",
                "# Diff\n- already archived\n- brand new line\n",
            )
            boundary = _write(vault / "stream" / "2026-12-01-dev.md", "# Boundary\n- keep me\n")
            recent = _write(vault / "stream" / "2026-12-14-dev.md", "# Recent\n- keep me\n")
            non_dated = _write(vault / "stream" / "notes.md", "# General stream notes\n")
            bad_date = _write(vault / "stream" / "2026-02-30-invalid.md", "# Bad calendar date\n")

            cfg = load_config(vault, require_file=True)
            dest_stream = cfg.compact_archive_dir / "stream"
            _write(dest_stream / "2026-11-10-dup.md", "# Dup\n- same content\n")
            _write(dest_stream / "2026-11-05-diff.md", "# Diff\n- already archived\n")

            report = compact_vault(cfg, now=now)
            self.assertEqual(report.total_moved_streams, 3)
            self.assertEqual(
                set(report.moved_files),
                {
                    "stream/2026-11-05-diff.md",
                    "stream/2026-11-10-dup.md",
                    "stream/2026-11-20-dev.md",
                },
            )
            self.assertEqual(
                set(report.kept_files),
                {
                    "stream/2026-02-30-invalid.md",
                    "stream/2026-12-01-dev.md",
                    "stream/2026-12-14-dev.md",
                    "stream/notes.md",
                },
            )

            self.assertFalse(old1.exists())
            self.assertFalse(old_dup.exists())
            self.assertFalse(old_diff.exists())
            self.assertTrue(boundary.exists())
            self.assertTrue(recent.exists())
            self.assertTrue(non_dated.exists())
            self.assertTrue(bad_date.exists())

            self.assertEqual(
                (dest_stream / "2026-11-20-dev.md").read_text(encoding="utf-8"),
                "# Old\n- line 1 (ğ ş ü)\n",
            )
            self.assertEqual(
                (dest_stream / "2026-11-10-dup.md").read_text(encoding="utf-8"),
                "# Dup\n- same content\n",
            )
            merged_diff = (dest_stream / "2026-11-05-diff.md").read_text(encoding="utf-8")
            self.assertEqual(merged_diff.count("- already archived"), 1)
            self.assertEqual(merged_diff.count("- brand new line"), 1)

    def test_stream_crash_during_write_preserves_source(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
            old_stream = _write(vault / "stream" / "2020-01-01-dev.md", "# Ancient\n- keep safe\n")
            cfg = load_config(vault)

            with mock.patch("metis.compact.atomic_write_bytes", side_effect=OSError("write err")):
                with self.assertRaises(OSError):
                    compact_vault(cfg, now=now)

            self.assertTrue(old_stream.exists())

    def test_dry_run_makes_zero_filesystem_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\nstate_max_entries = 1\nstream_keep_days = 7\n")
            state_orig = "# State\n\n- Old\n- New\n"
            _write(vault / "mind" / "state.md", state_orig)
            old_stream = _write(vault / "stream" / "2020-01-01-dev.md", "# Old stream\n")
            cfg = load_config(vault, require_file=True)

            report = compact_vault(cfg, dry_run=True)
            self.assertTrue(report.dry_run)
            self.assertEqual(report.total_archived_entries, 1)
            self.assertEqual(report.total_moved_streams, 1)
            self.assertTrue(report.mind_results[0].changed)
            self.assertEqual(cfg.state_file.read_text(encoding="utf-8"), state_orig)
            self.assertTrue(old_stream.exists())
            self.assertFalse(cfg.compact_archive_dir.exists())

    def test_privacy_boundary_skips_private_mind_and_stream_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\nstate_max_entries = 1\nstream_keep_days = 7\n")
            priv_state = "---\nvisibility: private\n---\n# Private State\n\n- S1\n- S2\n- S3\n"
            _write(vault / "mind" / "state.md", priv_state)
            priv_stream = _write(
                vault / "stream" / "2020-01-01-secret.md",
                "---\nvisibility: private\n---\n# Secret stream\n",
            )
            cfg = load_config(vault, require_file=True)

            now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)
            report = compact_vault(cfg, now=now)
            self.assertEqual(report.total_archived_entries, 0)
            self.assertEqual(report.total_moved_streams, 0)
            self.assertEqual(cfg.state_file.read_text(encoding="utf-8"), priv_state)
            self.assertTrue(priv_stream.exists())
            self.assertFalse((cfg.compact_archive_dir / "state-2026-12.md").exists())

            # Private compact_archive_dir must fail closed.
            _write(
                vault / CONFIG_FILENAME,
                '[privacy]\nexclude_paths = ["mind/archive"]\n',
            )
            cfg_priv_arch = load_config(vault, require_file=True)
            with self.assertRaises(ValueError):
                compact_vault(cfg_priv_arch)

    def test_custom_config_paths_and_cli_dry_run_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[paths]",
                        'mind = "brain"',
                        'stream = "logs"',
                        'archive = "old"',
                        "[mind_files]",
                        'state = "now.md"',
                        "[compact]",
                        "state_max_entries = 2",
                        "stream_keep_days = 10",
                        'archive_subdir = "vault-history"',
                    ]
                ),
            )
            _write(vault / "brain" / "now.md", "# Now\n\n- 2026-11-01 A\n- 2026-12-01 B\n- 2026-12-02 C\n")
            _write(vault / "logs" / "2020-01-01-dev.md", "# Old log\n")

            buf_dry = io.StringIO()
            with redirect_stdout(buf_dry):
                rc_dry = cli_main(["compact", "--vault", str(vault), "--strict", "--dry-run", "--json"])
            self.assertEqual(rc_dry, 0)
            d_dry = json.loads(buf_dry.getvalue())
            self.assertTrue(d_dry["dry_run"])
            self.assertEqual(d_dry["archive_dir"], "old/vault-history")
            self.assertEqual(d_dry["total_archived_entries"], 1)
            self.assertEqual(d_dry["total_moved_streams"], 1)
            self.assertEqual(d_dry["mind_results"][0]["archive_file"], "old/vault-history/now-2026-11.md")
            self.assertEqual(d_dry["mind_results"][0]["archive_files"], ["old/vault-history/now-2026-11.md"])
            self.assertFalse((vault / "old" / "vault-history").exists())

            buf_run = io.StringIO()
            with redirect_stdout(buf_run):
                rc_run = cli_main(["compact", "--vault", str(vault), "--strict", "--json"])
            self.assertEqual(rc_run, 0)
            d_run = json.loads(buf_run.getvalue())
            self.assertFalse(d_run["dry_run"])
            self.assertEqual(d_run["mind_results"][0]["archive_files"], ["old/vault-history/now-2026-11.md"])
            self.assertTrue((vault / "old" / "vault-history" / "now-2026-11.md").is_file())
            self.assertTrue((vault / "old" / "vault-history" / "logs" / "2020-01-01-dev.md").is_file())

    def test_duplicate_bullets_subheadings_unindented_fences_and_stream_code_fences(self) -> None:
        from metis.lint import run_lint

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nstate_max_entries = 1\nmemory_max_entries = 2\nstream_keep_days = 5\n",
            )
            # 1) Duplicate identical bullets in the SAME batch must BOTH be archived losslessly.
            _write(
                vault / "mind" / "state.md",
                "# Active State\n\n- Checked CI\n- Checked CI\n- Current Focus\n",
            )
            # 2) Mixed ### subheadings & unindented code fences must NOT be swallowed or skip bullets.
            _write(
                vault / "mind" / "memory.md",
                "\n".join(
                    [
                        "# Memory",
                        "",
                        "- Bullet 1",
                        "### Section 2",
                        "- Bullet 2",
                        "```python",
                        "x = 1",
                        "```",
                        "- Bullet 3",
                        "",
                    ]
                ),
            )
            # 3) Stream collision containing fenced code blocks with [[example]] must remain lossless
            #    and not break `metis doctor` (run_lint).
            dest_stream = vault / "mind" / "archive" / "stream" / "2026-11-01-dev.md"
            _write(
                dest_stream,
                "# Stream\n```md\n[[old-example]]\n```\n- Done\n",
            )
            _write(
                vault / "stream" / "2026-11-01-dev.md",
                "# Stream Alt\n\n```md\n[[new-example]]\n```\n\n- Done\n",
            )

            cfg = load_config(vault, require_file=True)
            report = compact_vault(cfg, now=datetime(2026, 12, 15, tzinfo=timezone.utc))

            state_res = next(r for r in report.mind_results if r.file == "mind/state.md")
            self.assertEqual(state_res.archived_entries, 2)
            state_archive = (cfg.compact_archive_dir / "state-2026-12.md").read_text(encoding="utf-8")
            self.assertEqual(state_archive.count("- Checked CI"), 2)
            self.assertIn("- Current Focus", cfg.state_file.read_text(encoding="utf-8"))

            mem_text = cfg.memory_file.read_text(encoding="utf-8")
            self.assertNotIn("- Bullet 1", mem_text)
            self.assertIn("### Section 2", mem_text)
            self.assertIn("- Bullet 2", mem_text)
            self.assertIn("```python\nx = 1\n```", mem_text)
            self.assertIn("- Bullet 3", mem_text)

            merged_stream = dest_stream.read_text(encoding="utf-8")
            self.assertIn("[[old-example]]", merged_stream)
            self.assertIn("[[new-example]]", merged_stream)
            self.assertEqual(merged_stream.count("```"), 4)  # Both fences cleanly closed!

            # Running lint after compact reports ZERO broken wikilinks!
            lint_report = run_lint(cfg)
            self.assertFalse(lint_report.has_issues)

    def test_char_cap_compacts_bullet_and_h2_never_splits_and_keeps_at_least_one_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[compact]",
                        "state_max_entries = 20",
                        "state_max_chars = 130",
                        "decisions_max_entries = 50",
                        "decisions_max_chars = 120",
                        "memory_max_entries = 2",
                        "memory_max_chars = 0",
                    ]
                )
                + "\n",
            )
            # 1) Bullet mode: total_entries (3) <= state_max_entries (20), yet chars exceed 130.
            #    Entry 3 alone is > 130 chars -> archives entries 1 & 2 losslessly, keeps entry 3 intact!
            e1 = "- Old bullet 1 with detail line\n  continuation line 1"
            e2 = "- Old bullet 2 with detail line\n  continuation line 2"
            e3 = "- Newest giant bullet that by itself exceeds the 130 char limit " + ("x" * 90)
            _write(
                vault / "mind" / "state.md",
                "# Active State\n\n" + "\n".join([e1, e2, e3]) + "\n",
            )

            # 2) H2 mode: total_entries (3) <= decisions_max_entries (50), yet chars exceed 120.
            _write(
                vault / "mind" / "decisions.md",
                "\n".join(
                    [
                        "# Decisions",
                        "",
                        "## 2026-10-01 First",
                        "Long rationale one " + ("a" * 60),
                        "",
                        "## 2026-11-01 Second",
                        "Long rationale two " + ("b" * 60),
                        "",
                        "## 2026-12-01 Third",
                        "Short three.",
                        "",
                    ]
                ),
            )

            # 3) memory_max_chars = 0 disables char cap: even a huge file with 2 entries is untouched
            #    when memory_max_entries = 2.
            big_mem = "# Memory\n\n- Fact 1 " + ("m" * 300) + "\n- Fact 2 " + ("n" * 300) + "\n"
            _write(vault / "mind" / "memory.md", big_mem)

            cfg = load_config(vault, require_file=True)
            fixed_now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)

            # Dry-run verifies zero disk writes and accurate char counts.
            dry = compact_vault(cfg, dry_run=True, now=fixed_now)
            dry_state = next(r for r in dry.mind_results if r.file == "mind/state.md")
            self.assertTrue(dry_state.changed)
            self.assertEqual(dry_state.archived_entries, 2)
            self.assertEqual(dry_state.kept_entries, 1)
            self.assertGreater(dry_state.current_chars, 130)
            self.assertGreater(dry_state.kept_chars, 130)  # Never dropped or sliced last giant entry!
            self.assertEqual(dry_state.max_chars, 130)
            self.assertFalse(cfg.compact_archive_dir.exists())

            # Live run archives oldest complete blocks cleanly.
            live = compact_vault(cfg, dry_run=False, now=fixed_now)
            state_res = next(r for r in live.mind_results if r.file == "mind/state.md")
            self.assertTrue(state_res.changed)
            self.assertEqual(state_res.archived_entries, 2)
            self.assertEqual(state_res.kept_entries, 1)
            self.assertEqual(cfg.state_file.read_text(encoding="utf-8"), f"# Active State\n\n{e3}\n")
            state_arch = (cfg.compact_archive_dir / "state-2026-12.md").read_text(encoding="utf-8")
            self.assertIn("continuation line 1", state_arch)
            self.assertIn("continuation line 2", state_arch)
            self.assertNotIn("Newest giant bullet", state_arch)

            dec_res = next(r for r in live.mind_results if r.file == "mind/decisions.md")
            self.assertTrue(dec_res.changed)
            self.assertEqual(dec_res.archived_entries, 2)
            self.assertEqual(dec_res.kept_entries, 1)
            self.assertEqual(
                dec_res.archive_files,
                ("mind/archive/decisions-2026-10.md", "mind/archive/decisions-2026-11.md"),
            )
            self.assertEqual(dec_res.archive_file, "mind/archive/decisions-2026-11.md")
            self.assertLessEqual(dec_res.kept_chars, 120)
            dec_text = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertIn("## 2026-12-01 Third", dec_text)
            self.assertNotIn("## 2026-10-01 First", dec_text)
            self.assertNotIn("## 2026-11-01 Second", dec_text)

            mem_res = next(r for r in live.mind_results if r.file == "mind/memory.md")
            self.assertFalse(mem_res.changed)
            self.assertEqual(mem_res.max_chars, 0)
            self.assertEqual(cfg.memory_file.read_text(encoding="utf-8"), big_mem)

            # Second run is 100% idempotent even though state.md still has 1 entry > state_max_chars!
            again = compact_vault(cfg, dry_run=False, now=fixed_now)
            state_again = next(r for r in again.mind_results if r.file == "mind/state.md")
            self.assertFalse(state_again.changed)
            self.assertEqual(state_again.archived_entries, 0)
            self.assertEqual(state_again.kept_entries, 1)
            self.assertEqual(state_again.kept_chars, state_again.current_chars)

            # Format report preserves legacy substrings and includes char metrics.
            formatted = format_compact_report(live)
            self.assertIn("total=3, archived=2, already_archived=0, kept=1", formatted)
            self.assertIn(f"chars={state_res.current_chars}->{state_res.kept_chars}", formatted)

    def test_handoff_char_cap_promotes_decisions_json_and_respects_privacy_and_tighter_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[compact]",
                        "handoff_max_entries = 10",
                        "handoff_max_chars = 240",
                        "state_max_entries = 2",
                        "state_max_chars = 10000",
                    ]
                )
                + "\n",
            )
            handoff_content = "\n".join(
                [
                    "# Session Handoff",
                    "",
                    "## 2026-12-08 09:00 · claude · sess1111",
                    "- **Decision (Compact):** Enforce per-file character caps safely.",
                    "- Summary details: " + ("x" * 100),
                    "",
                    "## 2026-12-08 10:00 · codex · sess2222",
                    "- **Decision (Compact):** Enforce per-file character caps safely.",
                    "- **Decision:** Never drop the newest active entry.",
                    "- Summary details: " + ("y" * 100),
                    "",
                    "## 2026-12-08 11:00 · plain · sess3333",
                    "- Current active handoff note.",
                    "",
                ]
            )
            _write(vault / "mind" / "handoff.md", handoff_content)
            # Combined limits: state_max_entries=2 is tighter than state_max_chars=10000 -> entry cap wins.
            _write(vault / "mind" / "state.md", "# State\n\n- S1\n- S2\n- S3\n")
            # Private memory file exceeding caps must stay untouched (fail-closed).
            priv_mem = "---\nvisibility: private\n---\n# Private Memory\n\n- P1\n- P2\n- P3\n"
            _write(vault / "mind" / "memory.md", priv_mem)

            # CLI --dry-run --json reports exact counts & promoted decisions with zero writes.
            out_dry = io.StringIO()
            with redirect_stdout(out_dry):
                rc_dry = cli_main(["compact", "--vault", str(vault), "--strict", "--dry-run", "--json"])
            self.assertEqual(rc_dry, 0)
            dry_json = json.loads(out_dry.getvalue())
            self.assertEqual(dry_json["total_promoted_decisions"], 2)
            handoff_dry = next(r for r in dry_json["mind_results"] if r["file"] == "mind/handoff.md")
            self.assertEqual(handoff_dry["archived_entries"], 2)
            self.assertEqual(handoff_dry["kept_entries"], 1)
            self.assertEqual(handoff_dry["promoted_decisions"], 2)
            self.assertLessEqual(handoff_dry["kept_chars"], 240)
            self.assertFalse((vault / "mind" / "decisions.md").exists())
            self.assertEqual((vault / "mind" / "handoff.md").read_text(encoding="utf-8"), handoff_content)

            # Live --json run archives oldest 2 handoff cards, promotes 2 deduplicated decisions,
            # applies tighter entry cap on state.md, and skips private memory.md.
            out_live = io.StringIO()
            with redirect_stdout(out_live):
                rc_live = cli_main(["compact", "--vault", str(vault), "--strict", "--json"])
            self.assertEqual(rc_live, 0)
            live_json = json.loads(out_live.getvalue())
            self.assertEqual(live_json["total_promoted_decisions"], 2)
            self.assertEqual(
                [r["file"] for r in live_json["mind_results"]],
                ["mind/handoff.md", "mind/state.md", "mind/decisions.md"],
            )
            dec_live = next(r for r in live_json["mind_results"] if r["file"] == "mind/decisions.md")
            self.assertFalse(dec_live["changed"])
            self.assertEqual(dec_live["archived_entries"], 0)
            state_live = next(r for r in live_json["mind_results"] if r["file"] == "mind/state.md")
            self.assertEqual(state_live["archived_entries"], 1)
            self.assertEqual(state_live["kept_entries"], 2)

            decisions_text = (vault / "mind" / "decisions.md").read_text(encoding="utf-8")
            self.assertEqual(decisions_text.count("Enforce per-file character caps safely."), 1)
            self.assertIn("Never drop the newest active entry.", decisions_text)
            self.assertEqual((vault / "mind" / "memory.md").read_text(encoding="utf-8"), priv_mem)

            # Idempotent repeat run produces 0 archived entries and 0 promoted decisions.
            cfg = load_config(vault, require_file=True)
            repeat = compact_vault(cfg, dry_run=False)
            self.assertEqual(repeat.total_archived_entries, 0)
            self.assertEqual(repeat.total_promoted_decisions, 0)

    def test_utf8_bom_handoff_without_preamble_compacts_and_promotes_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nhandoff_max_entries = 5\nhandoff_max_chars = 120\n",
            )
            cfg = load_config(vault, require_file=True)
            handoff_raw = (
                "## 2026-12-01 09:00 · claude · sess1111\n"
                "- **Decision:** Keep BOM safe.\n"
                "- Extra context payload to push total characters above cap.\n\n"
                "## 2026-12-02 10:00 · codex · sess2222\n"
                "- Latest active card.\n"
            )
            cfg.handoff_file.parent.mkdir(parents=True, exist_ok=True)
            cfg.handoff_file.write_bytes(b"\xef\xbb\xbf" + handoff_raw.encode("utf-8"))

            rep = compact_vault(cfg, dry_run=False)
            res = next(r for r in rep.mind_results if r.file == "mind/handoff.md")
            self.assertTrue(res.changed)
            self.assertEqual(res.total_entries, 2)
            self.assertEqual(res.archived_entries, 1)
            self.assertEqual(res.kept_entries, 1)
            self.assertEqual(res.promoted_decisions, 1)
            self.assertIn("Keep BOM safe.", cfg.decisions_file.read_text(encoding="utf-8"))
            self.assertIn("sess2222", cfg.handoff_file.read_text(encoding="utf-8"))
            self.assertNotIn("sess1111", cfg.handoff_file.read_text(encoding="utf-8"))

            again = compact_vault(cfg, dry_run=False)
            self.assertEqual(again.total_archived_entries, 0)
            self.assertEqual(again.total_promoted_decisions, 0)

    def test_monthly_archives_all_mind_files_and_keeps_user_archive_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[compact]",
                        "handoff_max_entries = 1",
                        "state_max_entries = 1",
                        "memory_max_entries = 1",
                        "decisions_max_entries = 1",
                        "stream_keep_days = 7",
                    ]
                )
                + "\n",
            )
            manual_note = _write(vault / "04-archive" / "manual-project-notes.md", "# User Archive\nKeep intact.\n")
            _write(
                vault / "mind" / "handoff.md",
                "# Handoff\n\n## 2026-10-12 09:00 · claude · sess1111\n- Old card.\n\n"
                "## 2026-11-05 10:00 · codex · sess2222\n- Active card.\n",
            )
            _write(
                vault / "mind" / "state.md",
                "# State\n\n- [2026-10-03] Old focus\n- [2026-11-02] New focus\n",
            )
            _write(
                vault / "mind" / "memory.md",
                "# Memory\n\n- [2026-10-20] Old fact\n- [2026-11-18] Current fact\n",
            )
            _write(
                vault / "mind" / "decisions.md",
                "# Decisions\n\n## 2026-10-01 ADR-1\nUse stdlib.\n\n## 2026-11-01 ADR-2\nMonthly archives.\n",
            )
            _write(vault / "stream" / "2026-10-05-dev.md", "# Stream\n- Old log.\n")

            cfg = load_config(vault, require_file=True)
            now = datetime(2026, 11, 20, 12, 0, tzinfo=timezone.utc)
            rep = compact_vault(cfg, now=now)

            self.assertEqual(rep.archive_dir, "mind/archive")
            self.assertEqual(rep.total_archived_entries, 4)
            self.assertEqual(rep.total_moved_streams, 1)

            for stem in ("handoff", "state", "memory", "decisions"):
                monthly = vault / "mind" / "archive" / f"{stem}-2026-10.md"
                self.assertTrue(monthly.is_file(), f"Missing {monthly}")
                self.assertIn(f"# Archive — mind/{stem}.md (2026-10)", monthly.read_text(encoding="utf-8"))

            self.assertTrue((vault / "mind" / "archive" / "stream" / "2026-10-05-dev.md").is_file())
            self.assertFalse((vault / "04-archive" / "compacted").exists())
            self.assertEqual(manual_note.read_text(encoding="utf-8"), "# User Archive\nKeep intact.\n")

            # Calling compact_vault with now=None falls back cleanly to current UTC month.
            _write(vault / "mind" / "state.md", "# State\n\n- Undated overflow entry\n- Current entry\n")
            rep_utc = compact_vault(cfg)
            state_utc = next(r for r in rep_utc.mind_results if r.file == "mind/state.md")
            self.assertRegex(state_utc.archive_file, r"^mind/archive/state-\d{4}-\d{2}\.md$")
            self.assertTrue((vault / state_utc.archive_file).is_file())

    def test_multi_month_overflow_split_crash_recovery_dry_run_and_json(self) -> None:
        from metis._io import atomic_write_text as real_atomic_write

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nhandoff_max_entries = 1\nstate_max_entries = 1\n",
            )
            handoff_orig = "\n".join(
                [
                    "# Session Handoff",
                    "",
                    "## 2026-10-04 08:00 · claude · sess1001",
                    "- October card A.",
                    "",
                    "## 2026-10-21 15:00 · claude · sess1002",
                    "- October card B.",
                    "",
                    "## 2026-11-09 11:00 · codex · sess1101",
                    "- November card.",
                    "",
                    "## 2026-12-01 09:00 · codex · sess1201",
                    "- Active December card.",
                    "",
                ]
            )
            _write(vault / "mind" / "handoff.md", handoff_orig)
            _write(
                vault / "mind" / "state.md",
                "# State\n\n"
                "- Old state item\n  date: 2026-10-14\n"
                "- Newer state item\n  date: 2026-11-02\n"
                "- Current state item\n",
            )
            cfg = load_config(vault, require_file=True)
            now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)

            # 1) --dry-run --json makes zero writes and lists sorted archive_files.
            buf_dry = io.StringIO()
            with redirect_stdout(buf_dry):
                rc_dry = cli_main(["compact", "--vault", str(vault), "--strict", "--dry-run", "--json"])
            self.assertEqual(rc_dry, 0)
            dry_json = json.loads(buf_dry.getvalue())
            handoff_dry = next(r for r in dry_json["mind_results"] if r["file"] == "mind/handoff.md")
            self.assertEqual(
                handoff_dry["archive_files"],
                ["mind/archive/handoff-2026-10.md", "mind/archive/handoff-2026-11.md"],
            )
            self.assertEqual(handoff_dry["archive_file"], "mind/archive/handoff-2026-11.md")
            self.assertEqual(handoff_dry["archived_entries"], 3)
            self.assertEqual(handoff_dry["already_archived"], 0)
            self.assertFalse((vault / "mind" / "archive").exists())
            self.assertEqual(cfg.handoff_file.read_text(encoding="utf-8"), handoff_orig)

            # 2) Simulate crash during second monthly file write (2026-11) -> main file untouched!
            write_calls = 0

            def fail_on_second_write(path: Path, content: str) -> None:
                nonlocal write_calls
                write_calls += 1
                if path.name == "handoff-2026-11.md":
                    raise OSError("simulated disk write failure on second month")
                real_atomic_write(path, content)

            with mock.patch("metis.compact.atomic_write_text", side_effect=fail_on_second_write):
                with self.assertRaises(OSError):
                    compact_vault(cfg, now=now)

            self.assertTrue((vault / "mind" / "archive" / "handoff-2026-10.md").is_file())
            self.assertFalse((vault / "mind" / "archive" / "handoff-2026-11.md").exists())
            self.assertEqual(cfg.handoff_file.read_text(encoding="utf-8"), handoff_orig)

            # 3) Dry-run after partial crash reports accurate already_archived=2 for 2026-10 and archived_entries=1 for 2026-11.
            dry_after_crash = compact_vault(cfg, dry_run=True, now=now)
            h_dry_crash = next(r for r in dry_after_crash.mind_results if r.file == "mind/handoff.md")
            self.assertEqual(h_dry_crash.already_archived, 2)
            self.assertEqual(h_dry_crash.archived_entries, 1)
            self.assertEqual(
                h_dry_crash.archive_files,
                ("mind/archive/handoff-2026-10.md", "mind/archive/handoff-2026-11.md"),
            )

            # 4) Recovery live run skips already_archived 2026-10 entries, writes 2026-11, and trims main files.
            live = compact_vault(cfg, dry_run=False, now=now)
            h_live = next(r for r in live.mind_results if r.file == "mind/handoff.md")
            self.assertTrue(h_live.changed)
            self.assertEqual(h_live.already_archived, 2)
            self.assertEqual(h_live.archived_entries, 1)
            self.assertEqual(
                h_live.archive_files,
                ("mind/archive/handoff-2026-10.md", "mind/archive/handoff-2026-11.md"),
            )
            oct_text = (vault / "mind" / "archive" / "handoff-2026-10.md").read_text(encoding="utf-8")
            nov_text = (vault / "mind" / "archive" / "handoff-2026-11.md").read_text(encoding="utf-8")
            self.assertIn("sess1001", oct_text)
            self.assertIn("sess1002", oct_text)
            self.assertNotIn("sess1101", oct_text)
            self.assertEqual(oct_text.count("<!-- metis-entry:"), 2)
            self.assertIn("sess1101", nov_text)
            self.assertEqual(nov_text.count("<!-- metis-entry:"), 1)
            self.assertNotIn("sess1001", cfg.handoff_file.read_text(encoding="utf-8"))
            self.assertIn("sess1201", cfg.handoff_file.read_text(encoding="utf-8"))

            s_live = next(r for r in live.mind_results if r.file == "mind/state.md")
            self.assertEqual(
                s_live.archive_files,
                ("mind/archive/state-2026-10.md", "mind/archive/state-2026-11.md"),
            )
            self.assertIn("Old state item", (vault / "mind" / "archive" / "state-2026-10.md").read_text(encoding="utf-8"))
            self.assertIn("Newer state item", (vault / "mind" / "archive" / "state-2026-11.md").read_text(encoding="utf-8"))

            # 5) Re-run is 100% idempotent.
            again = compact_vault(cfg, dry_run=False, now=now)
            self.assertEqual(again.total_archived_entries, 0)
            self.assertFalse(any(r.changed for r in again.mind_results))

    def test_extract_entry_month_fences_prose_metadata_and_invalid_dates(self) -> None:
        fallback = datetime(2026, 12, 15, 23, 30, tzinfo=timezone.utc).date()

        # Header full date & year-month.
        self.assertEqual(_extract_entry_month("## 2026-10-05 Summary", fallback), "2026-10")
        self.assertEqual(_extract_entry_month("## 2026-09 Monthly Notes", fallback), "2026-09")

        # Invalid calendar dates (including Feb 31 and month 13) must NOT mis-bucket to 2026-02 / 2026-13.
        for bad_entry in (
            "- Undated entry without dates",
            "## 2026-02-31 Invalid Feb date",
            "## 2026-13-01 Invalid month",
            "## 2026-02-29 Non-leap year",
            "## 1899-05-01 Out of range year",
            "## 2101-01-01 Out of range future year",
            "- Undated header\n  Remember 2021-04-12 in prose body.",
            "## Undated heading\n```yaml\ndate: 2020-01-15\n```\n",
            "- Undated bullet\n  ```md\n  - date: 2020-01-15\n  ```\n",
            "## Undated heading\ndate: 2026-02-31\n",
            "## Undated heading\ndate: 2026-13-01\n",
        ):
            self.assertEqual(
                _extract_entry_month(bad_entry, fallback),
                "2026-12",
                f"Expected fallback month for: {bad_entry!r}",
            )

        # Unfenced metadata date lines (both YYYY-MM-DD and YYYY-MM, case-insensitive) work.
        self.assertEqual(
            _extract_entry_month("## Undated heading\nDate: 2026-08-19\n- Body", fallback),
            "2026-08",
        )
        self.assertEqual(
            _extract_entry_month("- Undated bullet\n  - date: 2026-07\n  detail", fallback),
            "2026-07",
        )

        # End-to-end compaction verifies fenced/invalid dates go to fallback month (never 2020-01 or 2026-02).
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[compact]\ndecisions_max_entries = 1\n")
            _write(
                vault / "mind" / "decisions.md",
                "\n".join(
                    [
                        "# Decisions",
                        "",
                        "## 2026-02-31 Bad Calendar Header",
                        "```yaml",
                        "date: 2020-01-15",
                        "```",
                        "Prose reference to 2021-05-01.",
                        "",
                        "## 2026-13-01 Bad Month Header",
                        "Body text.",
                        "",
                        "## 2026-12-10 Active Decision",
                        "Keep active.",
                        "",
                    ]
                ),
            )
            cfg = load_config(vault, require_file=True)
            rep = compact_vault(cfg, now=datetime(2026, 12, 15, tzinfo=timezone.utc))
            dec_res = next(r for r in rep.mind_results if r.file == "mind/decisions.md")
            self.assertEqual(dec_res.archive_files, ("mind/archive/decisions-2026-12.md",))
            self.assertFalse((vault / "mind" / "archive" / "decisions-2026-02.md").exists())
            self.assertFalse((vault / "mind" / "archive" / "decisions-2020-01.md").exists())

    def test_stream_recursion_guard_when_archive_dir_inside_stream(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                '[compact]\nstream_keep_days = 7\narchive_dir = "stream/archive"\n',
            )
            old_active = _write(vault / "stream" / "2020-01-01-dev.md", "# Active Old\n- move once\n")
            already_arch = _write(
                vault / "stream" / "archive" / "stream" / "2019-05-01-old.md",
                "# Already Archived\n- must not nest\n",
            )
            cfg = load_config(vault, require_file=True)
            now = datetime(2026, 12, 15, 10, 0, tzinfo=timezone.utc)

            r1 = compact_vault(cfg, now=now)
            self.assertEqual(r1.moved_files, ("stream/2020-01-01-dev.md",))
            self.assertEqual(r1.kept_files, ())
            self.assertFalse(old_active.exists())
            self.assertTrue((vault / "stream" / "archive" / "stream" / "2020-01-01-dev.md").is_file())
            self.assertTrue(already_arch.is_file())
            self.assertFalse((vault / "stream" / "archive" / "stream" / "archive").exists())

            r2 = compact_vault(cfg, now=now)
            self.assertEqual(r2.moved_files, ())
            self.assertEqual(r2.kept_files, ())
            self.assertFalse((vault / "stream" / "archive" / "stream" / "archive").exists())

    def test_v068_bug_hunter_utc_now_file_archive_dir_and_multimonth_decision_crash_recovery(
        self,
    ) -> None:
        from datetime import timedelta
        import metis.compact as compact_mod
        from metis.doctor import run_doctor

        with tempfile.TemporaryDirectory() as tmp:
            # 1) Non-UTC `now` crossing month boundary converts to UTC before bucketing undated entries.
            vault = Path(tmp) / "vault_tz"
            _write(vault / CONFIG_FILENAME, "[compact]\nstate_max_entries = 1\n")
            _write(vault / "mind" / "state.md", "# State\n\n- Undated old bullet\n- Latest bullet\n")
            cfg = load_config(vault, require_file=True)
            now_plus3 = datetime(2026, 12, 1, 1, 0, tzinfo=timezone(timedelta(hours=3)))  # 2026-11-30T22:00Z
            rep_tz = compact_vault(cfg, now=now_plus3)
            st_res = next(r for r in rep_tz.mind_results if r.file == "mind/state.md")
            self.assertEqual(st_res.archive_files, ("mind/archive/state-2026-11.md",))
            self.assertTrue((vault / "mind" / "archive" / "state-2026-11.md").is_file())
            self.assertFalse((vault / "mind" / "archive" / "state-2026-12.md").exists())

            # 2) Regular file at `compact_archive_dir` fails closed with ValueError (and doctor catches it cleanly).
            vault_file = Path(tmp) / "vault_file"
            _write(vault_file / CONFIG_FILENAME, "[compact]\nstate_max_entries = 1\n")
            _write(vault_file / "mind" / "state.md", "# State\n\n- Old\n- New\n")
            _write(vault_file / "mind" / "archive", "not a directory\n")
            cfg_file = load_config(vault_file, require_file=True)
            with self.assertRaises(ValueError):
                compact_vault(cfg_file, dry_run=True)
            with self.assertRaises(ValueError):
                compact_vault(cfg_file, dry_run=False)
            doc = run_doctor(cfg_file, probe_python=False)
            self.assertTrue(doc.memory_hygiene.has_issues)

            # 3) Multi-month handoff crash recovery WITH Decision promotion leaves zero duplicates.
            vault_rec = Path(tmp) / "vault_rec"
            _write(vault_rec / CONFIG_FILENAME, "[compact]\nhandoff_max_entries = 1\n")
            handoff_initial = (
                "# Handoff\n\n"
                "## 2026-10-05 09:00 · claude · sessaaaa\n"
                "- **Decision:** Keep monthly archives.\n\n"
                "## 2026-11-12 10:00 · codex · sessbbbb\n"
                "- **Decision:** Isolate mind/archive.\n\n"
                "## 2026-12-01 11:00 · hermes · sesscccc\n"
                "- Active card.\n"
            )
            _write(vault_rec / "mind" / "handoff.md", handoff_initial)
            cfg_rec = load_config(vault_rec, require_file=True)

            real_atomic = compact_mod.atomic_write_text
            calls = {"n": 0}

            def fail_on_second_month(path: Path, text: str) -> None:
                calls["n"] += 1
                if calls["n"] == 2:
                    raise OSError("Simulated crash on second monthly archive")
                real_atomic(path, text)

            with mock.patch.object(compact_mod, "atomic_write_text", side_effect=fail_on_second_month):
                with self.assertRaises(OSError):
                    compact_vault(cfg_rec, now=datetime(2026, 12, 10, tzinfo=timezone.utc))

            # Source handoff untouched; first monthly file persisted.
            self.assertEqual((vault_rec / "mind" / "handoff.md").read_text(encoding="utf-8"), handoff_initial)
            self.assertTrue((vault_rec / "mind" / "archive" / "handoff-2026-10.md").is_file())
            self.assertFalse((vault_rec / "mind" / "archive" / "handoff-2026-11.md").exists())

            # Re-run recovers cleanly: skips already-archived Oct entry, archives Nov, promotes both decisions once.
            rec_rep = compact_vault(cfg_rec, now=datetime(2026, 12, 10, tzinfo=timezone.utc))
            h_res = next(r for r in rec_rep.mind_results if r.file == "mind/handoff.md")
            self.assertEqual(h_res.already_archived, 1)
            self.assertEqual(h_res.archived_entries, 1)
            self.assertEqual(h_res.promoted_decisions, 2)
            self.assertEqual(
                h_res.archive_files,
                ("mind/archive/handoff-2026-10.md", "mind/archive/handoff-2026-11.md"),
            )
            dec_text = cfg_rec.decisions_file.read_text(encoding="utf-8")
            self.assertEqual(dec_text.count("Keep monthly archives."), 1)
            self.assertEqual(dec_text.count("Isolate mind/archive."), 1)

    def test_extract_entry_timestamp_formats_validation_and_fences(self) -> None:
        self.assertEqual(
            _extract_entry_timestamp("## 2026-12-08 14:30 · claude · abcd1234"),
            (2026, 12, 8, 14, 30, 0),
        )
        self.assertEqual(
            _extract_entry_timestamp("## 2026-12-08T14:30:45Z"),
            (2026, 12, 8, 14, 30, 45),
        )
        self.assertEqual(
            _extract_entry_timestamp("- [2026-12-08 09:15] Completed"),
            (2026, 12, 8, 9, 15, 0),
        )
        self.assertEqual(
            _extract_entry_timestamp("- [2026-11-01] Date-only bullet"),
            (2026, 11, 1, 0, 0, 0),
        )
        self.assertEqual(
            _extract_entry_timestamp("## 2026-09 Monthly Notes"),
            (2026, 9, 0, 0, 0, 0),
        )
        # Earlier invalid date does not block a later valid date on first_line.
        self.assertEqual(
            _extract_entry_timestamp("## 2026-02-31 bad vs 2026-12-08 07:05 good"),
            (2026, 12, 8, 7, 5, 0),
        )
        # Invalid attached time keeps valid date with (0, 0, 0) time.
        self.assertEqual(
            _extract_entry_timestamp("## 2026-12-08 25:99 invalid time"),
            (2026, 12, 8, 0, 0, 0),
        )
        # Unfenced metadata date lines with and without time.
        self.assertEqual(
            _extract_entry_timestamp("## Undated heading\n  Date: 2026-08-19T14:30:15\n- Body"),
            (2026, 8, 19, 14, 30, 15),
        )
        self.assertEqual(
            _extract_entry_timestamp("- Undated bullet\n  - date: 2026-07\n  detail"),
            (2026, 7, 0, 0, 0, 0),
        )
        # Fenced metadata, arbitrary prose dates, and out-of-range/invalid dates return None.
        for bad in (
            "- Undated bullet\n  Remember 2021-04-12 in prose.",
            "## Undated\n```yaml\ndate: 2020-01-15 10:00\n```\n",
            "## 2026-02-31 12:00 Invalid calendar",
            "## 1899-12-31 Too old",
            "## 2101-01-01 Too far",
        ):
            self.assertIsNone(_extract_entry_timestamp(bad), f"Expected None for {bad!r}")

    def test_reverse_chronological_handoff_archives_oldest_first_for_entries_and_chars(self) -> None:
        from metis.doctor import run_doctor

        card_d = "\n".join(
            [
                "## 2026-12-10 16:00 · hermes · dddd4444",
                "- **Decision (Active):** Keep newest active.",
                "- Latest summary.",
            ]
        )
        card_c = "\n".join(
            [
                "## 2026-12-03 09:30 · codex · cccc3333",
                "- Mid-recent summary.",
            ]
        )
        card_b = "\n".join(
            [
                "## 2026-11-28 18:00 · claude · bbbb2222",
                "- **Decision (MonthSplit):** Route each card to its own month.",
                "- November later card.",
            ]
        )
        card_a = "\n".join(
            [
                "## 2026-11-10 08:00 · claude · aaaa1111",
                "- **Decision:** Archive oldest cards first.",
                "- November earlier card.",
            ]
        )
        reverse_handoff = f"# Session Handoff\n\n{card_d}\n\n{card_c}\n\n{card_b}\n\n{card_a}\n"
        expected_kept = f"# Session Handoff\n\n{card_d}\n\n{card_c}\n"
        now = datetime(2026, 12, 12, 10, 0, tzinfo=timezone.utc)

        for mode_label, config_body in (
            ("entries", "[compact]\nhandoff_max_entries = 2\nhandoff_max_chars = 0\n"),
            (
                "chars",
                f"[compact]\nhandoff_max_entries = 10\nhandoff_max_chars = {len(expected_kept)}\n",
            ),
        ):
            with self.subTest(mode=mode_label), tempfile.TemporaryDirectory() as tmp:
                vault = Path(tmp) / "vault"
                _write(vault / CONFIG_FILENAME, config_body)
                _write(vault / "mind" / "handoff.md", reverse_handoff)
                cfg = load_config(vault, require_file=True)

                # Doctor + CLI --dry-run --json parity before live compaction.
                doc_before = run_doctor(cfg, probe_python=False, now=now)
                self.assertTrue(doc_before.memory_hygiene.needs_compact)
                self.assertEqual(
                    doc_before.memory_hygiene.mind_overflows,
                    ({"file": "mind/handoff.md", "total_entries": 4, "overflow_entries": 2},),
                )

                buf_dry = io.StringIO()
                with redirect_stdout(buf_dry):
                    rc_dry = cli_main(["compact", "--vault", str(vault), "--strict", "--dry-run", "--json"])
                self.assertEqual(rc_dry, 0)
                dry_json = json.loads(buf_dry.getvalue())
                self.assertEqual(dry_json["total_archived_entries"], 2)
                self.assertEqual(dry_json["total_promoted_decisions"], 2)
                h_dry = next(r for r in dry_json["mind_results"] if r["file"] == "mind/handoff.md")
                self.assertEqual(h_dry["kept_entries"], 2)
                self.assertEqual(h_dry["archive_files"], ["mind/archive/handoff-2026-11.md"])
                self.assertFalse((vault / "mind" / "archive").exists())
                self.assertFalse((vault / "mind" / "decisions.md").exists())

                # Live CLI --json run archives oldest 2 cards (aaaa1111 then bbbb2222) and keeps newest 2 in original order.
                buf_live = io.StringIO()
                with redirect_stdout(buf_live):
                    rc_live = cli_main(["compact", "--vault", str(vault), "--strict", "--json"])
                self.assertEqual(rc_live, 0)
                live_json = json.loads(buf_live.getvalue())
                self.assertEqual(live_json["total_archived_entries"], 2)
                self.assertEqual(live_json["total_promoted_decisions"], 2)

                kept_text = cfg.handoff_file.read_text(encoding="utf-8")
                self.assertEqual(kept_text, expected_kept)
                self.assertLess(kept_text.index("dddd4444"), kept_text.index("cccc3333"))

                arch_text = (vault / "mind" / "archive" / "handoff-2026-11.md").read_text(encoding="utf-8")
                self.assertIn("aaaa1111", arch_text)
                self.assertIn("bbbb2222", arch_text)
                self.assertNotIn("cccc3333", arch_text)
                self.assertNotIn("dddd4444", arch_text)
                self.assertLess(arch_text.index("aaaa1111"), arch_text.index("bbbb2222"))

                dec_text = cfg.decisions_file.read_text(encoding="utf-8")
                self.assertIn("Archive oldest cards first.", dec_text)
                self.assertIn("Route each card to its own month.", dec_text)
                self.assertNotIn("Keep newest active.", dec_text)
                self.assertLess(
                    dec_text.index("Archive oldest cards first."),
                    dec_text.index("Route each card to its own month."),
                )

                # Doctor and repeat run confirm 100% parity & idempotency.
                doc_after = run_doctor(cfg, probe_python=False, now=now)
                self.assertFalse(doc_after.memory_hygiene.needs_compact)
                self.assertEqual(doc_after.memory_hygiene.mind_overflows, ())
                repeat = compact_vault(cfg, now=now)
                self.assertEqual(repeat.total_archived_entries, 0)
                self.assertEqual(repeat.total_promoted_decisions, 0)
                self.assertFalse(any(r.changed for r in repeat.mind_results))

    def test_chronological_decisions_archives_oldest_first_under_entries_and_chars(self) -> None:
        entries = [
            "## 2026-09-01 ADR-1\nOldest September decision.",
            "## 2026-10-12 ADR-2\nSecond October decision.",
            "## 2026-11-05 ADR-3\nThird November decision.",
            "## 2026-12-01 ADR-4\nNewest December decision.",
        ]
        decisions_doc = "# Decisions\n\n" + "\n\n".join(entries) + "\n"
        expected_kept = "# Decisions\n\n" + "\n\n".join(entries[2:]) + "\n"

        for mode_label, config_body in (
            ("entries", "[compact]\ndecisions_max_entries = 2\ndecisions_max_chars = 0\n"),
            (
                "chars",
                f"[compact]\ndecisions_max_entries = 10\ndecisions_max_chars = {len(expected_kept)}\n",
            ),
        ):
            with self.subTest(mode=mode_label), tempfile.TemporaryDirectory() as tmp:
                vault = Path(tmp) / "vault"
                _write(vault / CONFIG_FILENAME, config_body)
                _write(vault / "mind" / "decisions.md", decisions_doc)
                cfg = load_config(vault, require_file=True)

                rep = compact_vault(cfg, now=datetime(2026, 12, 15, tzinfo=timezone.utc))
                res = next(r for r in rep.mind_results if r.file == "mind/decisions.md")
                self.assertTrue(res.changed)
                self.assertEqual(res.archived_entries, 2)
                self.assertEqual(res.kept_entries, 2)
                self.assertEqual(
                    res.archive_files,
                    ("mind/archive/decisions-2026-09.md", "mind/archive/decisions-2026-10.md"),
                )
                self.assertEqual(cfg.decisions_file.read_text(encoding="utf-8"), expected_kept)
                self.assertIn(
                    "ADR-1",
                    (vault / "mind" / "archive" / "decisions-2026-09.md").read_text(encoding="utf-8"),
                )
                self.assertIn(
                    "ADR-2",
                    (vault / "mind" / "archive" / "decisions-2026-10.md").read_text(encoding="utf-8"),
                )

    def test_scrambled_dates_and_same_day_timestamps_archive_oldest_with_clean_spacing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\ndecisions_max_entries = 2\nhandoff_max_entries = 1\nstate_max_entries = 1\n",
            )
            # 1) Scrambled months (Nov, Sep, Dec, Oct) -> removes non-adjacent middle (Sep) & trailing (Oct)
            #    while preserving clean blank-line separation between Nov and Dec.
            _write(
                vault / "mind" / "decisions.md",
                "\n".join(
                    [
                        "# Decisions",
                        "",
                        "## 2026-11-15 Nov Entry",
                        "Keep November.",
                        "",
                        "## 2026-09-03 Sep Entry",
                        "Archive September first.",
                        "",
                        "## 2026-12-01 Dec Entry",
                        "Keep December.",
                        "",
                        "## 2026-10-20 Oct Entry",
                        "Archive October second.",
                        "",
                    ]
                ),
            )
            # 2) Same-day HH:MM and YYYY-MM-DDTHH:MM:SS ordering in scrambled handoff cards.
            _write(
                vault / "mind" / "handoff.md",
                "\n".join(
                    [
                        "# Session Handoff",
                        "",
                        "## 2026-12-08T18:30:00Z · hermes · eve33333",
                        "- Evening ISO card.",
                        "",
                        "## 2026-12-08 09:00 · claude · mor11111",
                        "- Morning card (oldest same-day).",
                        "",
                        "## 2026-12-08 14:15 · codex · aft22222",
                        "- Afternoon card.",
                        "",
                    ]
                ),
            )
            # 3) Scrambled unfenced `date:` metadata lines with same-day timestamps in state bullets.
            _write(
                vault / "mind" / "state.md",
                "\n".join(
                    [
                        "# Active State",
                        "",
                        "- Latest task",
                        "  date: 2026-12-05T18:00:00",
                        "- Earliest task",
                        "  date: 2026-12-05 09:00",
                        "- Middle task",
                        "  date: 2026-12-05 13:30",
                        "",
                    ]
                ),
            )

            cfg = load_config(vault, require_file=True)
            rep = compact_vault(cfg, now=datetime(2026, 12, 15, tzinfo=timezone.utc))
            self.assertEqual(rep.total_archived_entries, 6)

            dec_kept = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertEqual(
                dec_kept,
                "# Decisions\n\n## 2026-11-15 Nov Entry\nKeep November.\n\n## 2026-12-01 Dec Entry\nKeep December.\n",
            )
            self.assertNotIn("\n\n\n", dec_kept)
            self.assertIn(
                "Sep Entry",
                (vault / "mind" / "archive" / "decisions-2026-09.md").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "Oct Entry",
                (vault / "mind" / "archive" / "decisions-2026-10.md").read_text(encoding="utf-8"),
            )

            h_kept = cfg.handoff_file.read_text(encoding="utf-8")
            self.assertIn("eve33333", h_kept)
            self.assertNotIn("mor11111", h_kept)
            self.assertNotIn("aft22222", h_kept)
            h_arch = (vault / "mind" / "archive" / "handoff-2026-12.md").read_text(encoding="utf-8")
            self.assertLess(h_arch.index("mor11111"), h_arch.index("aft22222"))

            s_kept = cfg.state_file.read_text(encoding="utf-8")
            self.assertIn("Latest task", s_kept)
            self.assertNotIn("Earliest task", s_kept)
            self.assertNotIn("Middle task", s_kept)
            s_arch = (vault / "mind" / "archive" / "state-2026-12.md").read_text(encoding="utf-8")
            self.assertLess(s_arch.index("Earliest task"), s_arch.index("Middle task"))

    def test_mixed_dated_undated_tie_breaking_and_reverse_min_one_giant_newest_entry(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[compact]",
                        "state_max_entries = 2",
                        "memory_max_entries = 1",
                        "decisions_max_entries = 2",
                        "handoff_max_entries = 10",
                        "handoff_max_chars = 120",
                    ]
                )
                + "\n",
            )
            # 1) Mixed dated + undated: dated historical items archive oldest-first while timeless bullets stay active.
            _write(
                vault / "mind" / "state.md",
                "\n".join(
                    [
                        "# Active State",
                        "",
                        "- Timeless active rule A",
                        "- [2026-11-20] Dated historical B",
                        "- [2026-10-05] Dated historical A",
                        "- Timeless active rule B",
                        "",
                    ]
                ),
            )
            # 2) Purely undated: backward-compatible top-down FIFO.
            _write(
                vault / "mind" / "memory.md",
                "# Memory\n\n- Undated 1\n- Undated 2\n- Undated 3\n",
            )
            # 3) Equal-timestamp tie-breaking: first occurrence in file archives before later equal-timestamp entry.
            _write(
                vault / "mind" / "decisions.md",
                "\n".join(
                    [
                        "# Decisions",
                        "",
                        "## 2026-11-01 First same-day",
                        "One.",
                        "",
                        "## 2026-11-02 Newer day",
                        "Two.",
                        "",
                        "## 2026-11-01 Second same-day",
                        "Three.",
                        "",
                    ]
                ),
            )
            # 4) Reverse-chronological min-1 newest entry preserved at TOP even when alone > handoff_max_chars.
            giant_newest = "## 2026-12-10 15:00 · claude · new11111\n- Giant newest card: " + ("x" * 180)
            small_older = "## 2026-12-01 09:00 · codex · old22222\n- Small older card."
            _write(
                vault / "mind" / "handoff.md",
                f"# Session Handoff\n\n{giant_newest}\n\n{small_older}\n",
            )

            cfg = load_config(vault, require_file=True)
            now = datetime(2026, 12, 15, tzinfo=timezone.utc)
            rep = compact_vault(cfg, now=now)

            self.assertEqual(
                cfg.state_file.read_text(encoding="utf-8"),
                "# Active State\n\n- Timeless active rule A\n- Timeless active rule B\n",
            )
            self.assertIn(
                "Dated historical A",
                (vault / "mind" / "archive" / "state-2026-10.md").read_text(encoding="utf-8"),
            )
            self.assertIn(
                "Dated historical B",
                (vault / "mind" / "archive" / "state-2026-11.md").read_text(encoding="utf-8"),
            )

            self.assertEqual(
                cfg.memory_file.read_text(encoding="utf-8"),
                "# Memory\n\n- Undated 3\n",
            )
            mem_arch = (vault / "mind" / "archive" / "memory-2026-12.md").read_text(encoding="utf-8")
            self.assertLess(mem_arch.index("Undated 1"), mem_arch.index("Undated 2"))

            dec_kept = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertNotIn("First same-day", dec_kept)
            self.assertIn("Newer day", dec_kept)
            self.assertIn("Second same-day", dec_kept)
            self.assertLess(dec_kept.index("Newer day"), dec_kept.index("Second same-day"))
            self.assertIn(
                "First same-day",
                (vault / "mind" / "archive" / "decisions-2026-11.md").read_text(encoding="utf-8"),
            )

            h_res = next(r for r in rep.mind_results if r.file == "mind/handoff.md")
            self.assertTrue(h_res.changed)
            self.assertEqual(h_res.archived_entries, 1)
            self.assertEqual(h_res.kept_entries, 1)
            self.assertGreater(h_res.kept_chars, 120)
            self.assertEqual(
                cfg.handoff_file.read_text(encoding="utf-8"),
                f"# Session Handoff\n\n{giant_newest}\n",
            )
            h_arch = (vault / "mind" / "archive" / "handoff-2026-12.md").read_text(encoding="utf-8")
            self.assertIn("old22222", h_arch)
            self.assertNotIn("new11111", h_arch)

            # Repeat run stays 100% idempotent even though kept giant newest card exceeds handoff_max_chars.
            again = compact_vault(cfg, now=now)
            self.assertEqual(again.total_archived_entries, 0)
            self.assertFalse(any(r.changed for r in again.mind_results))

    def test_v069_bug_hunter_iso_offsets_header_ym_shadowing_quoted_bold_meta_and_malformed_seconds(
        self,
    ) -> None:
        from metis.compact import _extract_entry_timestamp

        # 1) ISO-8601 timezone offsets normalize to UTC (while space-separated ranges like 09:00-10:00 stay safe).
        self.assertEqual(
            _extract_entry_timestamp("## 2026-12-01T01:00:00+03:00 · claude · old11111"),
            (2026, 11, 30, 22, 0, 0),
        )
        self.assertEqual(
            _extract_entry_timestamp("## 2026-11-30T23:30:00Z · codex · new22222"),
            (2026, 11, 30, 23, 30, 0),
        )
        self.assertEqual(
            _extract_entry_timestamp("## 2026-12-08 09:00-10:00 Standup"),
            (2026, 12, 8, 9, 0, 0),
        )
        # Single-digit hour parses cleanly; malformed 3-digit seconds do not backtrack into 09:30:00.
        self.assertEqual(
            _extract_entry_timestamp("## 2026-12-08 9:30 Morning note"),
            (2026, 12, 8, 9, 30, 0),
        )
        self.assertEqual(
            _extract_entry_timestamp("## 2026-12-08 09:30:451 Malformed seconds"),
            (2026, 12, 8, 0, 0, 0),
        )
        # Quoted, bolded, and hyphen-suffixed `date:` metadata lines parse cleanly.
        self.assertEqual(
            _extract_entry_timestamp("- Item\n  - date: \"2025-01-10\""),
            (2025, 1, 10, 0, 0, 0),
        )
        self.assertEqual(
            _extract_entry_timestamp("- Item\n  - **Date:** 2026-11-02 14:30"),
            (2026, 11, 2, 14, 30, 0),
        )
        self.assertEqual(
            _extract_entry_timestamp("- Item\n  date: 2026-12-08-01"),
            (2026, 12, 8, 0, 0, 0),
        )
        # Header-only YYYY-MM does NOT shadow a more specific unfenced `date: YYYY-MM-DD`.
        self.assertEqual(
            _extract_entry_timestamp("## 2026-11 API Refactor\n  date: 2026-11-25\n- Newer."),
            (2026, 11, 25, 0, 0, 0),
        )

        # End-to-end compaction verifies offset ordering, monthly UTC bucketing, header-YM override, and quoted date:.
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nhandoff_max_entries = 1\ndecisions_max_entries = 1\nstate_max_entries = 1\n",
            )
            _write(
                vault / "mind" / "handoff.md",
                "# Handoff\n\n"
                "## 2026-12-01T01:00:00+03:00 · claude · old11111\n- Older in UTC.\n\n"
                "## 2026-11-30T23:30:00Z · codex · new22222\n- Newer in UTC.\n",
            )
            _write(
                vault / "mind" / "decisions.md",
                "# Decisions\n\n"
                "## 2026-11 API Refactor\n  date: 2026-11-25\n- Newer Nov 25 decision.\n\n"
                "## 2026-11-10 Hotfix\n- Older Nov 10 decision.\n",
            )
            _write(
                vault / "mind" / "state.md",
                "# State\n\n"
                "- Historical 2025 item\n  - date: \"2025-01-10\"\n"
                "- [2026-12-10] Current item\n",
            )
            cfg = load_config(vault, require_file=True)
            rep = compact_vault(cfg, now=datetime(2026, 12, 15, tzinfo=timezone.utc))

            # Handoff: old11111 (2026-11-30 22:00 UTC) archived to 2026-11; new22222 kept!
            h_res = next(r for r in rep.mind_results if r.file == "mind/handoff.md")
            self.assertEqual(h_res.archive_files, ("mind/archive/handoff-2026-11.md",))
            self.assertIn("new22222", cfg.handoff_file.read_text(encoding="utf-8"))
            self.assertNotIn("old11111", cfg.handoff_file.read_text(encoding="utf-8"))

            # Decisions: Nov 10 archived, Nov 25 (with YYYY-MM header + full date:) kept!
            self.assertIn("API Refactor", cfg.decisions_file.read_text(encoding="utf-8"))
            self.assertNotIn("Hotfix", cfg.decisions_file.read_text(encoding="utf-8"))

            # State: quoted 2025-01-10 archived to 2025-01, 2026-12-10 kept!
            self.assertIn("Current item", cfg.state_file.read_text(encoding="utf-8"))
            self.assertNotIn("Historical 2025", cfg.state_file.read_text(encoding="utf-8"))
            self.assertTrue((vault / "mind" / "archive" / "state-2025-01.md").is_file())


if __name__ == "__main__":
    unittest.main()
