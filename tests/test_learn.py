"""Unit and edge-case tests for `metis learn` (`stream/learnings.jsonl`)."""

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
from metis.config import CONFIG_FILENAME, load_config
from metis.learn import add_learning, dismiss_learning, list_learnings


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class TestLearn(unittest.TestCase):
    def test_list_is_read_only_and_add_creates_learnings_jsonl_on_demand(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'LearnVault'\n")
            cfg = load_config(vault, require_file=True)

            # Listing before any write must NOT create stream/ or learnings.jsonl.
            self.assertEqual(list_learnings(cfg), [])
            self.assertFalse(cfg.stream_dir.exists())
            self.assertFalse(cfg.learnings_file.exists())

            fixed = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
            res = add_learning(
                cfg,
                candidate="FTS5 unicode61 folds Turkish diacritics cleanly",
                source="wiki/search.md",
                scope="metis",
                session="sess-abcd1234",
                now=fixed,
            )
            self.assertTrue(cfg.learnings_file.is_file())
            self.assertEqual(res.record.scope, "metis")
            self.assertEqual(res.record.source, "wiki/search.md")
            self.assertEqual(res.record.status, "active")

            listed = list_learnings(cfg, scope="METIS")
            self.assertEqual(len(listed), 1)
            self.assertEqual(listed[0].id, res.record.id)
            self.assertEqual(list_learnings(cfg, scope="other"), [])

    def test_dismiss_is_idempotent_and_hides_from_default_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            fixed = datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc)

            r1 = add_learning(cfg, candidate="Candidate A", scope="python", now=fixed)
            r2 = add_learning(cfg, candidate="Candidate B", scope="python", now=fixed)

            d1 = dismiss_learning(cfg, r1.record.id, reason="Promoted to wiki", now=fixed)
            self.assertFalse(d1.already_dismissed)
            self.assertEqual(d1.record.status, "dismissed")
            self.assertEqual(d1.record.dismissed_reason, "Promoted to wiki")

            # Idempotent repeat dismiss.
            d2 = dismiss_learning(cfg, r1.record.id, reason="Ignored", now=fixed)
            self.assertTrue(d2.already_dismissed)

            active = list_learnings(cfg)
            self.assertEqual([item.id for item in active], [r2.record.id])

            all_items = list_learnings(cfg, include_dismissed=True)
            self.assertEqual(len(all_items), 2)

            with self.assertRaises(FileNotFoundError):
                dismiss_learning(cfg, "lrn-00000000")

    def test_secret_and_private_redaction_on_write_and_read(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, '[privacy]\nexclude_paths = ["secret-zone"]\n')
            _write(vault / "private" / "diary.md", "# Private\n")
            _write(vault / "secret-zone" / "doc.md", "# Excluded\n")
            mutable = _write(vault / "wiki" / "later-private.md", "# Public now\n")
            cfg = load_config(vault, require_file=True)

            secret_token = "sk-proj-ABCDEF1234567890abcdef"
            res = add_learning(
                cfg,
                candidate=f"Never commit {secret_token} or password=supersecret123 from private/diary.md",
                source="private/diary.md",
                scope="security",
            )
            self.assertGreaterEqual(res.record.redacted_secrets, 2)
            self.assertGreaterEqual(res.record.private_redacted, 2)
            self.assertNotIn(secret_token, res.record.candidate)
            self.assertNotIn("supersecret123", res.record.candidate)
            self.assertNotIn("private/diary.md", res.record.candidate)
            self.assertEqual(res.record.source, "")

            # Also verify raw JSONL on disk does not contain secret or private source.
            raw_jsonl = cfg.learnings_file.read_text(encoding="utf-8")
            self.assertNotIn(secret_token, raw_jsonl)
            self.assertNotIn("private/diary.md", raw_jsonl)

            # Defense-in-depth: a public source that later becomes `visibility: private` is stripped on list.
            res2 = add_learning(
                cfg,
                candidate="Learned pattern from wiki note",
                source="wiki/later-private.md",
                scope="notes",
            )
            self.assertEqual(res2.record.source, "wiki/later-private.md")

            _write(mutable, "---\nvisibility: private\n---\n# Now private\n")
            reloaded = list_learnings(cfg, scope="notes")
            self.assertEqual(len(reloaded), 1)
            self.assertEqual(reloaded[0].source, "")

    def test_cli_windows_utf8_stdin_and_cp1252_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'WinLearn'\n")

            turkish_text = "Türkçe öğrenim adayı: ğ ş ü ö ç ı İ — FTS5 testi\n"
            fake_stdin = io.TextIOWrapper(io.BytesIO(turkish_text.encode("utf-8")), encoding="cp1252")

            out_add = io.StringIO()
            with mock.patch("sys.stdin", fake_stdin), redirect_stdout(out_add):
                rc_add = cli_main(
                    [
                        "learn",
                        "add",
                        "--vault",
                        str(vault),
                        "--strict",
                        "--stdin",
                        "--scope",
                        "turkce",
                        "--session",
                        "s-1234",
                        "--json",
                    ]
                )
            self.assertEqual(rc_add, 0)
            add_payload = json.loads(out_add.getvalue())
            rec_id = add_payload["record"]["id"]
            self.assertIn("ğ ş ü ö ç ı İ", add_payload["record"]["candidate"])

            # Human output under cp1252 stdout must not crash.
            raw_bytes = io.BytesIO()
            cp1252_stream = io.TextIOWrapper(raw_bytes, encoding="cp1252", errors="strict")
            with mock.patch("sys.stdout", cp1252_stream):
                rc_list = cli_main(
                    ["learn", "list", "--vault", str(vault), "--scope", "turkce", "--human"]
                )
            cp1252_stream.flush()
            self.assertEqual(rc_list, 0)

            # Dismiss via CLI.
            out_dismiss = io.StringIO()
            with redirect_stdout(out_dismiss):
                rc_dis = cli_main(
                    [
                        "learn",
                        "dismiss",
                        rec_id,
                        "--reason",
                        "No longer needed",
                        "--vault",
                        str(vault),
                        "--json",
                    ]
                )
            self.assertEqual(rc_dis, 0)
            dis_payload = json.loads(out_dismiss.getvalue())
            self.assertEqual(dis_payload["record"]["status"], "dismissed")

            # Mutually exclusive --human and --json returns exit code 2.
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc_err = cli_main(["learn", "list", "--vault", str(vault), "--human", "--json"])
            self.assertEqual(rc_err, 2)


if __name__ == "__main__":
    unittest.main()
