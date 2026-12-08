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


if __name__ == "__main__":
    unittest.main()
