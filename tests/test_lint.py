"""Unit tests for the 0-token vault lint / doctor engine."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, load_config
from metis.doctor import format_doctor_report, run_doctor
from metis.lint import format_lint_report, run_lint


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


class TestLint(unittest.TestCase):
    def test_healthy_vault_reports_ok(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / "wiki" / "index.md", "# Wiki\n- [[python]]\n- [RAG](concepts/rag.md)\n")
            _write(vault / "wiki" / "python.md", "# Python\nSee [[concepts/rag|RAG]] and [[#Tips]].\n")
            _write(vault / "wiki" / "concepts" / "rag.md", "# RAG\n![[diagram.png]]\n")
            _write(vault / "assets" / "diagram.png", "fake-png")
            _write(
                vault / "mind" / "proposals.md",
                "# Proposals\n- [x] Approved item\n",
            )

            report = run_lint(load_config(vault))
            self.assertFalse(report.has_issues)
            self.assertFalse(report.has_pending)
            self.assertEqual(report.inbox_count, 0)
            self.assertEqual(report.proposals_count, 0)
            self.assertEqual(report.broken_links, ())
            self.assertFalse(report.wiki_index.has_drift)
            self.assertIn("Metis Doctor [OK]", format_lint_report(report))

    def test_counts_inbox_and_proposals_while_ignoring_private_and_code(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / "01-inbox" / "idea-1.md", "# Idea 1\n")
            _write(vault / "01-inbox" / "sub" / "idea-2.md", "# Idea 2\n")
            _write(
                vault / "01-inbox" / "secret-idea.md",
                "---\nvisibility: private\n---\n# Secret\n",
            )
            _write(vault / "01-inbox" / "clipping.pdf", "binary-placeholder")

            _write(
                vault / "mind" / "proposals.md",
                "\n".join(
                    [
                        "# Pending Proposals",
                        "- [ ] Update profile: prefers concise Turkish replies",
                        "* [ ] Record decision: use SQLite FTS5",
                        "- [x] Already approved",
                        "```markdown",
                        "- [ ] Example inside code fence must be ignored",
                        "```",
                        "<!-- - [ ] Commented placeholder must be ignored -->",
                    ]
                ),
            )

            report = run_lint(load_config(vault))
            self.assertFalse(report.has_issues)
            self.assertTrue(report.has_pending)
            self.assertEqual(
                report.inbox_pending,
                ("01-inbox/idea-1.md", "01-inbox/sub/idea-2.md"),
            )
            self.assertEqual(report.proposals_count, 2)
            self.assertEqual(
                report.proposals_pending,
                (
                    "Update profile: prefers concise Turkish replies",
                    "Record decision: use SQLite FTS5",
                ),
            )

    def test_broken_wikilinks_and_code_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / "wiki" / "index.md", "- [[alpha]]\n")
            _write(
                vault / "wiki" / "alpha.md",
                "\n".join(
                    [
                        "# Alpha",
                        "Inline code `[[ignored-inline]]` should not trigger.",
                        "```md",
                        "[[ignored-fence]]",
                        "```",
                        "Valid self link [[#Alpha]] and valid [[alpha|self]].",
                        "Broken link: [[missing-page#Heading|Label]].",
                        "Broken path: [[wiki/nonexistent]].",
                    ]
                ),
            )

            report = run_lint(load_config(vault))
            self.assertTrue(report.has_issues)
            self.assertEqual(len(report.broken_links), 2)
            self.assertEqual(report.broken_links[0].source, "wiki/alpha.md")
            self.assertEqual(report.broken_links[0].target, "missing-page")
            self.assertEqual(report.broken_links[0].line, 7)
            self.assertEqual(report.broken_links[1].target, "wiki/nonexistent")
            self.assertEqual(report.broken_links[1].line, 8)

    def test_broken_links_in_append_only_history_are_informational(self) -> None:
        for custom in (False, True):
            with self.subTest(custom_paths=custom), tempfile.TemporaryDirectory() as tmp:
                vault = Path(tmp) / "vault"
                stream, archive = "stream", "mind/archive"
                if custom:
                    stream, archive = "logs", "brain/old"
                    _write(
                        vault / CONFIG_FILENAME,
                        '[paths]\nstream = "logs"\nmind = "brain"\n'
                        '[compact]\narchive_dir = "brain/old"\n',
                    )
                _write(vault / "wiki" / "index.md", "- [[kept]]\n")
                kept = _write(vault / "wiki" / "kept.md", "# Kept\n")
                _write(vault / stream / "2026-12-11.md", "See [[wiki/removed]] and [[kept]].\n")
                _write(vault / archive / "handoff-2026-12.md", "See [[tasks/T-1]].\n")
                _write(
                    vault / stream / "secret.md",
                    "---\nvisibility: private\n---\n[[ghost]]\n",
                )
                cfg = load_config(vault)

                report = run_lint(cfg)
                self.assertFalse(report.has_issues)
                self.assertEqual(report.broken_links, ())
                self.assertEqual(
                    {(b.source, b.target) for b in report.historical_broken_links},
                    {
                        (f"{stream}/2026-12-11.md", "wiki/removed"),
                        (f"{archive}/handoff-2026-12.md", "tasks/T-1"),
                    },
                )
                data = report.to_dict()
                self.assertTrue(data["ok"])
                self.assertEqual(len(data["historical_broken_links"]), 2)
                self.assertIn("Broken wikilinks in history: 2", format_lint_report(report))

                doctor = run_doctor(cfg, probe_python=False)
                self.assertFalse(doctor.lint.has_issues)
                self.assertFalse([e for e in doctor.errors if "wikilink" in e])
                self.assertIn("broken wikilinks in history: 2", format_doctor_report(doctor))

                # The same dead link in an editable note, or in a folder that only
                # shares the name prefix, is still a health issue.
                kept.write_text("See [[wiki/removed]].\n", encoding="utf-8")
                _write(vault / f"{stream}-notes" / "a.md", "See [[wiki/removed]].\n")
                report = run_lint(cfg)
                self.assertTrue(report.has_issues)
                self.assertEqual(
                    {b.source for b in report.broken_links},
                    {"wiki/kept.md", f"{stream}-notes/a.md"},
                )
                self.assertEqual(len(report.historical_broken_links), 2)

    def test_privacy_boundary_in_lint(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            # Private folder note with broken links must NEVER be scanned.
            _write(vault / "private" / "diary.md", "Broken [[ghost-private-link]].\n")
            # Frontmatter-private note in wiki must NEVER be scanned or required in index.
            _write(
                vault / "wiki" / "personal-secret.md",
                "---\nvisibility: private\n---\nBroken [[another-ghost]].\n",
            )
            _write(vault / "wiki" / "index.md", "- [[public-note]]\n")
            # Public note referencing a private note must NOT confirm private note exists.
            _write(vault / "wiki" / "public-note.md", "See [[diary]] and [[personal-secret]].\n")

            report = run_lint(load_config(vault))
            # Only public-note.md and index.md are scanned.
            self.assertEqual(report.scanned_files, 2)
            # wiki/index.md has zero drift because personal-secret.md is private.
            self.assertFalse(report.wiki_index.has_drift)
            # Both links from public-note.md fail to resolve to public targets.
            broken_targets = [b.target for b in report.broken_links]
            self.assertEqual(broken_targets, ["diary", "personal-secret"])

    def test_wiki_index_drift_missing_and_stale(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / "wiki" / "index.md",
                "# Index\n- [[kept]]\n- [[deleted-page]]\n- [Old](stale-page.md)\n",
            )
            _write(vault / "wiki" / "kept.md", "# Kept\n")
            _write(vault / "wiki" / "unlisted.md", "# Unlisted\n")

            report = run_lint(load_config(vault))
            self.assertTrue(report.has_issues)
            self.assertTrue(report.wiki_index.has_drift)
            self.assertEqual(report.wiki_index.missing_from_index, ("wiki/unlisted.md",))
            self.assertEqual(
                report.wiki_index.stale_in_index,
                ("deleted-page", "stale-page.md"),
            )

    def test_missing_wiki_index_flagged_when_wiki_has_pages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / "wiki" / "orphan.md", "# Orphan\n")

            report = run_lint(load_config(vault))
            self.assertTrue(report.wiki_index.has_drift)
            self.assertFalse(report.wiki_index.index_exists)
            self.assertEqual(report.wiki_index.missing_from_index, ("wiki/orphan.md",))

    def test_custom_config_paths_honored(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[paths]",
                        'inbox = "drop"',
                        'wiki = "kb"',
                        'mind = "brain"',
                        "[mind_files]",
                        'proposals = "queue.md"',
                        "[wiki_files]",
                        'index = "catalog.md"',
                    ]
                ),
            )
            _write(vault / "drop" / "note.md", "# Raw\n")
            _write(vault / "brain" / "queue.md", "- [ ] Review me\n")
            _write(vault / "kb" / "catalog.md", "- [[topic]]\n")
            _write(vault / "kb" / "topic.md", "# Topic\n")

            report = run_lint(load_config(vault, require_file=True))
            self.assertFalse(report.has_issues)
            self.assertEqual(report.inbox_pending, ("drop/note.md",))
            self.assertEqual(report.proposals_count, 1)
            self.assertEqual(report.wiki_index.index_path, "kb/catalog.md")
            self.assertEqual(report.wiki_index.wiki_page_count, 1)

    def test_cli_doctor_alias_json_and_exit_codes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / "01-inbox" / "pending.md", "# Pending\n")
            _write(vault / "wiki" / "index.md", "- [[ok]]\n")
            _write(vault / "wiki" / "ok.md", "# OK\n")

            buf = io.StringIO()
            with redirect_stdout(buf):
                rc = cli_main(["doctor", "--vault", str(vault), "--json"])
            self.assertEqual(rc, 0)
            data = json.loads(buf.getvalue())
            self.assertTrue(data["ok"])
            self.assertEqual(data["inbox"]["count"], 1)

            buf2 = io.StringIO()
            with redirect_stdout(buf2):
                rc_pending = cli_main(
                    ["lint", "--vault", str(vault), "--fail-on-pending"]
                )
            self.assertEqual(rc_pending, 1)

            # Introduce a broken link -> exit code 1 even without --fail-on-pending.
            _write(vault / "wiki" / "ok.md", "Broken [[nope]].\n")
            buf3 = io.StringIO()
            with redirect_stdout(buf3):
                rc_broken = cli_main(["lint", "--vault", str(vault)])
            self.assertEqual(rc_broken, 1)

    def test_disabled_wiki_index_skips_catalog_check_and_downstream_calls(self) -> None:
        from metis.distill import collect_distill_bundle, render_distill_prompt
        from metis.schedule import generate_schedule_template
        from metis.search import retrieve

        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(vault / CONFIG_FILENAME, '[wiki_files]\nindex = ""\n')
            _write(vault / "wiki" / "orphan-one.md", "# Orphan One\nReal wiki content.\n")
            _write(vault / "wiki" / "orphan-two.md", "# Orphan Two\nSee [[orphan-one]].\n")

            cfg = load_config(vault, require_file=True)
            self.assertIsNone(cfg.wiki_index_file)

            report = run_lint(cfg)
            self.assertFalse(report.has_issues)
            self.assertTrue(report.wiki_index.disabled)
            self.assertFalse(report.wiki_index.has_drift)
            self.assertEqual(report.wiki_index.index_path, "")
            self.assertFalse(report.wiki_index.index_exists)
            self.assertEqual(report.wiki_index.missing_from_index, ())
            self.assertEqual(report.wiki_index.stale_in_index, ())
            self.assertIn("Wiki index: disabled", format_lint_report(report))

            payload = report.to_dict()
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["wiki_index"]["disabled"])
            self.assertFalse(payload["wiki_index"]["has_drift"])

            # Downstream helpers handle disabled wiki_index_file without crashing.
            cat = retrieve(cfg, mode="index")
            self.assertEqual(cat.total_matches, 0)
            self.assertEqual(cat.catalog_path, "")
            bundle = collect_distill_bundle(cfg)
            self.assertEqual(bundle.existing_wiki_index, "")
            prompt = render_distill_prompt(bundle, cfg)
            self.assertIn("`wiki/` pages", prompt)
            sched = generate_schedule_template(cfg, fmt="hermes")
            self.assertIn("`wiki/`", sched.template)
            self.assertNotIn("index.md", sched.template)


if __name__ == "__main__":
    unittest.main()
