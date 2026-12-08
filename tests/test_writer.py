"""Comprehensive unit, security, CRLF, and CLI tests for `metis.writer`."""

from __future__ import annotations

import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

import metis
from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, load_config
from metis.writer import (
    ConflictError,
    NoteReadResult,
    NoteWriteResult,
    ProtectedNoteError,
    create_note,
    edit_note,
    read_note,
    resolve_note_path,
)


def _write_bytes(path: Path, data: bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(data)
    return path


def _write_text(path: Path, text: str) -> Path:
    return _write_bytes(path, text.encode("utf-8"))


class TestWriterExports(unittest.TestCase):
    def test_public_package_exports(self) -> None:
        self.assertIs(metis.ConflictError, ConflictError)
        self.assertIs(metis.ProtectedNoteError, ProtectedNoteError)
        self.assertIs(metis.NoteReadResult, NoteReadResult)
        self.assertIs(metis.NoteWriteResult, NoteWriteResult)
        self.assertIs(metis.resolve_note_path, resolve_note_path)
        self.assertIs(metis.read_note, read_note)
        self.assertIs(metis.create_note, create_note)
        self.assertIs(metis.edit_note, edit_note)


class TestNoteReaderWriter(unittest.TestCase):
    def test_read_note_returns_exact_utf8_sha256_and_size(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            text = "# Türkçe Başlık\n\nKarakterler: ğ ş ü ö ç ı İ\n"
            raw = text.encode("utf-8")
            note = _write_bytes(vault / "wiki" / "turkce.md", raw)
            cfg = load_config(vault)

            res = read_note(cfg, "wiki/turkce.md")
            self.assertEqual(res.path, "wiki/turkce.md")
            self.assertEqual(res.content, text)
            self.assertEqual(res.sha256, hashlib.sha256(raw).hexdigest())
            self.assertEqual(res.size_bytes, len(raw))
            self.assertEqual(
                res.to_dict(),
                {
                    "path": "wiki/turkce.md",
                    "content": text,
                    "sha256": hashlib.sha256(raw).hexdigest(),
                    "size_bytes": len(raw),
                },
            )

            # Accepts normalized `./` and backslash paths as well as vault-internal absolute Path.
            res_slash = read_note(cfg, r".\wiki\turkce.md")
            self.assertEqual(res_slash, res)
            res_abs = read_note(cfg, note)
            self.assertEqual(res_abs, res)

    def test_create_note_creates_nested_atomically_and_blocks_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            body = "# Yeni Not\n\nİçerik: ğ ş ü ö ç ı İ\n"

            w = create_note(cfg, "02-projects/app/notes/overview.md", body)
            self.assertEqual(w.path, "02-projects/app/notes/overview.md")
            self.assertEqual(w.action, "create")
            self.assertIsNone(w.previous_sha256)
            self.assertEqual(w.size_bytes, len(body.encode("utf-8")))

            r = read_note(cfg, "02-projects/app/notes/overview.md")
            self.assertEqual(w.sha256, r.sha256)
            self.assertEqual(r.content, body)

            # Calling create_note again must fail closed with FileExistsError and leave content intact.
            with self.assertRaises(FileExistsError):
                create_note(cfg, "02-projects/app/notes/overview.md", "OVERWRITE!")
            self.assertEqual(read_note(cfg, "02-projects/app/notes/overview.md").content, body)

    def test_edit_note_optimistic_locking_full_and_targeted_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            initial = "# Architecture\n\n- Keep stdlib only\n- No bloat\n"
            created = create_note(cfg, "wiki/arch.md", initial)

            # Targeted replacement with uppercase + whitespace expected_sha256 works.
            edited1 = edit_note(
                cfg,
                "wiki/arch.md",
                expected_sha256=f"  {created.sha256.upper()}  ",
                old_text="- No bloat",
                new_text="- Zero bloat (ğ ş ü)",
            )
            self.assertEqual(edited1.action, "edit")
            self.assertEqual(edited1.previous_sha256, created.sha256)
            self.assertNotEqual(edited1.sha256, created.sha256)

            r1 = read_note(cfg, "wiki/arch.md")
            self.assertEqual(r1.sha256, edited1.sha256)
            self.assertEqual(r1.content, "# Architecture\n\n- Keep stdlib only\n- Zero bloat (ğ ş ü)\n")

            # Stale sha256 raises ConflictError exposing both hashes without touching disk.
            with self.assertRaises(ConflictError) as ctx:
                edit_note(
                    cfg,
                    "wiki/arch.md",
                    expected_sha256=created.sha256,
                    content="SHOULD NOT WRITE",
                )
            self.assertEqual(ctx.exception.path, "wiki/arch.md")
            self.assertEqual(ctx.exception.expected_sha256, created.sha256)
            self.assertEqual(ctx.exception.current_sha256, edited1.sha256)
            self.assertIn(created.sha256, str(ctx.exception))
            self.assertIn(edited1.sha256, str(ctx.exception))
            self.assertEqual(read_note(cfg, "wiki/arch.md").content, r1.content)

            # Full-content replacement with latest sha256 succeeds.
            edited2 = edit_note(
                cfg,
                "wiki/arch.md",
                expected_sha256=r1.sha256,
                content="# Architecture v2\n",
            )
            self.assertEqual(edited2.previous_sha256, r1.sha256)
            self.assertEqual(read_note(cfg, "wiki/arch.md").sha256, edited2.sha256)
            self.assertEqual(read_note(cfg, "wiki/arch.md").content, "# Architecture v2\n")

    def test_edit_note_match_count_and_argument_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            content = "# Notes\n\n- item\n- item\n"
            c = create_note(cfg, "wiki/dup.md", content)

            # 0 matches -> ValueError, disk untouched.
            with self.assertRaises(ValueError):
                edit_note(
                    cfg,
                    "wiki/dup.md",
                    expected_sha256=c.sha256,
                    old_text="- missing",
                    new_text="- found",
                )
            self.assertEqual(read_note(cfg, "wiki/dup.md").content, content)

            # >1 matches -> ValueError, NO silent multi-replace.
            with self.assertRaises(ValueError):
                edit_note(
                    cfg,
                    "wiki/dup.md",
                    expected_sha256=c.sha256,
                    old_text="- item",
                    new_text="- replaced",
                )
            self.assertEqual(read_note(cfg, "wiki/dup.md").content, content)

            # Invalid parameter combinations.
            invalid_calls = [
                dict(expected_sha256="", content="x"),
                dict(expected_sha256="   ", content="x"),
                dict(expected_sha256="abc def", content="x"),
                dict(expected_sha256=c.sha256),
                dict(expected_sha256=c.sha256, old_text="a"),
                dict(expected_sha256=c.sha256, new_text="b"),
                dict(expected_sha256=c.sha256, content="x", old_text="a", new_text="b"),
                dict(expected_sha256=c.sha256, content="x", old_text="a"),
                dict(expected_sha256=c.sha256, old_text="", new_text="b"),
            ]
            for kwargs in invalid_calls:
                with self.subTest(kwargs=kwargs):
                    with self.assertRaises(ValueError):
                        edit_note(cfg, "wiki/dup.md", **kwargs)
            self.assertEqual(read_note(cfg, "wiki/dup.md").content, content)

    def test_windows_crlf_roundtrip_and_ergonomics(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            raw_crlf = b"\xef\xbb\xbf# Title\r\nLine 1\r\nLine 2\r\n"
            note = _write_bytes(vault / "wiki" / "crlf.md", raw_crlf)
            cfg = load_config(vault)

            r1 = read_note(cfg, "wiki/crlf.md")
            self.assertEqual(r1.sha256, hashlib.sha256(raw_crlf).hexdigest())
            self.assertEqual(r1.size_bytes, len(raw_crlf))
            self.assertIn("\r\n", r1.content)

            # Caller passes LF old_text/new_text against a CRLF file -> preserves CRLF!
            w1 = edit_note(
                cfg,
                "wiki/crlf.md",
                expected_sha256=r1.sha256,
                old_text="Line 1\nLine 2",
                new_text="Line 1\nLine 2 edited",
            )
            expected_bytes = b"\xef\xbb\xbf# Title\r\nLine 1\r\nLine 2 edited\r\n"
            self.assertEqual(note.read_bytes(), expected_bytes)
            r2 = read_note(cfg, "wiki/crlf.md")
            self.assertEqual(w1.sha256, r2.sha256)
            self.assertEqual(r2.sha256, hashlib.sha256(expected_bytes).hexdigest())

            # Second edit using w1.sha256 succeeds; stale r1.sha256 raises ConflictError.
            w2 = edit_note(
                cfg,
                "wiki/crlf.md",
                expected_sha256=w1.sha256,
                old_text="Line 2 edited",
                new_text="Line 2 final",
            )
            self.assertEqual(
                note.read_bytes(),
                b"\xef\xbb\xbf# Title\r\nLine 1\r\nLine 2 final\r\n",
            )
            self.assertEqual(read_note(cfg, "wiki/crlf.md").sha256, w2.sha256)

            with self.assertRaises(ConflictError) as ctx:
                edit_note(
                    cfg,
                    "wiki/crlf.md",
                    expected_sha256=r1.sha256,
                    content="overwrite",
                )
            self.assertEqual(ctx.exception.current_sha256, w2.sha256)

            # Ambiguous CRLF fallback (>1 occurrences) must fail without modifying disk.
            dup_crlf = b"# Dup\r\nfoo\r\nbar\r\nfoo\r\nbar\r\n"
            dup_note = _write_bytes(vault / "wiki" / "crlf-dup.md", dup_crlf)
            r_dup = read_note(cfg, "wiki/crlf-dup.md")
            with self.assertRaises(ValueError):
                edit_note(
                    cfg,
                    "wiki/crlf-dup.md",
                    expected_sha256=r_dup.sha256,
                    old_text="foo\nbar",
                    new_text="baz",
                )
            self.assertEqual(dup_note.read_bytes(), dup_crlf)

    def test_protected_core_files_blocked_unless_allow_protected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write_text(
                vault / CONFIG_FILENAME,
                "[paths]\nmind = \"brain\"\n[mind_files]\nprofile = \"me.md\"\ndecisions = \"adr.md\"\n",
            )
            cfg = load_config(vault, require_file=True)

            # Create on custom protected profile/decisions raises ProtectedNoteError.
            for rel in ("brain/me.md", "brain/adr.md"):
                with self.assertRaises(ProtectedNoteError) as ctx:
                    create_note(cfg, rel, "# Protected\n")
                self.assertIn("proposals", str(ctx.exception).lower())
                self.assertIn("distill propose", str(ctx.exception).lower())
                self.assertFalse((vault / rel).exists())

            # Explicitly allowed create_note works.
            c_prof = create_note(cfg, "brain/me.md", "# Profile\n- Focus: Metis\n", allow_protected=True)
            c_dec = create_note(cfg, "brain/adr.md", "# Decisions\n- Stdlib only\n", allow_protected=True)

            # read_note works on protected core files (they are public unless marked private).
            self.assertEqual(read_note(cfg, "brain/me.md").sha256, c_prof.sha256)
            self.assertEqual(read_note(cfg, "brain/adr.md").sha256, c_dec.sha256)

            # edit_note without allow_protected raises ProtectedNoteError and leaves disk untouched.
            with self.assertRaises(ProtectedNoteError):
                edit_note(
                    cfg,
                    "brain/me.md",
                    expected_sha256=c_prof.sha256,
                    old_text="- Focus: Metis",
                    new_text="- Focus: Hacked",
                )
            with self.assertRaises(ProtectedNoteError):
                edit_note(
                    cfg,
                    "brain/adr.md",
                    expected_sha256=c_dec.sha256,
                    content="# Hacked",
                )
            self.assertEqual(read_note(cfg, "brain/me.md").sha256, c_prof.sha256)
            self.assertEqual(read_note(cfg, "brain/adr.md").sha256, c_dec.sha256)

            # Explicitly allowed edit_note succeeds.
            e_prof = edit_note(
                cfg,
                "brain/me.md",
                expected_sha256=c_prof.sha256,
                old_text="- Focus: Metis",
                new_text="- Focus: Metis v0.2",
                allow_protected=True,
            )
            self.assertIn("Metis v0.2", read_note(cfg, "brain/me.md").content)
            self.assertEqual(read_note(cfg, "brain/me.md").sha256, e_prof.sha256)

            # Non-protected mind files (memory.md, state.md) remain editable normally.
            c_mem = create_note(cfg, "brain/memory.md", "# Memory\n")
            e_mem = edit_note(cfg, "brain/memory.md", expected_sha256=c_mem.sha256, content="# Memory\n- Fact\n")
            self.assertEqual(read_note(cfg, "brain/memory.md").sha256, e_mem.sha256)

    def test_privacy_and_path_safety_boundaries_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            outside = Path(tmp) / "outside.md"
            _write_text(outside, "# Outside\n")
            _write_text(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[paths]",
                        'private = "vault-secret"',
                        "[privacy]",
                        'exclude_paths = ["03-areas/finance", "03-areas/health.md"]',
                    ]
                ),
            )
            _write_text(vault / "private" / "legacy.md", "# Legacy\n")
            _write_text(vault / "vault-secret" / "secret.md", "# Secret\n")
            _write_text(vault / "03-areas" / "finance" / "taxes.md", "# Taxes\n")
            _write_text(vault / "03-areas" / "health.md", "# Health\n")
            _write_text(
                vault / "wiki" / "fm-private.md",
                "---\nvisibility: private\n---\n# Secret\n",
            )
            _write_text(
                vault / "wiki" / "fm-unclosed.md",
                "---\nvisibility: [internal, private]\nstill unclosed",
            )
            _write_bytes(vault / "wiki" / "bad-utf8.md", b"\xff\xfe\x00\x80")
            _write_text(vault / ".git" / "config.md", "# Git\n")
            _write_text(vault / ".obsidian" / "note.md", "# Obs\n")
            _write_text(vault / ".agents" / "agent.md", "# Agents\n")
            _write_text(vault / "wiki" / "data.json", "{}\n")
            (vault / "wiki" / "folder").mkdir(parents=True, exist_ok=True)
            (vault / "wiki" / "dir-note.md").mkdir(parents=True, exist_ok=True)

            cfg = load_config(vault, require_file=True)

            # Reject on read_note, create_note, AND edit_note.
            blocked_existing_or_invalid: list[str | Path] = [
                "",
                "   ",
                ".",
                "./",
                "wiki/",
                "wiki/note.md/",
                "wiki/note.md/.",
                "wiki/a\x00b.md",
                "wiki/a\nb.md",
                "../outside.md",
                "wiki/../../outside.md",
                "./../outside.md",
                outside,
                str(outside),
                "/etc/passwd.md",
                r"\etc\passwd.md",
                "C:foo.md",
                "c:wiki/note.md",
                ".git/config.md",
                ".obsidian/note.md",
                ".agents/agent.md",
                ".claude/hook.md",
                "wiki/.hidden.md",
                "wiki/.md",
                "config.toml",
                "wiki/data.json",
                "wiki/folder",
                "wiki/dir-note.md",
                "vault-secret/secret.md",
                "vault-secret/new.md",
                "03-areas/finance/taxes.md",
                "03-areas/finance/new.md",
                "03-areas/health.md",
                "wiki/fm-private.md",
                "wiki/fm-unclosed.md",
                "wiki/bad-utf8.md",
            ]
            for target in blocked_existing_or_invalid:
                with self.subTest(target=target):
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        read_note(cfg, target)
                    with self.assertRaises(ValueError):
                        create_note(cfg, target, "# Should fail\n")
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        edit_note(cfg, target, expected_sha256="0" * 64, content="# Should fail\n")

            # Verify none of the existing files were modified and no new files appeared.
            self.assertEqual(outside.read_text(encoding="utf-8"), "# Outside\n")
            self.assertFalse((vault / "vault-secret" / "new.md").exists())
            self.assertFalse((vault / "03-areas" / "finance" / "new.md").exists())
            self.assertFalse((vault / ".claude").exists())
            self.assertFalse((vault / "wiki" / ".hidden.md").exists())

            # Creating a file under an existing regular file parent (`wiki/a.md/child.md`) fails closed.
            create_note(cfg, "wiki/a.md", "# A\n")
            with self.assertRaises(ValueError):
                create_note(cfg, "wiki/a.md/child.md", "# Child\n")

            # Non-existent public note on read/edit raises FileNotFoundError.
            with self.assertRaises(FileNotFoundError):
                read_note(cfg, "wiki/missing.md")
            with self.assertRaises(FileNotFoundError):
                edit_note(cfg, "wiki/missing.md", expected_sha256="0" * 64, content="x")

    def test_symlinks_escaping_or_pointing_to_private_or_hidden_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            outside_dir = Path(tmp) / "outside_dir"
            outside_dir.mkdir(parents=True)
            outside_file = outside_dir / "outside.md"
            _write_text(outside_file, "# Outside\n")
            _write_text(vault / "private" / "secret.md", "# Secret\n")
            _write_text(vault / ".git" / "hidden.md", "# Hidden\n")
            _write_text(vault / "config.toml", "[vault]\nname = \"Test\"\n")
            _write_text(vault / "wiki" / "public.md", "# Public\n")
            cfg = load_config(vault, require_file=True)

            ext_file_link = vault / "wiki" / "ext_file.md"
            ext_dir_link = vault / "wiki" / "ext_dir"
            priv_file_link = vault / "wiki" / "priv_file.md"
            priv_dir_link = vault / "wiki" / "priv_dir"
            hidden_dir_link = vault / "wiki" / "hidden_dir"
            toml_link = vault / "wiki" / "fake.md"
            priv_to_pub_link = vault / "private" / "pub_alias.md"
            dangling_pub_link = vault / "wiki" / "dangling.md"
            try:
                ext_file_link.symlink_to(outside_file)
                ext_dir_link.symlink_to(outside_dir, target_is_directory=True)
                priv_file_link.symlink_to(vault / "private" / "secret.md")
                priv_dir_link.symlink_to(vault / "private", target_is_directory=True)
                hidden_dir_link.symlink_to(vault / ".git", target_is_directory=True)
                toml_link.symlink_to(vault / "config.toml")
                priv_to_pub_link.symlink_to(vault / "wiki" / "public.md")
                dangling_pub_link.symlink_to(vault / "wiki" / "future.md")
            except OSError:
                self.skipTest("Symlinks require elevated privilege on this OS")

            for bad in (
                "wiki/ext_file.md",
                "wiki/ext_dir/new_sub/note.md",
                "wiki/priv_file.md",
                "wiki/priv_dir/new_sub/note.md",
                "wiki/hidden_dir/new_sub/note.md",
                "wiki/fake.md",
                "private/pub_alias.md",
            ):
                with self.subTest(symlink=bad):
                    with self.assertRaises(ValueError):
                        resolve_note_path(cfg, bad, must_exist=False)
                    with self.assertRaises((ValueError, FileNotFoundError)):
                        read_note(cfg, bad)
                    with self.assertRaises(ValueError):
                        create_note(cfg, bad, "# Blocked\n")

            # Dangling symlink inside public vault must NOT allow create_note to overwrite/follow it.
            with self.assertRaises(FileExistsError):
                create_note(cfg, "wiki/dangling.md", "# Should fail\n")
            self.assertFalse((vault / "wiki" / "future.md").exists())

    def test_symlink_ancestor_guard_when_os_symlinks_mocked(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            (vault / "wiki").mkdir(parents=True)
            outside = Path(tmp) / "outside_dir"
            outside.mkdir()
            cfg = load_config(vault)

            real_is_symlink = Path.is_symlink
            real_resolve = Path.resolve
            target_dir = real_resolve(vault / "wiki" / "escape_dir")
            priv_dir = real_resolve(vault / "wiki" / "priv_link_dir")
            outside_resolved = real_resolve(outside)
            private_resolved = real_resolve(vault / "private")

            def fake_is_symlink(self_path: Path) -> bool:
                resolved = real_resolve(self_path, strict=False)
                if resolved in (target_dir, priv_dir):
                    return True
                return real_is_symlink(self_path)

            def fake_resolve(self_path: Path, strict: bool = False) -> Path:
                resolved = real_resolve(self_path, strict=strict)
                if resolved == target_dir:
                    return outside_resolved
                if resolved == priv_dir:
                    return private_resolved
                return resolved

            # Pretend escape_dir & priv_link_dir exist as symlinks pointing outside/private,
            # while `sub/note.md` is a non-existent child directory path.
            target_dir.mkdir()
            priv_dir.mkdir()
            with mock.patch.object(Path, "is_symlink", fake_is_symlink):
                with mock.patch.object(Path, "resolve", fake_resolve):
                    with self.assertRaises(ValueError):
                        create_note(cfg, "wiki/escape_dir/sub/note.md", "# Escape\n")
                    with self.assertRaises(ValueError):
                        create_note(cfg, "wiki/priv_link_dir/sub/note.md", "# Private Escape\n")
            self.assertFalse((outside / "sub" / "note.md").exists())
            self.assertFalse((vault / "private" / "sub" / "note.md").exists())

    def test_crash_safety_preserves_existing_file_and_avoids_partial_create(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            cfg = load_config(vault)
            original = "# Safe\n- Original\n"
            c = create_note(cfg, "wiki/safe.md", original)

            with mock.patch("metis.writer.atomic_write_bytes", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    edit_note(cfg, "wiki/safe.md", expected_sha256=c.sha256, content="# Corrupted\n")
            self.assertEqual(read_note(cfg, "wiki/safe.md").content, original)

            with mock.patch("metis.writer.atomic_create_bytes", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    create_note(cfg, "wiki/unsaved.md", "# Unsaved\n")
            self.assertFalse((vault / "wiki" / "unsaved.md").exists())

    def test_cli_note_read_create_edit_and_cp1252_stdout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write_text(vault / CONFIG_FILENAME, '[vault]\nname = "Test"\nlanguage = "tr"\n')

            # 1. create via --content --json
            out_c1 = io.StringIO()
            with redirect_stdout(out_c1):
                rc_c1 = cli_main(
                    [
                        "note",
                        "create",
                        "wiki/guide.md",
                        "--content",
                        "# Rehber\n\nTürkçe: ğ ş ü ö ç ı İ\n",
                        "--vault",
                        str(vault),
                        "--strict",
                        "--json",
                    ]
                )
            self.assertEqual(rc_c1, 0)
            c1 = json.loads(out_c1.getvalue())
            self.assertEqual(c1["action"], "create")
            self.assertEqual(c1["path"], "wiki/guide.md")

            # 2. create via --stdin --json (preserving UTF-8 and CRLF)
            out_c2 = io.StringIO()
            stdin_bytes = io.BytesIO("# Akış\r\nSatır 1\r\nSatır 2\r\n".encode("utf-8"))
            stdin_stream = io.TextIOWrapper(stdin_bytes, encoding="cp1252")
            with mock.patch("sys.stdin", stdin_stream), redirect_stdout(out_c2):
                rc_c2 = cli_main(
                    [
                        "note",
                        "--json",
                        "--vault",
                        str(vault),
                        "--strict",
                        "create",
                        "stream/2026-12-06.md",
                        "--stdin",
                    ]
                )
            self.assertEqual(rc_c2, 0)
            c2 = json.loads(out_c2.getvalue())
            self.assertEqual(c2["action"], "create")

            # 3. read --json
            out_r = io.StringIO()
            with redirect_stdout(out_r):
                rc_r = cli_main(
                    ["note", "read", "stream/2026-12-06.md", "--vault", str(vault), "--strict", "--json"]
                )
            self.assertEqual(rc_r, 0)
            r_data = json.loads(out_r.getvalue())
            self.assertEqual(r_data["sha256"], c2["sha256"])
            self.assertEqual(r_data["content"], "# Akış\r\nSatır 1\r\nSatır 2\r\n")

            # 4. edit via --old / --new --json (with LF on CRLF file)
            out_e1 = io.StringIO()
            with redirect_stdout(out_e1):
                rc_e1 = cli_main(
                    [
                        "note",
                        "edit",
                        "stream/2026-12-06.md",
                        "--expected-sha256",
                        r_data["sha256"],
                        "--old",
                        "Satır 1\nSatır 2",
                        "--new",
                        "Satır 1\nSatır 2 güncel",
                        "--vault",
                        str(vault),
                        "--strict",
                        "--json",
                    ]
                )
            self.assertEqual(rc_e1, 0)
            e1 = json.loads(out_e1.getvalue())
            self.assertEqual(e1["action"], "edit")
            self.assertEqual(e1["previous_sha256"], r_data["sha256"])
            self.assertEqual(
                (vault / "stream" / "2026-12-06.md").read_bytes(),
                "# Akış\r\nSatır 1\r\nSatır 2 güncel\r\n".encode("utf-8"),
            )

            # 5. Stale sha256 conflict via CLI exits with code 2 and reports current sha256 on stderr.
            err_conflict = io.StringIO()
            with redirect_stderr(err_conflict):
                rc_conflict = cli_main(
                    [
                        "note",
                        "edit",
                        "stream/2026-12-06.md",
                        "--expected-sha256",
                        r_data["sha256"],
                        "--content",
                        "stale overwrite",
                        "--vault",
                        str(vault),
                        "--strict",
                    ]
                )
            self.assertEqual(rc_conflict, 2)
            self.assertIn(e1["sha256"], err_conflict.getvalue())

            # 6. edit via --stdin --json
            out_e2 = io.StringIO()
            with mock.patch("sys.stdin", io.StringIO("# Replaced\n")), redirect_stdout(out_e2):
                rc_e2 = cli_main(
                    [
                        "note",
                        "edit",
                        "wiki/guide.md",
                        "--expected-sha256",
                        c1["sha256"],
                        "--stdin",
                        "--vault",
                        str(vault),
                        "--strict",
                        "--json",
                    ]
                )
            self.assertEqual(rc_e2, 0)
            self.assertEqual(json.loads(out_e2.getvalue())["action"], "edit")

            # 7. Protected file blocked by default (exit 2), allowed with --allow-protected.
            err_prot = io.StringIO()
            with redirect_stderr(err_prot):
                rc_prot = cli_main(
                    [
                        "note",
                        "create",
                        "mind/profile.md",
                        "--content",
                        "# Profile\n",
                        "--vault",
                        str(vault),
                        "--strict",
                    ]
                )
            self.assertEqual(rc_prot, 2)
            self.assertIn("proposals", err_prot.getvalue().lower())

            out_prot = io.StringIO()
            with redirect_stdout(out_prot):
                rc_prot_ok = cli_main(
                    [
                        "note",
                        "create",
                        "mind/profile.md",
                        "--content",
                        "# Profile\n- Turkish: ğ ş ü ö ç ı İ\n",
                        "--allow-protected",
                        "--vault",
                        str(vault),
                        "--strict",
                        "--json",
                    ]
                )
            self.assertEqual(rc_prot_ok, 0)
            prof_sha = json.loads(out_prot.getvalue())["sha256"]

            # 8. Invalid CLI combinations & FileExistsError / FileNotFoundError -> exit 2.
            for bad_argv in (
                ["note", "create", "wiki/guide.md", "--content", "dup", "--vault", str(vault)],
                ["note", "read", "wiki/nope.md", "--vault", str(vault)],
                ["note", "edit", "wiki/guide.md", "--expected-sha256", "0" * 64, "--vault", str(vault)],
                [
                    "note",
                    "edit",
                    "wiki/guide.md",
                    "--expected-sha256",
                    "0" * 64,
                    "--old",
                    "a",
                    "--vault",
                    str(vault),
                ],
                [
                    "note",
                    "edit",
                    "wiki/guide.md",
                    "--expected-sha256",
                    "0" * 64,
                    "--content",
                    "x",
                    "--old",
                    "a",
                    "--new",
                    "b",
                    "--vault",
                    str(vault),
                ],
            ):
                with self.subTest(bad_argv=bad_argv):
                    err = io.StringIO()
                    with redirect_stderr(err):
                        rc_bad = cli_main(bad_argv)
                    self.assertEqual(rc_bad, 2)
                    self.assertTrue(err.getvalue().startswith("error:"))

            # 9. cp1252 TextIOWrapper stdout with Turkish characters must never raise UnicodeEncodeError.
            raw_out = io.BytesIO()
            cp1252_out = io.TextIOWrapper(raw_out, encoding="cp1252", errors="strict")
            with mock.patch("sys.stdout", cp1252_out):
                rc_cp = cli_main(["note", "read", "mind/profile.md", "--vault", str(vault)])
            cp1252_out.flush()
            self.assertEqual(rc_cp, 0)
            self.assertIn(prof_sha, raw_out.getvalue().decode("utf-8", errors="replace"))

    def test_windows_ntfs_bypasses_private_writes_sha_format_crlf_and_stdin_buffer(self) -> None:
        from metis._io import atomic_create_bytes

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            vault.mkdir()
            cfg = load_config(vault)

            # 1. Trailing-dot / trailing-space / NTFS ADS (:) / UNC paths rejected fail-closed.
            for bad_path in (
                "mind./profile.md",
                "private./secret.md",
                "wiki /note.md",
                "mind/profile.md:hidden.md",
                "wiki/note.md:stream.md",
                r"\\server\share\note.md",
            ):
                with self.subTest(bad_path=bad_path):
                    with self.assertRaises(ValueError):
                        create_note(cfg, bad_path, "# Nope\n")
            self.assertFalse((vault / "mind" / "profile.md").exists())
            self.assertFalse((vault / "private" / "secret.md").exists())

            # Case-insensitive protected target check (APFS/Windows safety).
            with self.assertRaises(ProtectedNoteError):
                create_note(cfg, "MIND/PROFILE.MD", "# Bypass attempt\n")

            # 2. Cannot write `visibility: private` frontmatter via create_note or edit_note.
            with self.assertRaises(ValueError):
                create_note(cfg, "wiki/sneaky.md", "---\nvisibility: private\n---\nSecret\n")
            self.assertFalse((vault / "wiki" / "sneaky.md").exists())

            w_pub = create_note(cfg, "wiki/pub.md", "# Public\nVisible\n")
            with self.assertRaises(ValueError):
                edit_note(
                    cfg,
                    "wiki/pub.md",
                    expected_sha256=w_pub.sha256,
                    content="---\nvisibility: private\n---\nHidden\n",
                )
            self.assertEqual(read_note(cfg, "wiki/pub.md").sha256, w_pub.sha256)

            # 3. Malformed expected_sha256 raises ValueError (NOT ConflictError).
            for bad_sha in ("not-a-sha256", "0" * 63, "z" * 64, "a" * 65):
                with self.subTest(bad_sha=bad_sha):
                    with self.assertRaises(ValueError) as ctx:
                        edit_note(cfg, "wiki/pub.md", expected_sha256=bad_sha, content="x")
                    self.assertNotIsInstance(ctx.exception, ConflictError)

            # 4. CRLF single-line old_text -> multi-line new_text keeps pure CRLF.
            crlf_path = vault / "wiki" / "crlf2.md"
            crlf_path.write_bytes(b"# Title\r\nLine 1\r\nLine 2\r\n")
            r_crlf = read_note(cfg, "wiki/crlf2.md")
            w_crlf = edit_note(
                cfg,
                "wiki/crlf2.md",
                expected_sha256=r_crlf.sha256,
                old_text="Line 1",
                new_text="Line 1a\nLine 1b",
            )
            self.assertEqual(
                crlf_path.read_bytes(),
                b"# Title\r\nLine 1a\r\nLine 1b\r\nLine 2\r\n",
            )
            self.assertEqual(w_crlf.sha256, read_note(cfg, "wiki/crlf2.md").sha256)

            # 5. Empty content creation (`--content ""`) and snippet deletion (`--new ""`).
            out_empty = io.StringIO()
            with redirect_stdout(out_empty):
                rc_empty = cli_main(
                    ["note", "create", "wiki/empty.md", "--content", "", "--vault", str(vault), "--json"]
                )
            self.assertEqual(rc_empty, 0)
            self.assertEqual(read_note(cfg, "wiki/empty.md").content, "")

            out_del = io.StringIO()
            with redirect_stdout(out_del):
                rc_del = cli_main(
                    [
                        "note",
                        "edit",
                        "wiki/pub.md",
                        "--expected-sha256",
                        w_pub.sha256,
                        "--old",
                        "Visible\n",
                        "--new",
                        "",
                        "--vault",
                        str(vault),
                        "--json",
                    ]
                )
            self.assertEqual(rc_del, 0)
            self.assertEqual(read_note(cfg, "wiki/pub.md").content, "# Public\n")

            # 6. CLI `--stdin` reads raw UTF-8 buffer directly, preserving CRLF even under cp1252 wrapper.
            raw_in = io.BytesIO("Türkçe — ğ ş ı\r\nSatır 2\r\n".encode("utf-8"))
            cp1252_in = io.TextIOWrapper(raw_in, encoding="cp1252")
            out_stdin = io.StringIO()
            with mock.patch("sys.stdin", cp1252_in), redirect_stdout(out_stdin):
                rc_in = cli_main(
                    ["note", "create", "wiki/stdin-crlf.md", "--stdin", "--vault", str(vault), "--json"]
                )
            self.assertEqual(rc_in, 0)
            self.assertEqual(
                (vault / "wiki" / "stdin-crlf.md").read_bytes(),
                "Türkçe — ğ ş ı\r\nSatır 2\r\n".encode("utf-8"),
            )

            # 7. atomic_create_bytes falls back cleanly when os.link raises OSError and cleans up tmp.
            fb_target = vault / "wiki" / "fallback.md"
            with mock.patch("os.link", side_effect=OSError("hardlinks unsupported")):
                atomic_create_bytes(fb_target, b"# Fallback\n")
            self.assertEqual(fb_target.read_bytes(), b"# Fallback\n")
            self.assertEqual(list((vault / "wiki").glob("*.tmp")), [])

    def test_cli_note_create_and_edit_stdin_under_non_utf8_subprocess_encoding(self) -> None:
        """Subprocess regression: note create/edit --stdin preserve Turkish UTF-8 under cp1252/cp1254."""
        repo_root = str(Path(__file__).resolve().parents[1])
        initial_text = "# Türkçe Not — ğşüöçıĞŞÜÖÇİ\r\nİlk satır.\r\n"
        updated_text = "# Güncel Türkçe Not — ğşüöçıĞŞÜÖÇİ\r\nİkinci satır.\r\n"

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write_text(vault / CONFIG_FILENAME, "[vault]\nname = 'StdinVault'\n")

            env = os.environ.copy()
            env["PYTHONUTF8"] = "0"
            env["PYTHONIOENCODING"] = "cp1254"
            env["PYTHONPATH"] = (
                f"{repo_root}{os.pathsep}{env['PYTHONPATH']}"
                if env.get("PYTHONPATH")
                else repo_root
            )

            proc_create = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "metis",
                    "note",
                    "create",
                    "wiki/turkce.md",
                    "--stdin",
                    "--vault",
                    str(vault),
                    "--json",
                ],
                input=initial_text.encode("utf-8"),
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc_create.returncode, 0, proc_create.stderr.decode("utf-8", errors="replace"))
            created = json.loads(proc_create.stdout.decode("utf-8"))
            self.assertEqual((vault / "wiki" / "turkce.md").read_bytes(), initial_text.encode("utf-8"))

            proc_edit = subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "metis",
                    "note",
                    "edit",
                    "wiki/turkce.md",
                    "--expected-sha256",
                    created["sha256"],
                    "--stdin",
                    "--vault",
                    str(vault),
                    "--json",
                ],
                input=updated_text.encode("utf-8"),
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(proc_edit.returncode, 0, proc_edit.stderr.decode("utf-8", errors="replace"))
            self.assertEqual((vault / "wiki" / "turkce.md").read_bytes(), updated_text.encode("utf-8"))

    def test_custom_protected_files_blocks_memory_and_custom_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write_text(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[proposals]",
                        'protected_files = ["mind/profile.md", "mind/decisions.md", "mind/memory.md", "wiki/charter.md"]',
                    ]
                )
                + "\n",
            )
            cfg = load_config(vault, require_file=True)

            # Direct create/edit on mind/memory.md and wiki/charter.md are blocked by default.
            for rel in ("mind/memory.md", "MIND/MEMORY.MD", "wiki/charter.md"):
                with self.assertRaises(ProtectedNoteError):
                    create_note(cfg, rel, "# Blocked\n")

            created_mem = create_note(cfg, "mind/memory.md", "# Memory\n- Initial\n", allow_protected=True)
            created_charter = create_note(cfg, "wiki/charter.md", "# Charter\n- Rule 1\n", allow_protected=True)

            with self.assertRaises(ProtectedNoteError):
                edit_note(
                    cfg,
                    "mind/memory.md",
                    expected_sha256=created_mem.sha256,
                    content="# Hacked\n",
                )
            with self.assertRaises(ProtectedNoteError):
                edit_note(
                    cfg,
                    "wiki/charter.md",
                    expected_sha256=created_charter.sha256,
                    content="# Hacked\n",
                )

            # Non-protected files (mind/state.md, wiki/other.md) remain directly writable.
            create_note(cfg, "mind/state.md", "# State\n")
            create_note(cfg, "wiki/other.md", "# Other\n")

            # Empty protected_files allows direct writes to profile.md too.
            _write_text(vault / CONFIG_FILENAME, "[proposals]\nprotected_files = []\n")
            cfg_open = load_config(vault, require_file=True)
            create_note(cfg_open, "mind/profile.md", "# Open Profile\n")
            self.assertEqual(read_note(cfg_open, "mind/profile.md").content, "# Open Profile\n")


if __name__ == "__main__":
    unittest.main()
