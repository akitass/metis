"""Unit tests for `metis checkpoint`, `metis brief`, and `metis doctor` nested-git boundary audit."""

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

from metis.__main__ import main as cli_main
from metis.checkpoints import (
    build_brief,
    format_brief_human,
    record_checkpoint,
    redact_secrets,
    validate_checkpoint_link,
)
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.doctor import format_doctor_report, run_doctor
from metis.handoff import upsert_handoff_card


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class TestCheckpointsAndBrief(unittest.TestCase):
    def test_checkpoint_on_demand_idempotent_redaction_and_privacy_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                '[vault]\nname = "TraceVault"\n[privacy]\nexclude_paths = ["confidential"]\n',
            )
            _write(vault / "02-projects" / "app.md", "# App\nPublic note.\n")
            _write(
                vault / "02-projects" / "secret-note.md",
                "---\nvisibility: private\n---\n# Secret\n",
            )
            _write(vault / "private" / "diary.md", "# Diary\nPrivate.\n")
            _write(vault / "confidential" / "hr.md", "# HR\nExcluded.\n")

            cfg = load_config(vault, require_file=True)
            self.assertFalse((vault / "stream").exists())

            now = datetime(2026, 12, 8, 14, 0, tzinfo=timezone.utc)
            secret_summary = (
                "Finished deploy using key sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234 "
                "and token ghp_1234567890abcdefghijklmnopqrstuv "
                "plus Bearer supersecretbearertoken123456 "
                "and touched private/diary.md"
            )

            res1 = record_checkpoint(
                cfg,
                harness="claude",
                event_id="evt-001",
                session="sess-1234abcd",
                summary=secret_summary,
                refs=[
                    "02-projects/app.md",
                    "private/diary.md",
                    "confidential/hr.md",
                    "02-projects/secret-note.md",
                    ".git/config",
                    "../outside.md",
                ],
                links=["https://github.com/akitass/metis/pull/42", "http://example.com/spec"],
                now=now,
            )
            self.assertTrue(res1.created)
            self.assertFalse(res1.duplicate)
            self.assertTrue((vault / "stream" / "checkpoints.jsonl").is_file())
            self.assertEqual(res1.record.refs, ("02-projects/app.md",))
            self.assertEqual(res1.record.links, ("https://github.com/akitass/metis/pull/42", "http://example.com/spec"))
            # 5 private/hidden/escaping refs + 1 inline private path in summary = 6
            self.assertEqual(res1.record.private_refs_count, 6)
            self.assertGreaterEqual(res1.record.redacted_secrets, 3)

            raw_jsonl = (vault / "stream" / "checkpoints.jsonl").read_text(encoding="utf-8")
            for forbidden in (
                "sk-proj-",
                "ghp_1234567890",
                "supersecretbearertoken",
                "private/diary.md",
                "confidential/hr.md",
                "secret-note.md",
                ".git/config",
                "outside.md",
            ):
                self.assertNotIn(forbidden, raw_jsonl)
            self.assertIn("[REDACTED]", raw_jsonl)
            self.assertIn("[REDACTED_PRIVATE_PATH]", raw_jsonl)

            # Same event_id is strictly idempotent (no duplicate line written).
            res2 = record_checkpoint(
                cfg,
                harness="claude",
                event_id="evt-001",
                session="sess-1234abcd",
                summary="Different text should be ignored for duplicate event_id",
                now=now,
            )
            self.assertFalse(res2.created)
            self.assertTrue(res2.duplicate)
            self.assertEqual(res2.record.summary, res1.record.summary)
            self.assertEqual(len((vault / "stream" / "checkpoints.jsonl").read_text(encoding="utf-8").splitlines()), 1)

            # Link validation strictly allows only http:// / https:// without credentials/secrets.
            self.assertEqual(validate_checkpoint_link("https://example.com/a"), "https://example.com/a")
            for bad_link in (
                "file:///etc/passwd",
                "javascript:alert(1)",
                "ftp://example.com/file",
                "obsidian://open?vault=x",
                "https://user:pass@example.com/repo",
                "https://example.com/?api_key=abcdef123456",
                "https://example.com/#access_token=abcdef123456",
                "https://example.com/?auth_token=abcdef123456",
                "not-a-url",
            ):
                with self.assertRaises(ValueError, msg=f"Should reject link: {bad_link}"):
                    validate_checkpoint_link(bad_link)

            # PEM/PGP blocks, env vars with underscores, special-char passwords, and URL creds redact cleanly.
            pem = "-----BEGIN PGP PRIVATE KEY BLOCK-----\nMIIEowIBAAKCAQEA...\n-----END PGP PRIVATE KEY BLOCK-----"
            red_pem, cnt = redact_secrets(
                f"leaked {pem} OPENAI_API_KEY=skcustomvalue123456 DB_PASSWORD=MyP@ssw0rd!99 "
                "https://secret_token@example.com/api postgres://admin:p@ss@db.local/app"
            )
            self.assertGreaterEqual(cnt, 5)
            for leaked in ("MIIEowIBAAKCAQEA", "skcustomvalue123456", "MyP@ssw0rd!99", "secret_token", "admin:p@ss"):
                self.assertNotIn(leaked, red_pem)

            # Single-file exclude_paths inline redaction + BOM preservation in checkpoints.jsonl.
            _write(
                vault / CONFIG_FILENAME,
                '[vault]\nname = "TraceVault"\n[privacy]\nexclude_paths = ["03-areas/health-secret.md"]\n',
            )
            cfg_file_excl = load_config(vault, require_file=True)
            cp_path = vault / "stream" / "checkpoints.jsonl"
            cp_path.write_bytes(b"\xef\xbb\xbf" + cp_path.read_bytes())
            res_excl = record_checkpoint(
                cfg_file_excl,
                event_id="evt-002",
                summary="Checked 03-areas/health-secret.md notes",
                refs=["02-projects/app.md:ntfs-stream", "C:drive-rel.md"],
                now=now,
            )
            self.assertNotIn("03-areas/health-secret.md", res_excl.record.summary)
            self.assertEqual(res_excl.record.refs, ())
            self.assertEqual(res_excl.record.private_refs_count, 3)
            # First BOM-prefixed record was preserved, not deleted!
            self.assertEqual(len(cp_path.read_text(encoding="utf-8-sig").splitlines()), 2)

            # Relative-path privacy bypass check when cwd is inside `<vault>/private`.
            _write(vault / "private" / "secret.txt", "TOP SECRET\n")
            _write(vault / "private" / "secret.json", '{"summary": "TOP SECRET JSON"}\n')
            old_cwd = Path.cwd()
            try:
                os.chdir(vault / "private")
                with self.assertRaises(ValueError):
                    from metis.checkpoints import read_summary_file

                    read_summary_file(cfg_file_excl, "secret.txt")
                with self.assertRaises(ValueError):
                    from metis.checkpoints import load_checkpoint_input_file

                    load_checkpoint_input_file(cfg_file_excl, "secret.json")
            finally:
                os.chdir(old_cwd)

    def test_cli_checkpoint_flags_file_input_and_brief_human_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "BriefVault"\n')
            _write(vault / "02-projects" / "roadmap.md", "# Roadmap\n")
            _write(vault / "private" / "notes.md", "# Private\n")
            summary_txt = _write(Path(tmp) / "summary.txt", "Shipped checkpoint CLI via summary file.\n")
            payload_json = _write(
                Path(tmp) / "event.json",
                json.dumps(
                    {
                        "harness": "codex",
                        "event_id": "evt-json-1",
                        "session": "sess-99887766",
                        "summary": "Loaded from JSON file",
                        "refs": ["02-projects/roadmap.md", "private/notes.md"],
                        "links": ["https://github.com/akitass/metis"],
                    }
                ),
            )

            # 1) Read-only `metis brief` on vault with NO stream/ or handoff.md creates nothing!
            out_empty = io.StringIO()
            with redirect_stdout(out_empty):
                rc_empty = cli_main(["brief", "--vault", str(vault), "--human"])
            self.assertEqual(rc_empty, 0)
            self.assertIn("Checkpoints: 0 | Active handoff cards: 0", out_empty.getvalue())
            self.assertFalse((vault / "stream").exists())
            self.assertFalse((vault / "mind" / "handoff.md").exists())

            # 2) `metis checkpoint --file` + CLI `--ref` override
            out_c1 = io.StringIO()
            with redirect_stdout(out_c1):
                rc_c1 = cli_main(
                    [
                        "checkpoint",
                        "--vault",
                        str(vault),
                        "--file",
                        str(payload_json),
                        "--json",
                    ]
                )
            self.assertEqual(rc_c1, 0)
            c1 = json.loads(out_c1.getvalue())
            self.assertTrue(c1["created"])
            self.assertEqual(c1["record"]["harness"], "codex")
            self.assertEqual(c1["record"]["refs"], ["02-projects/roadmap.md"])
            self.assertEqual(c1["record"]["private_refs_count"], 1)

            # 3) `metis checkpoint --summary-file` + repeatable --ref/--link
            out_c2 = io.StringIO()
            with redirect_stdout(out_c2):
                rc_c2 = cli_main(
                    [
                        "checkpoint",
                        "--vault",
                        str(vault),
                        "--harness",
                        "claude",
                        "--event-id",
                        "evt-cli-2",
                        "--session",
                        "sess-11223344",
                        "--summary-file",
                        str(summary_txt),
                        "--ref",
                        "02-projects/roadmap.md",
                        "--ref",
                        "private/notes.md",
                        "--link",
                        "https://example.com/a",
                        "--link",
                        "https://example.com/b",
                        "--json",
                    ]
                )
            self.assertEqual(rc_c2, 0)
            c2 = json.loads(out_c2.getvalue())
            self.assertTrue(c2["created"])
            self.assertEqual(len(c2["record"]["links"]), 2)

            # 4) Invalid link rejected with exit code 2.
            err_bad = io.StringIO()
            with redirect_stderr(err_bad):
                rc_bad = cli_main(
                    [
                        "checkpoint",
                        "--vault",
                        str(vault),
                        "--summary",
                        "Bad link test",
                        "--link",
                        "javascript:alert(1)",
                    ]
                )
            self.assertEqual(rc_bad, 2)

            # 5) Private --summary-file rejected fail-closed with exit code 2.
            err_priv = io.StringIO()
            with redirect_stderr(err_priv):
                rc_priv = cli_main(
                    [
                        "checkpoint",
                        "--vault",
                        str(vault),
                        "--summary-file",
                        str(vault / "private" / "notes.md"),
                    ]
                )
            self.assertEqual(rc_priv, 2)

            # 6) Add active handoff card and later privatize `02-projects/roadmap.md` to test
            #    defense-in-depth hiding in `metis brief`!
            cfg = load_config(vault, require_file=True)
            upsert_handoff_card(
                cfg,
                session_id="sess-11223344",
                label="claude",
                body="- Ready for review.\n- Next: tag release.",
            )
            _write(vault / "02-projects" / "roadmap.md", "---\nvisibility: private\n---\n# Now Private\n")

            out_brief_h = io.StringIO()
            with redirect_stdout(out_brief_h):
                rc_bh = cli_main(["brief", "--vault", str(vault), "--days", "7", "--human"])
            self.assertEqual(rc_bh, 0)
            human_text = out_brief_h.getvalue()
            self.assertIn("Metis Brief — BriefVault (last 7 day(s))", human_text)
            self.assertIn("Ready for review.", human_text)
            self.assertIn("Shipped checkpoint CLI via summary file.", human_text)
            self.assertIn("Private references hidden: 4", human_text)
            self.assertNotIn("02-projects/roadmap.md", human_text)
            self.assertNotIn("private/notes.md", human_text)

            out_brief_j = io.StringIO()
            with redirect_stdout(out_brief_j):
                rc_bj = cli_main(["brief", "--vault", str(vault), "--days", "7", "--json"])
            self.assertEqual(rc_bj, 0)
            brief_data = json.loads(out_brief_j.getvalue())
            self.assertEqual(brief_data["checkpoint_count"], 2)
            self.assertEqual(brief_data["handoff_count"], 1)
            self.assertEqual(brief_data["private_refs_count"], 4)
            self.assertEqual(brief_data["checkpoints"][0]["refs"], [])

            # 7) `--days` window excludes old checkpoints.
            old_ts = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)
            now_ts = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)
            record_checkpoint(cfg, event_id="evt-old", summary="Very old item", now=old_ts)
            brief_7d = build_brief(cfg, days=7, now=now_ts)
            self.assertNotIn("evt-old", [c.event_id for c in brief_7d.checkpoints])
            self.assertIn("Metis Brief", format_brief_human(brief_7d))

            # 8) `--human --json` together rejected with exit code 2.
            err_both = io.StringIO()
            with redirect_stderr(err_both):
                rc_both = cli_main(["brief", "--vault", str(vault), "--human", "--json"])
            self.assertEqual(rc_both, 2)


class TestDoctorWorkspaceBoundary(unittest.TestCase):
    def test_doctor_warns_readonly_on_nested_git_and_ignores_root_and_private_git(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "BoundaryVault"\n')
            # Root `.git` and hidden dot-dir `.obsidian/.../.git` must NOT trigger warnings.
            _write(vault / ".git" / "HEAD", "ref: refs/heads/main\n")
            _write(vault / ".obsidian" / "plugins" / "demo" / ".git" / "HEAD", "ref: refs/heads/main\n")
            # Nested `.git` inside `private/` must be pruned (privacy hard boundary).
            _write(vault / "private" / "secret-repo" / ".git" / "HEAD", "ref: refs/heads/main\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                clean_report = run_doctor(cfg, probe_python=False)
                self.assertFalse(clean_report.has_issues)
                self.assertEqual(clean_report.config.nested_git_repos, ())
                self.assertFalse(any("nested Git" in w for w in clean_report.warnings))

                # Add nested `.git` dir and nested `.git` submodule file in public subdirs.
                nested_dir_git = _write(vault / "02-projects" / "cloned-app" / ".git" / "HEAD", "ref: refs/heads/main\n")
                nested_file_git = _write(vault / "02-projects" / "submod" / ".git", "gitdir: ../.git/modules/submod\n")

                warn_report = run_doctor(cfg, probe_python=False)
                # Warning ONLY (never a fatal error, never deletes or moves files!).
                self.assertFalse(warn_report.has_issues)
                self.assertTrue(warn_report.to_dict()["ok"])
                self.assertEqual(
                    warn_report.config.nested_git_repos,
                    ("02-projects/cloned-app/.git", "02-projects/submod/.git"),
                )
                self.assertTrue(any("nested Git repositories" in w for w in warn_report.warnings))
                formatted = format_doctor_report(warn_report)
                self.assertIn("02-projects/cloned-app/.git", formatted)
                self.assertNotIn("secret-repo", formatted)

                # Verify strictly read-only: files untouched on disk!
                self.assertTrue(nested_dir_git.is_file())
                self.assertTrue(nested_file_git.is_file())


    def test_record_checkpoint_daily_markdown_idempotency_privacy_and_engine_interop(self) -> None:
        from metis.checkpoints import DAILY_OUTCOMES_NOTICE, format_checkpoint_result
        from metis.compact import compact_vault
        from metis.lint import run_lint
        from metis.search import search_vault

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                '[vault]\nname = "DailyOutcomesVault"\ntimezone = "UTC"\n[privacy]\nexclude_paths = ["secret-area"]\n',
            )
            _write(vault / "02-projects" / "app.md", "# App\nCore project doc.\n")
            png_path = vault / "02-projects" / "diagram.png"
            png_path.parent.mkdir(parents=True, exist_ok=True)
            # Real non-UTF-8 PNG header bytes to verify binary assets are not misclassified as private.
            png_path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\xfd")
            _write(
                vault / "02-projects" / "hidden.md",
                "---\nvisibility: private\n---\n# Hidden\n",
            )
            _write(vault / "private" / "diary.md", "# Diary\nPrivateDiary999\n")
            _write(vault / "secret-area" / "hr.md", "# HR\nExcludedHR\n")

            cfg = load_config(vault, require_file=True)
            t1 = datetime(2026, 12, 10, 14, 5, tzinfo=timezone.utc)
            t2 = datetime(2026, 12, 10, 16, 40, tzinfo=timezone.utc)
            t_old = datetime(2026, 11, 1, 9, 0, tzinfo=timezone.utc)

            res1 = record_checkpoint(
                cfg,
                harness="antigravity",
                event_id="evt-day-1",
                session="sess-1",
                summary="Shipped DailyMilestoneAlpha using token sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234 and private/diary.md",
                refs=[
                    "02-projects/app.md",
                    "02-projects/diagram.png",
                    "02-projects/not-yet-created.md",
                    "private/diary.md",
                    "secret-area/hr.md",
                    "02-projects/hidden.md",
                ],
                links=["https://github.com/akitass/metis/pull/99"],
                now=t1,
            )
            daily_file = vault / "stream" / "2026-12-10.md"
            self.assertTrue(res1.created)
            self.assertEqual(res1.daily_log_file, "stream/2026-12-10.md")
            self.assertTrue(daily_file.is_file())
            self.assertIn("Daily log: stream/2026-12-10.md", format_checkpoint_result(res1))

            text1 = daily_file.read_text(encoding="utf-8")
            self.assertIn("# Daily Outcomes — 2026-12-10", text1)
            self.assertIn(DAILY_OUTCOMES_NOTICE, text1)
            self.assertIn("## 14:05 UTC · evt-day-1 (antigravity)", text1)
            self.assertIn("Shipped DailyMilestoneAlpha", text1)
            self.assertIn("[REDACTED]", text1)
            self.assertIn("[REDACTED_PRIVATE_PATH]", text1)
            self.assertIn("[[02-projects/app]]", text1)
            self.assertIn("`02-projects/diagram.png`", text1)
            self.assertIn("`02-projects/not-yet-created.md`", text1)
            self.assertIn("https://github.com/akitass/metis/pull/99", text1)
            for forbidden in (
                "sk-proj-ABCDEFGHIJKLMNOPQRSTUVWXYZ1234",
                "private/diary.md",
                "secret-area/hr.md",
                "02-projects/hidden",
                "PrivateDiary999",
            ):
                self.assertNotIn(forbidden, text1)

            # Duplicate event_id must NOT duplicate the Markdown entry.
            res_dup = record_checkpoint(
                cfg,
                harness="antigravity",
                event_id="evt-day-1",
                summary="Duplicate summary ignored",
                now=t1,
            )
            self.assertTrue(res_dup.duplicate)
            self.assertEqual(daily_file.read_text(encoding="utf-8"), text1)

            # Second checkpoint on same day appends cleanly without duplicating header,
            # and neutralizes free-form [[wikilinks]], headings, and comments so `metis lint` stays green.
            res2 = record_checkpoint(
                cfg,
                harness="claude",
                event_id="evt-day-2-[[safe]]",
                summary="## Completed DailyMilestoneBeta referencing [[nonexistent-note]] and <!-- html",
                refs=["02-projects/app.md"],
                links=["https://example.com/[[brackets]]"],
                now=t2,
            )
            self.assertTrue(res2.created)
            text2 = daily_file.read_text(encoding="utf-8")
            self.assertEqual(text2.count("# Daily Outcomes — 2026-12-10"), 1)
            self.assertEqual(text2.count("## 14:05 UTC · evt-day-1"), 1)
            self.assertEqual(text2.count("## 16:40 UTC · evt-day-2-safe (claude)"), 1)
            self.assertIn("\\## Completed DailyMilestoneBeta", text2)
            self.assertIn("`[[nonexistent-note]]`", text2)
            self.assertIn("&lt;!-- html", text2)
            self.assertIn("https://example.com/%5B%5Bbrackets%5D%5D", text2)

            # Private-only and off-the-record checkpoints MUST NOT write to public `stream/YYYY-MM-DD.md`
            # (and duplicate replay must still report daily_log_file=None).
            for priv_kwargs in (
                {
                    "event_id": "evt-priv-only-1",
                    "summary": "Updated secret diary XylophoneLeakAlpha",
                    "refs": ["private/diary.md"],
                },
                {
                    "event_id": "evt-priv-only-2",
                    "summary": "Off the record: secret plan XylophoneLeakBeta",
                    "refs": [],
                },
                {
                    "event_id": "evt-priv-only-3",
                    "summary": "Updated 02-projects/hidden.md with XylophoneLeakGamma",
                    "refs": [],
                },
                {
                    "event_id": "evt-priv-only-4",
                    "summary": "Checked ./private and `private` folder XylophoneLeakDelta",
                    "refs": [],
                },
            ):
                r_priv = record_checkpoint(cfg, now=t2, **priv_kwargs)
                self.assertTrue(r_priv.created)
                self.assertIsNone(r_priv.daily_log_file)
                r_priv_dup = record_checkpoint(cfg, now=t2, **priv_kwargs)
                self.assertTrue(r_priv_dup.duplicate)
                self.assertIsNone(r_priv_dup.daily_log_file)

            text_after_priv = daily_file.read_text(encoding="utf-8")
            for leak in ("XylophoneLeakAlpha", "XylophoneLeakBeta", "XylophoneLeakGamma", "XylophoneLeakDelta"):
                self.assertNotIn(leak, text_after_priv)

            # Windows backslash nested exclude_paths and trailing punctuation redact cleanly.
            _write(
                vault / CONFIG_FILENAME,
                '[vault]\nname = "DailyOutcomesVault"\n[privacy]\nexclude_paths = ["areas/health", "03-areas/secret.md"]\n',
            )
            cfg_nested = load_config(vault, require_file=True)
            res_win = record_checkpoint(
                cfg_nested,
                event_id="evt-nested-redact",
                summary=r"Updated public app while skipping areas\health\log.md and 03-areas/secret.md.",
                refs=["02-projects/app.md"],
                now=t2,
            )
            self.assertNotIn("areas\\health", res_win.record.summary)
            self.assertNotIn("03-areas/secret.md", res_win.record.summary)
            self.assertNotIn("areas\\health", daily_file.read_text(encoding="utf-8"))
            self.assertNotIn("03-areas/secret.md", daily_file.read_text(encoding="utf-8"))

            # Coexists cleanly with per-device stream trace files.
            device_trace = _write(vault / "stream" / "2026-12-10-laptop.md", "# Stream — 2026-12-10 (laptop)\n")
            self.assertTrue(device_trace.is_file())
            self.assertTrue(daily_file.is_file())

            # Lint, doctor, and FTS5 search handle daily outcomes cleanly (zero broken links and zero private leaks!).
            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                lint_rep = run_lint(cfg_nested)
                self.assertFalse(lint_rep.has_issues, lint_rep.broken_links)

                doc_rep = run_doctor(cfg_nested, probe_python=False)
                self.assertTrue(doc_rep.to_dict()["ok"], doc_rep.errors)

                search_res = search_vault(cfg_nested, "DailyMilestoneAlpha")
                self.assertIn("stream/2026-12-10.md", [h.path for h in search_res.hits])
                self.assertEqual(search_vault(cfg_nested, "XylophoneLeakAlpha").hits, ())
                self.assertEqual(search_vault(cfg_nested, "XylophoneLeakBeta").hits, ())

            # Old daily outcomes file is archived cleanly by `metis compact`.
            record_checkpoint(cfg, event_id="evt-old-day", summary="Old milestone", now=t_old)
            old_daily = vault / "stream" / "2026-11-01.md"
            self.assertTrue(old_daily.is_file())
            comp = compact_vault(cfg, dry_run=False, now=t2)
            self.assertIn("stream/2026-11-01.md", comp.moved_files)
            self.assertFalse(old_daily.exists())
            self.assertTrue((vault / "mind" / "archive" / "stream" / "2026-11-01.md").is_file())
            self.assertFalse((vault / "04-archive").exists())
            self.assertTrue(daily_file.is_file())

            # Private daily file (`visibility: private` frontmatter) must never be written to.
            priv_day = datetime(2026, 12, 11, 10, 0, tzinfo=timezone.utc)
            priv_daily_path = _write(
                vault / "stream" / "2026-12-11.md",
                "---\nvisibility: private\n---\n# Private Daily\nDo not touch.\n",
            )
            orig_priv_content = priv_daily_path.read_text(encoding="utf-8")
            res_priv_day = record_checkpoint(
                cfg,
                event_id="evt-priv-day",
                summary="Recorded in jsonl only",
                now=priv_day,
            )
            self.assertTrue(res_priv_day.created)
            self.assertIsNone(res_priv_day.daily_log_file)
            self.assertEqual(priv_daily_path.read_text(encoding="utf-8"), orig_priv_content)

    def test_daily_markdown_ref_formatting_markdown_vs_non_markdown_and_strict_doctor(self) -> None:
        from metis.checkpoints import _format_ref_for_daily_markdown
        from metis.lint import run_lint

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "RefFormatVault"\n')
            _write(vault / "02-projects" / "app.md", "# App\n")
            _write(vault / "02-projects" / "NOTES.MD", "# Uppercase MD\n")
            _write(vault / "scripts" / "app.py", "print('ok')\n")
            _write(vault / "data" / "schema.json", "{}\n")
            _write(vault / "Makefile", "all:\n\techo ok\n")
            png_path = vault / "02-projects" / "diagram.png"
            png_path.parent.mkdir(parents=True, exist_ok=True)
            png_path.write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\xff\xfe\xfd")
            # Coexisting extensionless file `foo` and `foo.md`
            _write(vault / "foo", "binary or script\n")
            _write(vault / "foo.md", "# Foo note\n")

            # Unit checks on _format_ref_for_daily_markdown
            self.assertEqual(_format_ref_for_daily_markdown(vault, "02-projects/app.md"), "[[02-projects/app]]")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "02-projects/NOTES.MD"), "[[02-projects/NOTES]]")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "02-projects/app"), "[[02-projects/app]]")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "config.toml"), "`config.toml`")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "scripts/app.py"), "`scripts/app.py`")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "data/schema.json"), "`data/schema.json`")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "02-projects/diagram.png"), "`02-projects/diagram.png`")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "Makefile"), "`Makefile`")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "foo"), "`foo`")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "foo.md"), "[[foo]]")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "02-projects/missing.md"), "`02-projects/missing.md`")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "02-projects/missing.png"), "`02-projects/missing.png`")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "02-projects"), "`02-projects`")

            # End-to-end checkpoint write + lint + doctor --strict
            cfg = load_config(vault, require_file=True)
            now = datetime(2026, 12, 10, 18, 0, tzinfo=timezone.utc)
            res = record_checkpoint(
                cfg,
                harness="antigravity",
                event_id="evt-ref-format",
                summary="Mixed markdown and non-markdown refs",
                refs=[
                    "02-projects/app.md",
                    "02-projects/NOTES.MD",
                    "02-projects/app",
                    "config.toml",
                    "scripts/app.py",
                    "data/schema.json",
                    "02-projects/diagram.png",
                    "Makefile",
                    "foo",
                    "02-projects/missing.md",
                    "02-projects/missing.png",
                ],
                now=now,
            )
            self.assertTrue(res.created)
            daily_text = (vault / "stream" / "2026-12-10.md").read_text(encoding="utf-8")
            self.assertIn("[[02-projects/app]]", daily_text)
            self.assertIn("[[02-projects/NOTES]]", daily_text)
            for code_ref in (
                "`config.toml`",
                "`scripts/app.py`",
                "`data/schema.json`",
                "`02-projects/diagram.png`",
                "`Makefile`",
                "`foo`",
                "`02-projects/missing.md`",
                "`02-projects/missing.png`",
            ):
                self.assertIn(code_ref, daily_text)
            for forbidden_wikilink in (
                "[[config.toml]]",
                "[[scripts/app.py]]",
                "[[data/schema.json]]",
                "[[02-projects/diagram.png]]",
                "[[Makefile]]",
                "[[foo]]",
            ):
                self.assertNotIn(forbidden_wikilink, daily_text)

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                lint_rep = run_lint(cfg)
                self.assertFalse(lint_rep.has_issues, lint_rep.broken_links)

                doc_out = io.StringIO()
                with redirect_stdout(doc_out):
                    rc_doc = cli_main(
                        ["doctor", "--vault", str(vault), "--strict", "--no-python-probe", "--json"]
                    )
                self.assertEqual(rc_doc, 0, doc_out.getvalue())
                doc_payload = json.loads(doc_out.getvalue())
                self.assertTrue(doc_payload["ok"], doc_payload)

            # Bug-hunter regressions: `sub/.md` never yields `[[sub/]]`, dir+md coexistence
            # resolves public note (and drops private note), and duplicate stem+md refs deduplicate.
            _write(vault / "sub" / ".md", "# Dotfile\n")
            self.assertEqual(_format_ref_for_daily_markdown(vault, "sub/.md"), "`sub/.md`")

            (vault / "02-projects" / "app").mkdir(parents=True, exist_ok=True)
            (vault / "02-projects" / "secret-dir").mkdir(parents=True, exist_ok=True)
            _write(
                vault / "02-projects" / "secret-dir.md",
                "---\nvisibility: private\n---\n# Secret\n",
            )
            res_dedup = record_checkpoint(
                cfg,
                session="sess-dedup",
                harness="codex",
                summary="Dedup and dir coexistence check.",
                refs=[
                    "02-projects/app.md",
                    "02-projects/app",
                    "02-projects/secret-dir",
                ],
                event_id="evt-dedup-001",
                now=now,
            )
            self.assertTrue(res_dedup.created)
            self.assertEqual(res_dedup.record.private_refs_count, 1)
            daily_after = (vault / "stream" / "2026-12-10.md").read_text(encoding="utf-8")
            dedup_section = daily_after.split("evt-dedup-001", 1)[1]
            self.assertEqual(dedup_section.count("[[02-projects/app]]"), 1)
            self.assertNotIn("secret-dir", dedup_section)


if __name__ == "__main__":
    unittest.main()
