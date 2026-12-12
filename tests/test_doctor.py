"""Comprehensive unit, security, and read-only tests for `metis.doctor`."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import metis
from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, VaultPaths, load_config
from metis.doctor import (
    ConfigAudit,
    DoctorReport,
    HookAdapterAudit,
    MemoryHygieneAudit,
    SearchIndexAudit,
    format_doctor_report,
    run_doctor,
)
from metis.hooks import ANTIGRAVITY_HOOK_KEY, install_hooks, setup_vault_hooks
from metis.onboarding import OnboardingAnswers, initialize_vault, render_vault_agents_markdown
from metis.search import index_vault


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


def _snapshot_tree(root: Path) -> dict[str, tuple[str, int, str]]:
    """Capture every directory/file in `root` as `{rel_posix: (kind, size, sha256)}`."""
    if not root.exists():
        return {}
    snap: dict[str, tuple[str, int, str]] = {".": ("dir", 0, "")}
    for item in sorted(root.rglob("*")):
        rel = item.relative_to(root).as_posix()
        if item.is_dir():
            snap[rel] = ("dir", 0, "")
        else:
            raw = item.read_bytes()
            snap[rel] = ("file", len(raw), hashlib.sha256(raw).hexdigest())
    return snap


class TestDoctorExportsAndTemplate(unittest.TestCase):
    def test_public_exports_and_version_0_3_0(self) -> None:
        self.assertEqual(metis.__version__, "0.10.4")
        self.assertIs(metis.ConfigAudit, ConfigAudit)
        self.assertIs(metis.DoctorReport, DoctorReport)
        self.assertIs(metis.HookAdapterAudit, HookAdapterAudit)
        self.assertIs(metis.MemoryHygieneAudit, MemoryHygieneAudit)
        self.assertIs(metis.SearchIndexAudit, SearchIndexAudit)
        self.assertIs(metis.format_doctor_report, format_doctor_report)
        self.assertIs(metis.run_doctor, run_doctor)

    def test_vault_agents_template_v0_2_alignment_and_placeholders(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            custom = VaultPaths(
                mind="core",
                stream="journal",
                wiki="kb",
                inbox="drop",
                projects="work",
                areas="life",
                archive="old",
                private="secret",
            )
            initialize_vault(
                vault,
                OnboardingAnswers(vault_name="AlignedVault", paths=custom, adapters=()),
            )
            cfg = load_config(vault, require_file=True)
            rendered = render_vault_agents_markdown(cfg)
            line_count = len(rendered.splitlines())
            self.assertGreaterEqual(line_count, 30)
            self.assertLessEqual(line_count, 42)
            # Zero unexpanded template variables (including uppercase or ${var} forms).
            self.assertNotRegex(rendered, r"\$[A-Za-z_][A-Za-z0-9_]*|\$\{[^}]+\}")
            for expected_ref in (
                "PreInvocation",
                "UserPromptSubmit",
                "metis search",
                "metis proposals",
                "metis compact",
                "metis doctor",
                "metis note read|create|edit",
                "--expected-sha256",
                "`core/proposals.md`",
                "`core/profile.md`",
                "`core/decisions.md`",
                "`secret/`",
            ):
                self.assertIn(expected_ref, rendered)


class TestDoctor(unittest.TestCase):
    def test_strict_read_only_guarantee_without_and_with_db_and_overflows(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'ROVault'\n[compact]\nstate_max_entries = 1\nstream_keep_days = 7\n",
            )
            _write(vault / "wiki" / "index.md", "- [[guide]]\n")
            _write(vault / "wiki" / "guide.md", "# Guide\nRead-only check.\n")
            _write(
                vault / "mind" / "state.md",
                "# Active State\n\n- Old item 1\n- Current item 2\n",
            )
            _write(vault / "stream" / "2020-01-01-dev.md", "# Stream\n- Old log\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                # Phase 1: DB does NOT exist yet; state_dir does NOT exist yet.
                vault_before_1 = _snapshot_tree(vault)
                state_before_1 = _snapshot_tree(state_dir)

                report1 = run_doctor(
                    cfg,
                    now=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
                    probe_python=False,
                )
                self.assertFalse(report1.has_issues)
                self.assertFalse(report1.search_index.exists)
                self.assertFalse(cfg.search_db_path.exists())
                self.assertFalse(state_dir.exists())
                self.assertTrue(report1.memory_hygiene.needs_compact)
                self.assertFalse(cfg.compact_archive_dir.exists())
                self.assertEqual(_snapshot_tree(vault), vault_before_1)
                self.assertEqual(_snapshot_tree(state_dir), state_before_1)

                # Phase 2: Index exists + hooks installed; doctor CLI must still leave 0 byte diffs.
                setup_vault_hooks(
                    vault,
                    adapters=("antigravity", "claude"),
                    python_cmd=sys.executable,
                    sync_index=True,
                    require_config=True,
                )
                vault_before_2 = _snapshot_tree(vault)
                state_before_2 = _snapshot_tree(state_dir)
                db_mtime_before = cfg.search_db_path.stat().st_mtime_ns

                real_connect = sqlite3.connect
                connect_calls: list[tuple[str, bool]] = []

                def spy_connect(database: object, *args: object, **kwargs: object) -> sqlite3.Connection:
                    connect_calls.append((str(database), bool(kwargs.get("uri", False))))
                    return real_connect(database, *args, **kwargs)  # type: ignore[arg-type]

                out = io.StringIO()
                with (
                    mock.patch("metis.doctor.sqlite3.connect", side_effect=spy_connect),
                    redirect_stdout(out),
                ):
                    rc = cli_main(["doctor", "--vault", str(vault), "--strict", "--json"])

                self.assertEqual(rc, 0)
                payload = json.loads(out.getvalue())
                self.assertTrue(payload["ok"])
                self.assertEqual(len(connect_calls), 1)
                self.assertTrue(connect_calls[0][1])
                self.assertIn("?mode=ro", connect_calls[0][0])
                self.assertEqual(_snapshot_tree(vault), vault_before_2)
                self.assertEqual(_snapshot_tree(state_dir), state_before_2)
                self.assertEqual(cfg.search_db_path.stat().st_mtime_ns, db_mtime_before)

    def test_active_privacy_leak_detection_in_documents_and_fts(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "[vault]\nname = 'PrivAudit'\n[privacy]\nexclude_paths = ['restricted']\n",
            )
            _write(vault / "wiki" / "index.md", "- [[public-note]]\n")
            pub_note = _write(vault / "wiki" / "public-note.md", "# Public\nVisible text.\n")
            _write(vault / "private" / "secret.md", "# Secret\nTopSecret.\n")
            _write(vault / "restricted" / "payroll.md", "# Restricted\nSalary.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                index_vault(cfg)

                # Case A + C: Inject rogue private/hidden/escaped rows into `documents` and ONLY `documents_fts`.
                conn = sqlite3.connect(str(cfg.search_db_path))
                try:
                    conn.execute(
                        "INSERT INTO documents (path, title, tags, body, sha256) VALUES (?, ?, ?, ?, ?)",
                        ("private/secret.md", "Secret", "", "TopSecret", "a" * 64),
                    )
                    conn.execute(
                        "INSERT INTO documents_fts (path, title, tags, body) VALUES (?, ?, ?, ?)",
                        ("private/secret.md", "Secret", "", "TopSecret"),
                    )
                    # Rogue row present ONLY in `documents_fts` (absent from `documents`).
                    conn.execute(
                        "INSERT INTO documents_fts (path, title, tags, body) VALUES (?, ?, ?, ?)",
                        ("restricted/payroll.md", "Payroll", "", "Salary"),
                    )
                    conn.execute(
                        "INSERT INTO documents_fts (path, title, tags, body) VALUES (?, ?, ?, ?)",
                        ("../outside.md", "Outside", "", "Escape"),
                    )
                    conn.execute(
                        "INSERT INTO documents_fts (path, title, tags, body) VALUES (?, ?, ?, ?)",
                        (".obsidian/app.md", "Hidden", "", "Dot"),
                    )
                    conn.commit()
                finally:
                    conn.close()

                # Case B: Flip previously indexed public note to `visibility: private` without re-indexing!
                _write(
                    pub_note,
                    "---\nvisibility: private\n---\n# Public Turned Private\nSecret now.\n",
                )

                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main(["doctor", "--vault", str(vault), "--json"])
                self.assertEqual(rc, 1)
                data = json.loads(out.getvalue())
                self.assertFalse(data["ok"])
                leaks = data["search_index"]["privacy_leaks"]
                self.assertEqual(
                    leaks,
                    [
                        "../outside.md",
                        ".obsidian/app.md",
                        "private/secret.md",
                        "restricted/payroll.md",
                        "wiki/public-note.md",
                    ],
                )
                # Leaked paths must not be double-counted as extra_in_index.
                self.assertEqual(data["search_index"]["extra_in_index"], 0)
                self.assertTrue(any("metis index --rebuild" in e for e in data["errors"]))

                # Also verify text formatter flags PRIVACY LEAK and rebuild advice.
                text_report = format_doctor_report(run_doctor(cfg, probe_python=False))
                self.assertIn("PRIVACY LEAK", text_report)
                self.assertIn("metis index --rebuild", text_report)

    def test_corrupt_and_missing_schema_search_db_are_hard_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'CorruptDB'\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                cfg.search_db_path.parent.mkdir(parents=True, exist_ok=True)

                # Case 1: Garbage non-SQLite file.
                cfg.search_db_path.write_bytes(b"this is definitely not a sqlite database")
                r_bad = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_bad.has_issues)
                self.assertTrue(r_bad.search_index.exists)
                self.assertFalse(r_bad.search_index.readable)
                self.assertTrue(r_bad.search_index.issues)

                # Case 2: Valid SQLite DB missing required `documents` / `documents_fts` tables.
                cfg.search_db_path.unlink()
                conn = sqlite3.connect(str(cfg.search_db_path))
                try:
                    conn.execute("CREATE TABLE unrelated (id INTEGER PRIMARY KEY)")
                    conn.commit()
                finally:
                    conn.close()

                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main(["doctor", "--vault", str(vault), "--json"])
                self.assertEqual(rc, 1)
                data = json.loads(out.getvalue())
                self.assertFalse(data["ok"])
                self.assertFalse(data["search_index"]["readable"])
                self.assertIn("missing required table", data["search_index"]["issues"][0])

    def test_runtime_state_dir_inside_vault_caught_without_crashing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'BadState'\n")
            inside_state = vault / ".metis-state"

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(inside_state)}):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main(["doctor", "--vault", str(vault), "--json"])
                self.assertEqual(rc, 1)
                data = json.loads(out.getvalue())
                self.assertFalse(data["ok"])
                self.assertFalse(data["config"]["runtime_state_outside_vault"])
                self.assertTrue(data["config"]["issues"])
                self.assertIn("must not be inside the vault", data["config"]["issues"][0])
                self.assertFalse(data["search_index"]["exists"])
                self.assertFalse(inside_state.exists())

    def test_hook_audits_healthy_unrelated_invalid_json_partial_and_broken_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'HookAudit'\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                # 1. Neither hook file exists -> advisory warning only, ok=True.
                r_none = run_doctor(cfg)
                self.assertFalse(r_none.has_issues)
                self.assertFalse(r_none.hooks["antigravity"].installed)
                self.assertFalse(r_none.hooks["claude"].installed)
                self.assertTrue(any("metis setup" in w for w in r_none.warnings))

                # 2. Unrelated user hooks only -> treated as not installed for Metis, ok=True.
                _write(
                    vault / ".agents" / "hooks.json",
                    json.dumps({"other-tool": {"SessionStart": [{"command": "echo ok"}]}}),
                )
                _write(
                    vault / ".claude" / "settings.json",
                    json.dumps({"permissions": {"allow": ["Read"]}}),
                )
                r_unrelated = run_doctor(cfg)
                self.assertFalse(r_unrelated.has_issues)
                self.assertFalse(r_unrelated.hooks["antigravity"].installed)
                self.assertFalse(r_unrelated.hooks["claude"].installed)

                # 3. Healthy installed hooks for both adapters -> ok=True, python_ok=True.
                setup_vault_hooks(
                    vault,
                    adapters=("antigravity", "claude"),
                    python_cmd=sys.executable,
                    sync_index=True,
                    require_config=True,
                )
                r_ok = run_doctor(cfg)
                self.assertFalse(r_ok.has_issues)
                self.assertTrue(r_ok.hooks["antigravity"].installed)
                self.assertTrue(r_ok.hooks["antigravity"].python_ok)
                self.assertEqual(r_ok.hooks["antigravity"].missing_events, ())
                self.assertTrue(r_ok.hooks["claude"].installed)
                self.assertTrue(r_ok.hooks["claude"].python_ok)
                self.assertEqual(r_ok.hooks["claude"].missing_events, ())

                # 4. Partial/missing Metis event in .agents/hooks.json -> hard error!
                agy_data = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
                del agy_data[ANTIGRAVITY_HOOK_KEY]["PreInvocation"]
                _write(vault / ".agents" / "hooks.json", json.dumps(agy_data))
                r_partial = run_doctor(cfg)
                self.assertTrue(r_partial.has_issues)
                self.assertEqual(r_partial.hooks["antigravity"].missing_events, ("PreInvocation",))
                self.assertTrue(r_partial.hooks["antigravity"].issues)

                # 5. Invalid JSON in .agents/hooks.json -> hard error!
                _write(vault / ".agents" / "hooks.json", "{invalid json")
                r_bad_json = run_doctor(cfg)
                self.assertTrue(r_bad_json.has_issues)
                self.assertFalse(r_bad_json.hooks["antigravity"].valid_json)
                self.assertTrue(r_bad_json.hooks["antigravity"].issues)

                # 6. Broken Python command in .claude/settings.json -> hard error (unless --no-python-probe)!
                install_hooks(
                    vault,
                    adapters=("antigravity", "claude"),
                    python_cmd=sys.executable,
                )
                install_hooks(
                    vault,
                    adapters=("claude",),
                    python_cmd="nonexistent-python-binary-xyz",
                )
                r_bad_py = run_doctor(cfg, probe_python=True)
                self.assertTrue(r_bad_py.has_issues)
                self.assertFalse(r_bad_py.hooks["claude"].python_ok)
                self.assertTrue(r_bad_py.hooks["claude"].issues)

                # `--no-python-probe` skips subprocess check.
                out_skip = io.StringIO()
                with redirect_stdout(out_skip):
                    rc_skip = cli_main(["doctor", "--vault", str(vault), "--no-python-probe", "--json"])
                self.assertEqual(rc_skip, 0)
                skip_data = json.loads(out_skip.getvalue())
                self.assertIsNone(skip_data["hooks"]["claude"]["python_ok"])

    def test_spaced_double_quoted_and_multi_token_python_extraction_and_probe(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'SpacedPy'\n")

            # Create a real runnable wrapper inside a path containing spaces to exercise real subprocess probing!
            spaced_dir = Path(tmp) / "Python With Spaces"
            spaced_dir.mkdir(parents=True)
            if sys.platform == "win32":
                wrapper = spaced_dir / "python-wrapper.cmd"
                wrapper.write_text(f'@echo off\r\n"{sys.executable}" %*\r\n', encoding="utf-8")
            else:
                wrapper = spaced_dir / "python-wrapper"
                wrapper.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n', encoding="utf-8")
                wrapper.chmod(0o755)

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                install_hooks(vault, adapters=("antigravity",), python_cmd=str(wrapper))
                agy_raw = json.loads((vault / ".agents" / "hooks.json").read_text(encoding="utf-8"))
                self.assertTrue(
                    agy_raw[ANTIGRAVITY_HOOK_KEY]["SessionStart"][0]["command"].startswith(f'"{wrapper}" -P -m metis')
                )

                report = run_doctor(cfg, probe_python=True)
                self.assertFalse(report.has_issues)
                self.assertEqual(report.hooks["antigravity"].python_commands, (f'"{wrapper}"',))
                self.assertTrue(report.hooks["antigravity"].python_ok)

                # Also verify `C:\Program Files\Python313\python.exe` & `py -3` argv extraction cleanly.
                spaced_win = r"C:\Program Files\Python313\python.exe"
                install_hooks(vault, adapters=("antigravity",), python_cmd=spaced_win)
                install_hooks(vault, adapters=("claude",), python_cmd="py -3")

                seen_argvs: list[tuple[list[str], str | None]] = []

                def fake_run(argv: list[str], **kwargs: object) -> mock.MagicMock:
                    seen_argvs.append((list(argv), kwargs.get("cwd")))  # type: ignore[arg-type]
                    res = mock.MagicMock()
                    res.returncode = 0
                    res.stderr = ""
                    res.stdout = ""
                    return res

                with mock.patch("metis.hooks.subprocess.run", side_effect=fake_run):
                    r_mocked = run_doctor(cfg, probe_python=True)

                self.assertFalse(r_mocked.has_issues)
                self.assertEqual(
                    r_mocked.hooks["antigravity"].python_commands,
                    (f'"{spaced_win}"',),
                )
                self.assertEqual(r_mocked.hooks["claude"].python_commands, ("py -3",))
                self.assertEqual(
                    seen_argvs,
                    [
                        ([spaced_win, "-P", "-c", "import metis"], str(vault.resolve())),
                        (["py", "-3", "-P", "-c", "import metis"], str(vault.resolve())),
                    ],
                )

    def test_memory_hygiene_and_stale_index_are_advisory_not_errors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault2"
            state_dir = Path(tmp) / "state2"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nstate_max_entries = 2\nstream_keep_days = 7\n",
            )
            _write(vault / "wiki" / "index.md", "- [[clean]]\n")
            _write(vault / "wiki" / "clean.md", "# Clean\nSynced.\n")
            p_outdated = _write(vault / "02-projects" / "p1.md", "# P1\nVersion 1.\n")
            p_deleted = _write(vault / "02-projects" / "p2.md", "# P2\nWill delete.\n")
            _write(vault / "mind" / "state.md", "# State\n\n- E1\n- E2\n- E3\n- E4\n")
            _write(vault / "stream" / "2020-01-01-dev.md", "# Old\n- Entry\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                setup_vault_hooks(
                    vault,
                    adapters=("antigravity",),
                    python_cmd=sys.executable,
                    sync_index=True,
                    require_config=True,
                )

                _write(vault / "02-projects" / "p3.md", "# P3\nMissing from index.\n")
                _write(p_outdated, "# P1\nVersion 2.\n")
                p_deleted.unlink()

                vault_before = _snapshot_tree(vault)
                report = run_doctor(
                    cfg,
                    now=datetime(2026, 12, 6, 12, 0, tzinfo=timezone.utc),
                )
                self.assertEqual(_snapshot_tree(vault), vault_before)
                self.assertFalse(report.has_issues)
                self.assertTrue(report.search_index.stale)
                self.assertEqual(report.search_index.missing_from_index, 1)
                self.assertEqual(report.search_index.outdated_in_index, 1)
                self.assertEqual(report.search_index.extra_in_index, 1)

                self.assertTrue(report.memory_hygiene.needs_compact)
                self.assertEqual(
                    report.memory_hygiene.mind_overflows,
                    ({"file": "mind/state.md", "total_entries": 4, "overflow_entries": 2},),
                )
                self.assertEqual(report.memory_hygiene.old_stream_count, 1)
                self.assertEqual(report.memory_hygiene.archive_dir, "mind/archive")
                self.assertIn("metis compact", report.memory_hygiene.recommendation)

                rendered = format_doctor_report(report)
                self.assertIn("Metis Doctor [OK]", rendered)
                self.assertIn("archive_dir: mind/archive", rendered)
                self.assertIn("STALE", rendered)
                self.assertIn("COMPACT RECOMMENDED", rendered)
                self.assertIn("metis index", rendered)
                self.assertIn("metis compact", rendered)

    def test_backwards_compatibility_custom_paths_pending_strict_and_cp1252(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "Türkçe Kasa"
            state_dir = Path(tmp) / "Türkçe State"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[vault]",
                        "name = 'Türkçe — Kasa'",
                        "language = 'tr'",
                        "[paths]",
                        "mind = 'brain'",
                        "stream = 'journal'",
                        "wiki = 'kb'",
                        "inbox = 'drop'",
                        "archive = 'old'",
                        "private = 'gizli'",
                        "[mind_files]",
                        "proposals = 'queue.md'",
                        "[wiki_files]",
                        "index = 'catalog.md'",
                    ]
                ),
            )
            _write(vault / "drop" / "fikir-ğşüöçıİ.md", "# Fikir\nTürkçe içerik.\n")
            _write(vault / "brain" / "queue.md", "- [ ] [profile] Tercih: kısa yanıtlar ğşüöçıİ\n")
            _write(vault / "kb" / "catalog.md", "- [[konu]]\n")
            _write(vault / "kb" / "konu.md", "# Konu\nTürkçe bilgi.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                setup_vault_hooks(
                    vault,
                    adapters=("antigravity",),
                    python_cmd=sys.executable,
                    sync_index=True,
                    require_config=True,
                )

                # JSON preserves all top-level lint keys + new v0.2 doctor keys.
                out_json = io.StringIO()
                with redirect_stdout(out_json):
                    rc = cli_main(["doctor", "--vault", str(vault), "--strict", "--json"])
                self.assertEqual(rc, 0)
                data = json.loads(out_json.getvalue())
                for required_key in (
                    "ok",
                    "vault_root",
                    "scanned_files",
                    "inbox",
                    "proposals",
                    "broken_links",
                    "wiki_index",
                    "config",
                    "hooks",
                    "search_index",
                    "memory_hygiene",
                    "warnings",
                    "errors",
                ):
                    self.assertIn(required_key, data)
                self.assertTrue(data["ok"])
                self.assertEqual(data["inbox"]["files"], ["drop/fikir-ğşüöçıİ.md"])
                self.assertEqual(data["proposals"]["count"], 1)
                self.assertEqual(data["wiki_index"]["index_path"], "kb/catalog.md")

                # `--fail-on-pending` exits 1 when inbox/proposals exist.
                out_pending = io.StringIO()
                with redirect_stdout(out_pending):
                    rc_pending = cli_main(["doctor", "--vault", str(vault), "--fail-on-pending"])
                self.assertEqual(rc_pending, 1)
                self.assertIn("metis proposals list", out_pending.getvalue())

                # `cp1252` TextIOWrapper stdout (reconfigurable) AND strict non-reconfigurable cp1252
                # stdout with Turkish chars must never raise UnicodeEncodeError.
                raw_text = io.BytesIO()
                cp_text = io.TextIOWrapper(raw_text, encoding="cp1252", errors="strict")
                with mock.patch("sys.stdout", cp_text):
                    rc_cp1 = cli_main(["doctor", "--vault", str(vault)])
                cp_text.flush()
                self.assertEqual(rc_cp1, 0)
                self.assertIn("Metis Doctor [OK]", raw_text.getvalue().decode("utf-8", errors="replace"))

                raw_json = io.BytesIO()
                cp_json = io.TextIOWrapper(raw_json, encoding="cp1252", errors="strict")
                with mock.patch("sys.stdout", cp_json):
                    rc_cp2 = cli_main(["doctor", "--vault", str(vault), "--json"])
                cp_json.flush()
                self.assertEqual(rc_cp2, 0)
                self.assertTrue(json.loads(raw_json.getvalue().decode("utf-8"))["ok"])

                class _NonReconfigurableCp1252:
                    encoding = "cp1252"

                    def __init__(self) -> None:
                        self.chunks: list[str] = []

                    def write(self, text: str) -> int:
                        text.encode("cp1252", errors="strict")
                        self.chunks.append(text)
                        return len(text)

                    def flush(self) -> None:
                        pass

                strict_text_stream = _NonReconfigurableCp1252()
                with mock.patch("sys.stdout", strict_text_stream):
                    rc_cp3 = cli_main(["doctor", "--vault", str(vault)])
                self.assertEqual(rc_cp3, 0)
                self.assertIn("Metis Doctor [OK]", "".join(strict_text_stream.chunks))

                strict_json_stream = _NonReconfigurableCp1252()
                with mock.patch("sys.stdout", strict_json_stream):
                    rc_cp4 = cli_main(["doctor", "--vault", str(vault), "--json"])
                self.assertEqual(rc_cp4, 0)
                self.assertTrue(json.loads("".join(strict_json_stream.chunks))["ok"])

                # `metis lint` remains pure content linter even if hook JSON breaks, while `metis doctor` exits 1.
                _write(vault / ".agents" / "hooks.json", "{broken")
                out_lint = io.StringIO()
                with redirect_stdout(out_lint):
                    rc_lint = cli_main(["lint", "--vault", str(vault), "--json"])
                self.assertEqual(rc_lint, 0)
                self.assertTrue(json.loads(out_lint.getvalue())["ok"])

                out_doc_fail = io.StringIO()
                with redirect_stdout(out_doc_fail):
                    rc_doc_fail = cli_main(["doctor", "--vault", str(vault), "--json"])
                self.assertEqual(rc_doc_fail, 1)
                self.assertFalse(json.loads(out_doc_fail.getvalue())["ok"])

                # `--strict` with missing config.toml exits 2.
                missing_cfg_vault = Path(tmp) / "no-config"
                missing_cfg_vault.mkdir()
                err_strict = io.StringIO()
                with redirect_stderr(err_strict):
                    rc_strict = cli_main(["doctor", "--vault", str(missing_cfg_vault), "--strict"])
                self.assertEqual(rc_strict, 2)
                self.assertTrue(err_strict.getvalue().startswith("error:"))

    def test_wal_readonly_ntfs_leaks_fts_parity_hygiene_error_and_hook_edge_cases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault #1 %test"
            state_dir = Path(tmp) / "state #1 %test"
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'EdgeVault'\n")
            _write(vault / "wiki" / "index.md", "- [[note]]\n")
            _write(vault / "wiki" / "note.md", "# Note\nContent.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                index_vault(cfg)

                # 1. Switch DB to WAL mode, close cleanly, verify doctor creates ZERO -wal/-shm sidecars!
                conn = sqlite3.connect(str(cfg.search_db_path))
                try:
                    conn.execute("PRAGMA journal_mode=WAL")
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
                finally:
                    conn.close()
                for suffix in ("-wal", "-shm"):
                    sidecar = Path(f"{cfg.search_db_path}{suffix}")
                    if sidecar.exists():
                        sidecar.unlink()

                state_before_wal = _snapshot_tree(state_dir)
                r_wal = run_doctor(cfg, probe_python=False)
                self.assertFalse(r_wal.has_issues)
                self.assertEqual(_snapshot_tree(state_dir), state_before_wal)
                self.assertFalse(Path(f"{cfg.search_db_path}-wal").exists())
                self.assertFalse(Path(f"{cfg.search_db_path}-shm").exists())

                # 2. Trailing-dot, NTFS ADS (:), and deleted private/ paths flagged as privacy leaks;
                #    empty documents_fts vs populated documents detected as stale.
                conn = sqlite3.connect(str(cfg.search_db_path))
                try:
                    conn.execute("DELETE FROM documents_fts")
                    conn.commit()
                finally:
                    conn.close()
                r_fts_empty = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_fts_empty.search_index.stale)
                self.assertGreaterEqual(r_fts_empty.search_index.missing_from_index, 1)

                conn = sqlite3.connect(str(cfg.search_db_path))
                try:
                    for rogue in ("private./old.md", "private:ads.md", "private/deleted.md"):
                        conn.execute(
                            "INSERT OR REPLACE INTO documents (path, title, tags, body, sha256) VALUES (?, 'x', '', 'x', '0')",
                            (rogue,),
                        )
                    conn.commit()
                finally:
                    conn.close()
                r_leaks = run_doctor(cfg, probe_python=False)
                self.assertTrue(r_leaks.has_issues)
                for rogue in ("private./old.md", "private:ads.md", "private/deleted.md"):
                    self.assertIn(rogue, r_leaks.search_index.privacy_leaks)

                # 3. Private compact archive_dir (via compact.archive_dir or paths.mind) must be a hard error.
                for bad_idx, bad_toml in enumerate(
                    (
                        "[compact]\narchive_dir = 'private/compacted'\n",
                        "[paths]\nmind = 'private/mind'\n",
                    )
                ):
                    bad_vault = Path(tmp) / f"bad-archive-{bad_idx}"
                    _write(bad_vault / CONFIG_FILENAME, bad_toml)
                    bad_cfg = load_config(bad_vault, require_file=True)
                    r_hygiene = run_doctor(bad_cfg, probe_python=False)
                    self.assertTrue(r_hygiene.memory_hygiene.has_issues)
                    self.assertTrue(r_hygiene.has_issues)
                    self.assertIn("4. Memory Hygiene [ISSUES FOUND]", format_doctor_report(r_hygiene))

                # 4. Hook edge cases: Antigravity matcher wrapper -> hard error; enabled: false -> warning;
                #    Claude hooks: null -> hard error; NUL byte in python_cmd -> clean issue (no crash).
                hook_vault = Path(tmp) / "hook-edges"
                _write(hook_vault / CONFIG_FILENAME, "[vault]\nname = 'HookEdges'\n")
                _write(
                    hook_vault / ".agents" / "hooks.json",
                    json.dumps(
                        {
                            "metis-memory": {
                                "enabled": False,
                                "SessionStart": [{"type": "command", "command": "python\x00 -m metis hook session-start"}],
                                "PreInvocation": [
                                    {
                                        "matcher": "",
                                        "hooks": [{"type": "command", "command": "python -m metis hook pre-invocation"}],
                                    }
                                ],
                                "Stop": [{"type": "command", "command": "python -m metis hook stop"}],
                            }
                        }
                    ),
                )
                _write(hook_vault / ".claude" / "settings.json", json.dumps({"hooks": None}))
                hook_cfg = load_config(hook_vault, require_file=True)
                r_hooks = run_doctor(hook_cfg, probe_python=True)
                self.assertTrue(r_hooks.has_issues)
                self.assertTrue(any("disabled (enabled: false)" in w for w in r_hooks.warnings))
                self.assertTrue(any("matcher/hooks wrapper" in e for e in r_hooks.hooks["antigravity"].issues))
                self.assertTrue(any("Invalid 'hooks' section" in e for e in r_hooks.hooks["claude"].issues))

    def test_doctor_reports_disabled_wiki_index_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                '[vault]\nname = "NoIndexVault"\n[wiki_files]\nindex = ""\n',
            )
            _write(vault / "wiki" / "topic-a.md", "# Topic A\nStandalone wiki note.\n")
            _write(vault / "wiki" / "topic-b.md", "# Topic B\nReferences [[topic-a]].\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                report = run_doctor(cfg, probe_python=False)
                self.assertFalse(report.has_issues)
                self.assertEqual(report.errors, ())
                self.assertTrue(report.lint.wiki_index.disabled)
                self.assertFalse(report.lint.wiki_index.has_drift)

                formatted = format_doctor_report(report)
                self.assertIn("Metis Doctor [OK]", formatted)
                self.assertIn("wiki index: disabled", formatted)

                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main(["doctor", "--vault", str(vault), "--strict", "--no-python-probe"])
                self.assertEqual(rc, 0)
                self.assertIn("wiki index: disabled", out.getvalue())

    def test_doctor_budget_warnings_max_chars_session_start_privacy_and_readonly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[vault]",
                        'name = "BudgetAudit"',
                        "[retrieval]",
                        "max_tokens = 200",
                        "[session_start]",
                        "rules_weight = 0.20",
                        "handoff_weight = 0.20",
                        "state_weight = 0.20",
                        "memory_weight = 0.25",
                        "profile_weight = 0.15",
                        "[compact]",
                        "state_max_entries = 20",
                        "state_max_chars = 0",
                        "handoff_max_entries = 10",
                        "handoff_max_chars = 120",
                        "memory_max_entries = 50",
                        "memory_max_chars = 100",
                        "decisions_max_entries = 1",
                        "decisions_max_chars = 500",
                    ]
                )
                + "\n",
            )
            # 1) handoff.md: 2 entries exceeding handoff_max_chars=120 -> max_chars (compactable=True) + session_start_budget.
            _write(
                vault / "mind" / "handoff.md",
                "# Session Handoff\n\n"
                "## 2026-12-08 09:00 · claude · aaaa1111\n- Older card "
                + ("word " * 25)
                + "\n\n## 2026-12-08 10:00 · codex · bbbb2222\n- Recent card.\n",
            )
            # 2) memory.md: single oversized entry (> memory_max_chars=100) -> max_chars with compactable=False.
            _write(
                vault / "mind" / "memory.md",
                "# Memory\n\n- Single huge memory block " + ("z" * 160) + "\n",
            )
            # 3) state.md: state_max_chars=0 (char cap disabled), yet > SessionStart share (40 tokens).
            _write(
                vault / "mind" / "state.md",
                "# Active State\n\n- State item " + ("token " * 55) + "\n",
            )
            # 4) rules.md: exceeds SessionStart share (40 tokens) with compactable=False.
            _write(
                vault / "mind" / "rules.md",
                "# User Rules\n\n- Global rule " + ("policy " * 55) + "\n",
            )
            # 5) decisions.md: entry-only overflow (2 entries > decisions_max_entries=1, under 500 chars)
            #    verifies legacy mind_overflows dict shape stays untouched!
            _write(
                vault / "mind" / "decisions.md",
                "# Decisions\n\n- D1\n- D2\n",
            )
            # 6) profile.md: private via frontmatter -> MUST NOT leak into budget_warnings or warnings!
            _write(
                vault / "mind" / "profile.md",
                "---\nvisibility: private\n---\n# Secret Profile\n\n- SecretProfileMarker "
                + ("secret " * 120)
                + "\n",
            )

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)
                setup_vault_hooks(
                    vault,
                    adapters=("antigravity",),
                    python_cmd=sys.executable,
                    sync_index=True,
                    require_config=True,
                )
                vault_before = _snapshot_tree(vault)
                state_before = _snapshot_tree(state_dir)

                report = run_doctor(cfg, probe_python=False)
                self.assertEqual(_snapshot_tree(vault), vault_before)
                self.assertEqual(_snapshot_tree(state_dir), state_before)

                # Advisory only: has_issues remains False.
                self.assertFalse(report.has_issues)
                self.assertFalse(report.memory_hygiene.has_issues)
                self.assertTrue(report.memory_hygiene.needs_compact)
                self.assertEqual(
                    report.memory_hygiene.mind_overflows,
                    (
                        {"file": "mind/handoff.md", "total_entries": 2, "overflow_entries": 1},
                        {"file": "mind/decisions.md", "total_entries": 2, "overflow_entries": 1},
                    ),
                )

                bw = report.memory_hygiene.budget_warnings
                bw_keys = {(item["file"], item["reason"]) for item in bw}
                self.assertIn(("mind/handoff.md", "max_chars"), bw_keys)
                self.assertIn(("mind/handoff.md", "session_start_budget"), bw_keys)
                self.assertIn(("mind/memory.md", "max_chars"), bw_keys)
                self.assertIn(("mind/state.md", "session_start_budget"), bw_keys)
                self.assertIn(("mind/rules.md", "session_start_budget"), bw_keys)
                # Private profile.md must NEVER appear.
                self.assertFalse(any(item["file"] == "mind/profile.md" for item in bw))
                self.assertFalse(any("profile.md" in w or "SecretProfileMarker" in w for w in report.warnings))

                handoff_mc = next(
                    item for item in bw if item["file"] == "mind/handoff.md" and item["reason"] == "max_chars"
                )
                self.assertTrue(handoff_mc["compactable"])
                mem_mc = next(
                    item for item in bw if item["file"] == "mind/memory.md" and item["reason"] == "max_chars"
                )
                self.assertFalse(mem_mc["compactable"])
                rules_ss = next(
                    item for item in bw if item["file"] == "mind/rules.md" and item["reason"] == "session_start_budget"
                )
                self.assertFalse(rules_ss["compactable"])
                state_ss = next(
                    item for item in bw if item["file"] == "mind/state.md" and item["reason"] == "session_start_budget"
                )
                self.assertTrue(state_ss["compactable"])

                # Text formatting shows COMPACT RECOMMENDED and budget_warnings cleanly.
                rendered = format_doctor_report(report)
                self.assertIn("4. Memory Hygiene [COMPACT RECOMMENDED]", rendered)
                self.assertIn("budget_warnings:", rendered)
                self.assertIn("mind/rules.md", rendered)
                self.assertIn("mind/state.md", rendered)
                self.assertIn("metis compact", rendered)

                # CLI --json exits 0 and exposes memory_hygiene.budget_warnings.
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = cli_main(["doctor", "--vault", str(vault), "--strict", "--no-python-probe", "--json"])
                self.assertEqual(rc, 0)
                payload = json.loads(out.getvalue())
                self.assertTrue(payload["ok"])
                self.assertEqual(
                    payload["memory_hygiene"]["budget_warnings"],
                    [dict(item) for item in bw],
                )
                self.assertEqual(_snapshot_tree(vault), vault_before)
                self.assertEqual(_snapshot_tree(state_dir), state_before)

                # Non-compactable-only budget warning (e.g. only rules.md oversized) uses trim+compact recommendation,
                # while rejected frontmatter & empty template boilerplate stay ignored.
                rules_only = Path(tmp) / "rules-only"
                _write(rules_only / CONFIG_FILENAME, "[retrieval]\nmax_tokens = 100\n")
                _write(rules_only / "mind" / "rules.md", "# Rules\n\n- " + ("rule " * 40) + "\n")
                _write(
                    rules_only / "mind" / "profile.md",
                    "---\nstatus: rejected\n---\n# Profile\n\n- " + ("ignored " * 60) + "\n",
                )
                _write(
                    rules_only / "mind" / "state.md",
                    "# Active State\n\n<!-- template comment " + ("pad " * 60) + " -->\n",
                )
                r_rules = run_doctor(load_config(rules_only, require_file=True), probe_python=False)
                self.assertFalse(r_rules.has_issues)
                self.assertTrue(r_rules.memory_hygiene.needs_compact)
                self.assertIn("trim", r_rules.memory_hygiene.recommendation)
                self.assertEqual(len(r_rules.memory_hygiene.budget_warnings), 1)
                self.assertEqual(r_rules.memory_hygiene.budget_warnings[0]["file"], "mind/rules.md")


if __name__ == "__main__":
    unittest.main()
