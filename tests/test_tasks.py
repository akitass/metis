"""Comprehensive unit and CLI tests for Metis v0.5.0 Task Engine (`tasks/`)."""

from __future__ import annotations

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

from metis.__main__ import main as cli_main
from metis.checkpoints import build_brief, format_brief_human
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, VaultPaths, load_config
from metis.doctor import format_doctor_report, run_doctor
from metis.hooks import handle_pre_invocation
from metis.onboarding import OnboardingAnswers, initialize_vault, render_vault_agents_markdown
from metis.search import index_vault, search_vault
from metis.tasks import (
    TaskConflictError,
    TaskValidationError,
    create_task,
    get_task,
    list_tasks,
    parse_task_markdown,
    update_task,
    validate_task_id,
)


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class TestTaskEngine(unittest.TestCase):
    def test_lazy_tasks_dir_id_validation_create_and_duplicate_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            initialize_vault(vault, OnboardingAnswers(vault_name="TaskVault", adapters=()))

            # Lazy init must NOT pre-create `tasks/`.
            self.assertFalse((vault / "tasks").exists())
            cfg = load_config(vault, require_file=True)
            self.assertEqual(cfg.paths.tasks, "tasks")

            # Fail-closed task ID validation.
            for bad_id in (
                "",
                "   ",
                "../escape",
                "sub/T-1",
                r"sub\T-1",
                "/abs",
                ".hidden",
                "T-1.",
                "T-1:ads",
                "T 1",
                "T-1\nfoo",
                "CON",
                "nul.txt",
                "a" * 65,
            ):
                with self.assertRaises(TaskValidationError, msg=f"Should reject id: {bad_id!r}"):
                    validate_task_id(bad_id)

            # First task creates `tasks/` on demand and verifies post-write readback.
            t1 = create_task(
                cfg,
                task_id="T-1",
                title='Ship "Task Engine" #v0.5 — Türkçe ğşüöçı',
                status="active",
                owner="aki",
                project="metis",
                due="2026-12-20",
                tags=["v0.5", "core"],
                body="Initial details with quote \"test\" and Turkish ğşüöçı.",
            )
            self.assertTrue((vault / "tasks").is_dir())
            self.assertTrue((vault / "tasks" / "T-1.md").is_file())
            self.assertEqual(t1.id, "T-1")
            self.assertEqual(t1.kind, "task")
            self.assertEqual(t1.revision, 1)
            self.assertEqual(t1.status, "active")
            self.assertEqual(t1.visibility, "internal")
            self.assertEqual(t1.title, 'Ship "Task Engine" #v0.5 — Türkçe ğşüöçı')
            self.assertEqual(t1.tags, ("v0.5", "core"))
            self.assertTrue(t1.sha256)

            # Duplicate ID (exact or case-insensitive) must be rejected without overwriting.
            with self.assertRaises(FileExistsError):
                create_task(cfg, task_id="T-1", title="Overwrite attempt")
            with self.assertRaises(FileExistsError):
                create_task(cfg, task_id="t-1", title="Case collision attempt")

            # Re-parse raw file directly to verify clean YAML roundtrip.
            parsed = parse_task_markdown((vault / "tasks" / "T-1.md").read_text(encoding="utf-8"))
            self.assertEqual(parsed.title, t1.title)
            self.assertEqual(parsed.revision, 1)

    def test_revision_optimistic_locking_and_cli_conflict_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "LockVault"\n')
            cfg = load_config(vault, require_file=True)

            t1 = create_task(cfg, task_id="T-10", title="Draft spec", status="inbox")
            self.assertEqual(t1.revision, 1)

            # Valid update increments revision 1 -> 2.
            t2 = update_task(cfg, task_id="T-10", expected_revision=1, status="active", owner="neo")
            self.assertEqual(t2.revision, 2)
            self.assertEqual(t2.status, "active")
            self.assertEqual(t2.owner, "neo")
            self.assertEqual(t2.created_at, t1.created_at)

            # Stale expected_revision=1 fails with TaskConflictError reporting current revision 2.
            before_bytes = (vault / "tasks" / "T-10.md").read_bytes()
            with self.assertRaises(TaskConflictError) as ctx:
                update_task(cfg, task_id="T-10", expected_revision=1, status="done")
            self.assertEqual(ctx.exception.expected_revision, 1)
            self.assertEqual(ctx.exception.current_revision, 2)
            self.assertEqual((vault / "tasks" / "T-10.md").read_bytes(), before_bytes)

            # CLI update with stale revision exits with code 2 and prints current revision on stderr.
            err_buf = io.StringIO()
            with redirect_stderr(err_buf):
                rc = cli_main(
                    [
                        "task",
                        "update",
                        "--vault",
                        str(vault),
                        "--id",
                        "T-10",
                        "--expected-revision",
                        "1",
                        "--status",
                        "waiting",
                    ]
                )
            self.assertEqual(rc, 2)
            self.assertIn("current revision is 2", err_buf.getvalue())

            # Standard task transitions to done without requiring evidence.
            out_done = io.StringIO()
            with redirect_stdout(out_done):
                rc_done = cli_main(
                    [
                        "task",
                        "update",
                        "--vault",
                        str(vault),
                        "--id",
                        "T-10",
                        "--expected-revision",
                        "2",
                        "--status",
                        "done",
                        "--json",
                    ]
                )
            self.assertEqual(rc_done, 0)
            done_data = json.loads(out_done.getvalue())
            self.assertEqual(done_data["revision"], 3)
            self.assertEqual(done_data["status"], "done")

    def test_strict_completion_contract_word_boundary_and_criterion_lock(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "StrictVault"\n')
            _write(
                vault / "02-projects" / "wrong-id.md",
                "# Log\nFinished T-10, T-1a, T-1.2, XT-1, T-1-sub, ğT-1, T-1ş.\n",
            )
            _write(vault / "02-projects" / "valid-proof.md", "# Proof\nVerified completion of T-1'i.\n")
            _write(vault / "private" / "priv-proof.md", "# Private\nCompleted T-1 secretly.\n")
            _write(
                vault / "02-projects" / "fm-private.md",
                "---\nvisibility: private\n---\n# Hidden\nCompleted T-1.\n",
            )
            cfg = load_config(vault, require_file=True)

            t1 = create_task(
                cfg,
                task_id="T-1",
                title="Strict release gate",
                status="active",
                completion_contract="strict",
                completion_criterion="Unit tests and proof note recorded",
                body="Task T-1 body.",
            )
            self.assertEqual(t1.completion_contract, "strict")

            # 1) Missing evidence_refs -> rejected.
            with self.assertRaises(TaskValidationError):
                update_task(cfg, task_id="T-1", expected_revision=1, status="done")

            # 2) Non-existent evidence file -> rejected.
            with self.assertRaises(TaskValidationError):
                update_task(
                    cfg,
                    task_id="T-1",
                    expected_revision=1,
                    status="done",
                    evidence_refs=["02-projects/does-not-exist.md"],
                )

            # 3) Private path & visibility: private note -> rejected.
            for priv_ref in ("private/priv-proof.md", "02-projects/fm-private.md"):
                with self.assertRaises(TaskValidationError, msg=f"Should reject private ref: {priv_ref}"):
                    update_task(
                        cfg,
                        task_id="T-1",
                        expected_revision=1,
                        status="done",
                        evidence_refs=[priv_ref],
                    )

            # 4) Self-reference (`tasks/T-1.md`) -> rejected.
            with self.assertRaises(TaskValidationError):
                update_task(
                    cfg,
                    task_id="T-1",
                    expected_revision=1,
                    status="done",
                    evidence_refs=["tasks/T-1.md"],
                )

            # 5) Word-boundary check: `T-10` / `T-1a` / `T-1.2` / `XT-1` must NOT satisfy `T-1`.
            with self.assertRaises(TaskValidationError):
                update_task(
                    cfg,
                    task_id="T-1",
                    expected_revision=1,
                    status="done",
                    evidence_refs=["02-projects/wrong-id.md"],
                )

            # 6) Modifying `completion_criterion` OR downgrading `strict` -> `standard` in the SAME update as `done` -> rejected!
            with self.assertRaises(TaskValidationError):
                update_task(
                    cfg,
                    task_id="T-1",
                    expected_revision=1,
                    status="done",
                    completion_criterion="Weakened criterion",
                    evidence_refs=["02-projects/valid-proof.md"],
                )
            with self.assertRaises(TaskValidationError):
                update_task(
                    cfg,
                    task_id="T-1",
                    expected_revision=1,
                    status="done",
                    completion_contract="standard",
                )

            # 7) Updating `completion_criterion` FIRST in a separate revision (1 -> 2), THEN marking `done` (2 -> 3) succeeds!
            t2 = update_task(
                cfg,
                task_id="T-1",
                expected_revision=1,
                completion_criterion="Updated criterion before completion",
            )
            self.assertEqual(t2.revision, 2)
            t3 = update_task(
                cfg,
                task_id="T-1",
                expected_revision=2,
                status="done",
                evidence_refs=["02-projects/valid-proof.md"],
            )
            self.assertEqual(t3.revision, 3)
            self.assertEqual(t3.status, "done")
            self.assertEqual(t3.evidence_refs, ("02-projects/valid-proof.md",))

            # 8) `cancelled` on a strict task does NOT require evidence.
            tc = create_task(
                cfg,
                task_id="T-2",
                title="Cancelled strict task",
                status="active",
                completion_contract="strict",
                completion_criterion="N/A",
            )
            tc2 = update_task(cfg, task_id="T-2", expected_revision=tc.revision, status="cancelled")
            self.assertEqual(tc2.status, "cancelled")
            self.assertEqual(tc2.revision, 2)

    def test_privacy_filtering_list_show_brief_fts5_and_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "IntegrVault"\n[paths]\ntasks = "work-tasks"\n')
            _write(vault / "02-projects" / "proof.md", "# Proof\nDone T-STRICT.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                # Missing `work-tasks/` is tolerated cleanly by doctor & brief.
                doc_empty = run_doctor(cfg, probe_python=False)
                self.assertFalse(doc_empty.tasks.tasks_dir_exists)
                self.assertFalse(doc_empty.tasks.has_issues)
                self.assertEqual(build_brief(cfg).open_tasks, {"active": 0, "blocked": 0, "waiting": 0})

                # Create public (internal) and private tasks under custom `work-tasks/`.
                create_task(
                    cfg,
                    task_id="T-PUB-1",
                    title="Public Active Task",
                    status="active",
                    owner="aki",
                    project="metis",
                    body="Public searchable keyword: quantumleap.",
                )
                create_task(
                    cfg,
                    task_id="T-PUB-2",
                    title="Public Blocked Task",
                    status="blocked",
                    owner="neo",
                    project="metis",
                )
                create_task(
                    cfg,
                    task_id="T-PUB-3",
                    title="Public Waiting Task",
                    status="waiting",
                    owner="aki",
                    project="other",
                )
                create_task(
                    cfg,
                    task_id="T-PRIV-1",
                    title="XYZZY_CLASSIFIED_PHOENIX",
                    status="active",
                    visibility="private",
                    owner="aki",
                    project="metis",
                    body="Private keyword: hiddenunicorn.",
                )

                # 1) Default list hides private; `--include-private` includes it; filters work.
                pub_list = list_tasks(cfg)
                self.assertEqual([t.id for t in pub_list], ["T-PUB-1", "T-PUB-2", "T-PUB-3"])
                all_list = list_tasks(cfg, include_private=True)
                self.assertIn("T-PRIV-1", [t.id for t in all_list])
                self.assertEqual([t.id for t in list_tasks(cfg, status="blocked")], ["T-PUB-2"])
                self.assertEqual([t.id for t in list_tasks(cfg, project="metis", owner="aki")], ["T-PUB-1"])

                # `show` and `update` reject private task unless `--include-private` (and wrong-case never leaks).
                with self.assertRaises(ValueError):
                    get_task(cfg, "T-PRIV-1")
                with self.assertRaises(FileNotFoundError):
                    get_task(cfg, "t-priv-1")
                # Regression test for macOS case-insensitive APFS where `Path.resolve()` keeps
                # the requested filename casing (`t-priv-1.md`) instead of normalizing to `T-PRIV-1.md`.
                orig_resolve = Path.resolve

                def _macos_like_resolve(p: Path, strict: bool = False) -> Path:
                    resolved = orig_resolve(p, strict=strict)
                    if p.name == "t-priv-1.md":
                        return resolved.with_name(p.name)
                    return resolved

                with mock.patch.object(Path, "resolve", _macos_like_resolve):
                    with self.assertRaises(FileNotFoundError):
                        get_task(cfg, "t-priv-1")
                    with self.assertRaises(FileNotFoundError):
                        update_task(cfg, task_id="t-priv-1", expected_revision=1, status="done")
                with self.assertRaises(ValueError) as priv_upd_ctx:
                    update_task(cfg, task_id="T-PRIV-1", expected_revision=999, status="done")
                self.assertNotIn("current revision", str(priv_upd_ctx.exception).lower())
                self.assertEqual(get_task(cfg, "T-PRIV-1", include_private=True).id, "T-PRIV-1")
                priv_updated = update_task(
                    cfg,
                    task_id="T-PRIV-1",
                    expected_revision=1,
                    status="waiting",
                    include_private=True,
                )
                self.assertEqual(priv_updated.revision, 2)

                # 2) `metis brief` reports public open task counts only, NEVER leaking private title/ID.
                brief = build_brief(cfg)
                self.assertEqual(brief.open_tasks, {"active": 1, "blocked": 1, "waiting": 1})
                brief_human = format_brief_human(brief)
                self.assertIn("Open tasks: 1 active, 1 blocked, 1 waiting", brief_human)
                self.assertNotIn("XYZZY_CLASSIFIED_PHOENIX", brief_human)
                self.assertNotIn("T-PRIV-1", brief_human)

                # 3) FTS5 search & PreInvocation index internal tasks and exclude private tasks!
                index_vault(cfg, force_rebuild=True)
                hit_pub = search_vault(cfg, "quantumleap")
                self.assertEqual([h.path for h in hit_pub.hits], ["work-tasks/T-PUB-1.md"])
                hit_by_id = search_vault(cfg, "T-PUB-1")
                self.assertEqual([h.path for h in hit_by_id.hits], ["work-tasks/T-PUB-1.md"])

                hit_priv = search_vault(cfg, "hiddenunicorn")
                self.assertEqual(hit_priv.hits, ())
                hit_priv_title = search_vault(cfg, "XYZZY_CLASSIFIED_PHOENIX")
                self.assertEqual(hit_priv_title.hits, ())

                pi_pub = handle_pre_invocation(
                    {"cwd": str(vault), "prompt": "Check quantumleap status"},
                    adapter="claude",
                )
                self.assertIn("work-tasks/T-PUB-1.md", pi_pub["hookSpecificOutput"]["additionalContext"])
                pi_priv = handle_pre_invocation(
                    {"cwd": str(vault), "prompt": "Check hiddenunicorn status"},
                    adapter="claude",
                )
                self.assertEqual(pi_priv, {})

                # 4) `metis doctor` audits malformed frontmatter, duplicate IDs, and broken strict evidence (read-only).
                t_strict = create_task(
                    cfg,
                    task_id="T-STRICT",
                    title="Strict proof task",
                    status="done",
                    completion_contract="strict",
                    completion_criterion="Proof file exists",
                    evidence_refs=["02-projects/proof.md"],
                )
                self.assertEqual(t_strict.status, "done")
                # Healthy state first:
                doc_ok = run_doctor(cfg, probe_python=False)
                self.assertFalse(doc_ok.tasks.has_issues)
                self.assertEqual(doc_ok.tasks.total_public_tasks, 4)

                # Now break strict evidence, add malformed task file (including Unicode superscript revision `²`),
                # and add duplicate ID files.
                (vault / "02-projects" / "proof.md").unlink()
                malformed_path = _write(vault / "work-tasks" / "T-BAD.md", "---\nid: T-BAD\n---\nMissing required fields.\n")
                unicode_rev_path = _write(
                    vault / "work-tasks" / "T-SUP.md",
                    '---\nid: "T-SUP"\ntitle: "Bad rev"\nkind: "task"\nrevision: ²\nstatus: "active"\nvisibility: "internal"\ncreated_at: "2026-12-08T00:00:00+00:00"\nupdated_at: "2026-12-08T00:00:00+00:00"\n---\n',
                )
                dup_path = _write(
                    vault / "work-tasks" / "T-PUB-1-copy.md",
                    (vault / "work-tasks" / "T-PUB-1.md").read_text(encoding="utf-8"),
                )
                # Also create an exact-name duplicate via different case / frontmatter id inside another file:
                dup_id_only = _write(
                    vault / "work-tasks" / "T-DUP.md",
                    (vault / "work-tasks" / "T-PUB-2.md").read_text(encoding="utf-8"),
                )

                doc_bad = run_doctor(cfg, probe_python=False)
                self.assertTrue(doc_bad.has_issues)
                self.assertTrue(doc_bad.tasks.has_issues)
                self.assertIn("work-tasks/T-BAD.md", doc_bad.tasks.malformed_files)
                self.assertIn("work-tasks/T-SUP.md", doc_bad.tasks.malformed_files)
                self.assertIn("work-tasks/T-PUB-1-copy.md", doc_bad.tasks.malformed_files)
                self.assertIn("work-tasks/T-DUP.md", doc_bad.tasks.malformed_files)
                self.assertTrue(
                    any("T-PUB-1" in d for d in doc_bad.tasks.duplicate_ids),
                    doc_bad.tasks.duplicate_ids,
                )
                self.assertTrue(
                    any("T-PUB-2" in d for d in doc_bad.tasks.duplicate_ids),
                    doc_bad.tasks.duplicate_ids,
                )
                self.assertIn("T-STRICT (work-tasks/T-STRICT.md)", doc_bad.tasks.broken_strict_tasks)
                formatted = format_doctor_report(doc_bad)
                self.assertIn("6. Tasks [ISSUES FOUND]", formatted)
                self.assertNotIn("XYZZY_CLASSIFIED_PHOENIX", formatted)
                # Read-only guarantee: files untouched.
                self.assertTrue(malformed_path.is_file())
                self.assertTrue(unicode_rev_path.is_file())
                self.assertTrue(dup_path.is_file())
                self.assertTrue(dup_id_only.is_file())

                # Verify exclude_paths & protected_files enforcement + bare YAML key & JSON body=None handling.
                _write(
                    vault / CONFIG_FILENAME,
                    "\n".join(
                        [
                            '[paths]',
                            'tasks = "work-tasks"',
                            '[privacy]',
                            'exclude_paths = ["work-tasks/T-EXCL.md"]',
                            '[proposals]',
                            'protected_files = ["mind/profile.md", "mind/decisions.md", "work-tasks/T-PROT.md"]',
                        ]
                    )
                    + "\n",
                )
                cfg_strict_sec = load_config(vault, require_file=True)
                _write(
                    vault / "work-tasks" / "T-EXCL.md",
                    '---\nid: "T-EXCL"\ntitle: "Excluded"\nkind: "task"\nrevision: 1\nstatus: "active"\nvisibility: "internal"\ncreated_at: "2026-12-08T00:00:00+00:00"\nupdated_at: "2026-12-08T00:00:00+00:00"\nowner:\n---\n',
                )
                with self.assertRaises(ValueError):
                    get_task(cfg_strict_sec, "T-EXCL")
                from metis.writer import ProtectedNoteError

                with self.assertRaises(ProtectedNoteError):
                    create_task(cfg_strict_sec, task_id="T-PROT", title="Blocked", visibility="private")
                # Bare YAML `owner:` parses cleanly as empty string.
                parsed_bare = parse_task_markdown((vault / "work-tasks" / "T-EXCL.md").read_text(encoding="utf-8"))
                self.assertEqual(parsed_bare.owner, "")
                # JSON `body: None` creates cleanly with empty body.
                t_null_body = create_task(cfg_strict_sec, task_id="T-NULL", title="Null body", body=None)  # type: ignore[arg-type]
                self.assertEqual(t_null_body.body, "")

                # Verify vault_agents.md includes custom tasks_dir cleanly.
                rendered_agents = render_vault_agents_markdown(cfg)
                self.assertIn("`work-tasks/`", rendered_agents)
                self.assertIn("metis task create|update|list|show", rendered_agents)

    def test_cli_task_json_file_and_windows_utf8_stdin_subprocess(self) -> None:
        """Verify CLI `--file`, `--body-file`, `--list`, `--show`, and Windows cp1254 `--stdin` UTF-8."""
        repo_root = str(Path(__file__).resolve().parents[1])
        turkish_title = "Türkçe görev başlığı: ğşüöçıĞŞÜÖÇİ"
        turkish_body = "Detaylı Türkçe açıklama: ğşüöçıĞŞÜÖÇİ ve notlar."

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, '[vault]\nname = "StdinTaskVault"\n')

            env = os.environ.copy()
            env["PYTHONUTF8"] = "0"
            env["PYTHONIOENCODING"] = "cp1254"
            env["PYTHONPATH"] = (
                f"{repo_root}{os.pathsep}{env['PYTHONPATH']}"
                if env.get("PYTHONPATH")
                else repo_root
            )

            # 1) Create via `--stdin` under cp1254 encoding with Turkish UTF-8 characters.
            create_payload = json.dumps(
                {
                    "id": "T-TR-1",
                    "title": turkish_title,
                    "status": "active",
                    "owner": "aki",
                    "project": "metis",
                    "tags": ["türkçe", "v0.5"],
                    "body": turkish_body,
                },
                ensure_ascii=False,
            ).encode("utf-8")
            p_create = subprocess.run(
                [sys.executable, "-m", "metis", "task", "create", "--vault", str(vault), "--stdin", "--json"],
                input=create_payload,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_create.returncode, 0, p_create.stderr.decode("utf-8", errors="replace"))
            created = json.loads(p_create.stdout.decode("utf-8"))
            self.assertEqual(created["id"], "T-TR-1")
            self.assertEqual(created["revision"], 1)
            self.assertEqual(created["title"], turkish_title)
            self.assertEqual(created["body"], turkish_body)

            # 2) Update via `--stdin` under cp1254 encoding.
            updated_title = "Güncel Türkçe başlık: ğşüöçıĞŞÜÖÇİ"
            patch_payload = json.dumps(
                {
                    "id": "T-TR-1",
                    "expected_revision": 1,
                    "title": updated_title,
                    "status": "waiting",
                },
                ensure_ascii=False,
            ).encode("utf-8")
            p_update = subprocess.run(
                [sys.executable, "-m", "metis", "task", "update", "--vault", str(vault), "--stdin", "--json"],
                input=patch_payload,
                capture_output=True,
                env=env,
                check=False,
            )
            self.assertEqual(p_update.returncode, 0, p_update.stderr.decode("utf-8", errors="replace"))
            updated = json.loads(p_update.stdout.decode("utf-8"))
            self.assertEqual(updated["revision"], 2)
            self.assertEqual(updated["title"], updated_title)
            self.assertEqual(updated["status"], "waiting")

            # 3) Create via `--file` + `--body-file`, then `task list --human` & `task show`.
            body_file = _write(Path(tmp) / "body.md", "Loaded from body file.\n")
            task_json = _write(
                Path(tmp) / "task.json",
                json.dumps({"id": "T-FILE-1", "title": "From file", "project": "metis"}),
            )
            out_file = io.StringIO()
            with redirect_stdout(out_file):
                rc_file = cli_main(
                    [
                        "task",
                        "create",
                        "--vault",
                        str(vault),
                        "--file",
                        str(task_json),
                        "--body-file",
                        str(body_file),
                        "--json",
                    ]
                )
            self.assertEqual(rc_file, 0)
            self.assertEqual(json.loads(out_file.getvalue())["body"], "Loaded from body file.")

            out_list = io.StringIO()
            with redirect_stdout(out_list):
                rc_list = cli_main(["task", "list", "--vault", str(vault), "--human"])
            self.assertEqual(rc_list, 0)
            self.assertIn("T-TR-1", out_list.getvalue())
            self.assertIn("T-FILE-1", out_list.getvalue())

            out_show = io.StringIO()
            with redirect_stdout(out_show):
                rc_show = cli_main(["task", "show", "T-TR-1", "--vault", str(vault), "--human"])
            self.assertEqual(rc_show, 0)
            self.assertIn(updated_title, out_show.getvalue())


if __name__ == "__main__":
    unittest.main()
