"""Unit tests for v0.4.0 separated `mind/` layer (`rules.md`, `handoff.md`), scoped rules,
parallel session protection, `compact` decision promotion, and untrusted-data envelopes.
"""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.compact import compact_vault
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, ConfigError, load_config
from metis.handoff import (
    detect_active_project,
    extract_handoff_decisions,
    filter_rules_for_project,
    parse_handoff_cards,
    upsert_handoff_card,
)
from metis.hooks import (
    UNTRUSTED_CONTEXT_LABEL,
    build_pre_invocation_context,
    build_session_context,
    handle_pre_invocation,
    handle_session_start,
)
from metis.onboarding import OnboardingAnswers, initialize_vault, render_vault_agents_markdown
from metis.search import estimate_tokens


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")
    return path


class TestHandoffAndRulesV04(unittest.TestCase):
    def test_scoped_rules_filtering_and_project_detection(self) -> None:
        rules_body = "\n".join(
            [
                "# User Rules",
                "",
                "- Always reply candidly.",
                "- Never leak credentials. [scope: global]",
                "- Use Python stdlib only. [scope: metis]",
                "  - Sub-rule for Metis zero-dep policy.",
                "- [scope: web-app] Use strict TypeScript.",
                "- Keep migrations reversible. [scope: metis, backend]",
                "",
                "## Web-Only Section",
                "- [scope: web-app] Prefer CSS modules.",
                "",
                "## Scoped Heading [scope: web-app]",
                "- Use React hooks.",
                "",
                "## General Notes",
                "- Global bullet with fenced example:",
                "  ```markdown",
                "  - [scope: web-app] Do not filter parent global bullet.",
                "  ```",
            ]
        )

        # No active project -> preserves all rules unchanged.
        unfiltered = filter_rules_for_project(rules_body, None)
        self.assertIn("Use Python stdlib only.", unfiltered)
        self.assertIn("Use strict TypeScript.", unfiltered)
        self.assertIn("Prefer CSS modules.", unfiltered)

        # Active project `metis` -> keeps global + metis rules, drops web-app rules, scoped heading children, and empty heading.
        filtered = filter_rules_for_project("\ufeff" + rules_body, "metis")
        self.assertIn("Always reply candidly.", filtered)
        self.assertIn("Never leak credentials.", filtered)
        self.assertIn("Use Python stdlib only.", filtered)
        self.assertIn("Sub-rule for Metis zero-dep policy.", filtered)
        self.assertIn("Keep migrations reversible.", filtered)
        self.assertIn("Global bullet with fenced example:", filtered)
        self.assertNotIn("Use strict TypeScript.", filtered)
        self.assertNotIn("Prefer CSS modules.", filtered)
        self.assertNotIn("## Web-Only Section", filtered)
        self.assertNotIn("Use React hooks.", filtered)

        # Active project detection via projects_dir subpath, external repo basename, and prompt query.
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            external_repo = Path(tmp) / "metis"
            external_repo.mkdir(parents=True)
            _write(vault / CONFIG_FILENAME, "[vault]\nname = 'RulesVault'\n")
            _write(vault / "mind" / "rules.md", rules_body + "\n")
            _write(vault / "02-projects" / "alpha" / "plan.md", "# Alpha\n")

            cfg = load_config(vault, require_file=True)

            # 1) Subpath under 02-projects/<project>
            self.assertEqual(
                detect_active_project(cfg, candidates=(str(vault / "02-projects" / "alpha"),)),
                "alpha",
            )
            # 2) External repo basename matching a known `[scope: metis]` rule
            self.assertEqual(
                detect_active_project(cfg, candidates=(str(external_repo),)),
                "metis",
            )
            # 3) Unambiguous prompt query mentioning `web-app`
            self.assertEqual(
                detect_active_project(cfg, query="Let's refactor the web-app login form"),
                "web-app",
            )
            # 4) Ambiguous prompt mentioning two projects -> returns None (safe fallback to all rules)
            self.assertIsNone(
                detect_active_project(cfg, query="Compare metis and alpha designs")
            )
            # 5) Private `.md` file under 02-projects must NOT leak as active project.
            _write(vault / "02-projects" / "secret-proj.md", "---\nvisibility: private\n---\n# Secret\n")
            self.assertIsNone(
                detect_active_project(cfg, candidates=(str(vault / "02-projects" / "secret-proj.md"),))
            )

    def test_session_start_and_pre_invocation_envelope_weights_and_scoped_rules(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            state_dir = Path(tmp) / "state"
            _write(
                vault / CONFIG_FILENAME,
                "\n".join(
                    [
                        "[vault]",
                        'name = "V04Vault"',
                        "[session_start]",
                        "rules_weight = 0.25",
                        "handoff_weight = 0.25",
                        "state_weight = 0.20",
                        "memory_weight = 0.20",
                        "profile_weight = 0.10",
                    ]
                )
                + "\n",
            )
            _write(
                vault / "mind" / "rules.md",
                "# User Rules\n"
                "- Global rule: stay concise.\n"
                "- [scope: metis] Metis rule: stdlib only.\n"
                "- [scope: otherproj] Other project rule: should hide when metis active.\n",
            )
            _write(
                vault / "mind" / "handoff.md",
                "# Session Handoff\n\n"
                "## 2026-12-08 13:00 · claude · aaaa1111\n"
                "- Finished config tests.\n",
            )
            _write(vault / "mind" / "state.md", "# Active State\n- Shipping v0.4.0.\n")
            _write(vault / "mind" / "memory.md", "# Memory\n- Prefers clean diffs.\n")
            _write(vault / "mind" / "profile.md", "# Profile\n- Engineer.\n")
            _write(vault / "wiki" / "metis-design.md", "# Metis Design\nMetis architecture notes.\n")

            with mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(state_dir)}):
                cfg = load_config(vault, require_file=True)

                # SessionStart WITH active project -> filters rules + labels untrusted data envelope.
                ctx_scoped = build_session_context(cfg, active_project="metis")
                self.assertIn(UNTRUSTED_CONTEXT_LABEL, ctx_scoped)
                self.assertIn("- Active project: metis", ctx_scoped)
                self.assertIn("Global rule: stay concise.", ctx_scoped)
                self.assertIn("Metis rule: stdlib only.", ctx_scoped)
                self.assertNotIn("Other project rule", ctx_scoped)
                self.assertIn("Finished config tests.", ctx_scoped)
                self.assertIn("Shipping v0.4.0.", ctx_scoped)

                # SessionStart WITHOUT active project -> keeps ALL rules.
                ctx_all = build_session_context(cfg)
                self.assertIn(UNTRUSTED_CONTEXT_LABEL, ctx_all)
                self.assertIn("Metis rule: stdlib only.", ctx_all)
                self.assertIn("Other project rule", ctx_all)

                # Handler detects project from payload `project` or `cwd` inside 02-projects.
                (vault / "02-projects" / "metis").mkdir(parents=True)
                ss_out = handle_session_start(
                    {"cwd": str(vault / "02-projects" / "metis")},
                    adapter="hermes",
                )
                self.assertIn("Metis rule: stdlib only.", ss_out["context"])
                self.assertNotIn("Other project rule", ss_out["context"])

                # PreInvocation detects `metis` from prompt -> injects scoped rules + FTS5 hit
                # inside untrusted-data envelope within strict budget.
                pi_out = handle_pre_invocation(
                    {"cwd": str(vault), "prompt": "Review metis architecture"},
                    adapter="claude",
                )
                pi_ctx = pi_out["hookSpecificOutput"]["additionalContext"]
                self.assertIn(UNTRUSTED_CONTEXT_LABEL, pi_ctx)
                self.assertIn("## Scoped Rules (metis)", pi_ctx)
                self.assertIn("Global rule: stay concise.", pi_ctx)
                self.assertIn("Metis rule: stdlib only.", pi_ctx)
                self.assertNotIn("Other project rule", pi_ctx)
                self.assertIn("wiki/metis-design.md", pi_ctx)
                self.assertLessEqual(estimate_tokens(pi_ctx), cfg.retrieval.pre_invocation_max_tokens)

                # Tight PreInvocation budget is still strictly honored.
                tight = build_pre_invocation_context(cfg, "metis architecture", max_tokens=60)
                self.assertTrue(tight)
                self.assertLessEqual(estimate_tokens(tight), 60)

                # Zero weight mutes a section cleanly; invalid negative/bool weights raise ConfigError.
                _write(vault / CONFIG_FILENAME, "[session_start]\nprofile_weight = 0\n")
                cfg_muted = load_config(vault, require_file=True)
                self.assertNotIn("## User Profile", build_session_context(cfg_muted))

                for bad_weight in ("-0.1", "true", '"0.2"'):
                    _write(vault / CONFIG_FILENAME, f"[session_start]\nrules_weight = {bad_weight}\n")
                    with self.assertRaises(ConfigError):
                        load_config(vault, require_file=True)

                # Extreme finite weights normalize safely without NaN/inf crash.
                _write(
                    vault / CONFIG_FILENAME,
                    '[vault]\nname = "V04Vault"\n[session_start]\nrules_weight = 1e308\nhandoff_weight = 1e308\n',
                )
                cfg_huge = load_config(vault, require_file=True)
                self.assertIn("V04Vault", build_session_context(cfg_huge))

    def test_handoff_parallel_session_protection_and_compact_decision_promotion(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            vault = Path(tmp) / "vault"
            _write(
                vault / CONFIG_FILENAME,
                "[compact]\nhandoff_max_entries = 1\n",
            )
            cfg = load_config(vault, require_file=True)

            t1 = datetime(2026, 12, 8, 10, 0, tzinfo=timezone.utc)
            t2 = datetime(2026, 12, 8, 11, 0, tzinfo=timezone.utc)
            t3 = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

            # Session A writes its card.
            upsert_handoff_card(
                cfg,
                session_id="aaaa1111-full-session-id",
                label="claude",
                body="- Initial pass.\n- **Decision:** Keep stdlib only.\n",
                now=t1,
            )
            # Concurrent Session B writes its own card (Session A untouched).
            upsert_handoff_card(
                cfg,
                session_id="bbbb2222-other-session",
                label="codex",
                body="- Working on CSS.\n- **Decision (UI):** Use clean spacing.\n",
                now=t2,
            )
            # Session A updates ONLY its own card -> Session B stays intact!
            upsert_handoff_card(
                cfg,
                session_id="aaaa1111-full-session-id",
                label="claude",
                body=(
                    "- Updated pass.\n"
                    "- **Decision:** Keep stdlib only.\n"
                    "- **Decision (Storage):** Store checkpoints in stream/checkpoints.jsonl.\n"
                    "```md\n- **Decision:** Ignored inside code fence.\n```"
                ),
                now=t3,
            )

            cards = parse_handoff_cards(cfg.handoff_file.read_text(encoding="utf-8"))
            self.assertEqual(len(cards), 2)
            self.assertEqual([c.session_id for c in cards], ["aaaa1111", "bbbb2222"])
            self.assertIn("Updated pass.", cards[0].body)
            self.assertNotIn("Initial pass.", cards[0].body)
            self.assertIn("Working on CSS.", cards[1].body)

            # Extract ignores fenced Decision lines.
            decs = extract_handoff_decisions(cards[0].raw)
            self.assertEqual(
                decs,
                [
                    ("", "Keep stdlib only."),
                    ("Storage", "Store checkpoints in stream/checkpoints.jsonl."),
                ],
            )

            # Pre-seed one decision manually + an opposite statement in mind/decisions.md:
            # exact dedup keeps "Keep stdlib only." once while NOT suppressing distinct "Use SQL."!
            _write(cfg.decisions_file, "# Decisions\n\n- Keep stdlib only.\n- Do not use SQL.\n")

            # Also verify BOM + unclosed code fence + `## Details` in card body stay safe and
            # never swallow concurrent cards, and SessionStart keeps newest cards first!
            upsert_handoff_card(
                cfg,
                session_id="aaaa1111-full-session-id",
                label="claude",
                body=(
                    "- Updated pass.\n"
                    "## Details\n"
                    "- **Decision:** Keep stdlib only.\n"
                    "- **Decision:** Use SQL.\n"
                    "- **Decision (Storage):** Store checkpoints in stream/checkpoints.jsonl.\n"
                    "```md\n- **Decision:** Ignored inside code fence.\n```\n"
                    "```python\nx = 1"
                ),
                now=t3,
            )
            # Prepend BOM on disk to verify BOM tolerance across parse/upsert.
            cfg.handoff_file.write_bytes(b"\xef\xbb\xbf" + cfg.handoff_file.read_bytes())
            cards_after_fence = parse_handoff_cards(cfg.handoff_file.read_text(encoding="utf-8"))
            self.assertEqual([c.session_id for c in cards_after_fence], ["aaaa1111", "bbbb2222"])
            self.assertNotIn("\n## Details\n", cfg.handoff_file.read_text(encoding="utf-8-sig"))

            # SessionStart orders newest handoff card (`aaaa1111`, updated at 12:00 > `bbbb2222` at 11:00)
            # first under tight budget regardless of file position.
            ctx_handoff = build_session_context(cfg, max_tokens=120)
            self.assertIn("aaaa1111", ctx_handoff)

            # Dry-run archives older card `bbbb2222` (11:00), keeping newer `aaaa1111` (12:00),
            # and reports 1 promoted decision (`Use clean spacing.`) with zero writes!
            dry_report = compact_vault(cfg, dry_run=True, now=t3)
            self.assertEqual(dry_report.total_archived_entries, 1)
            self.assertEqual(dry_report.total_promoted_decisions, 1)
            self.assertNotIn("Use clean spacing.", cfg.decisions_file.read_text(encoding="utf-8"))
            self.assertEqual(len(parse_handoff_cards(cfg.handoff_file.read_text(encoding="utf-8"))), 2)

            # Live compact archives older card (bbbb2222 at 11:00), promotes its UI decision,
            # and keeps newer card (aaaa1111 at 12:00) active in mind/handoff.md.
            live_report = compact_vault(cfg, dry_run=False, now=t3)
            self.assertEqual(live_report.total_archived_entries, 1)
            self.assertEqual(live_report.total_promoted_decisions, 1)

            remaining_cards = parse_handoff_cards(cfg.handoff_file.read_text(encoding="utf-8"))
            self.assertEqual([c.session_id for c in remaining_cards], ["aaaa1111"])

            dec_text = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertIn("**Decision (UI):** Use clean spacing.", dec_text)
            self.assertIn("from handoff bbbb2222", dec_text)
            self.assertNotIn("checkpoints.jsonl", dec_text)

            archive_text = (vault / "mind" / "archive" / "handoff-2026-12.md").read_text(encoding="utf-8")
            self.assertIn("## 2026-12-08 11:00 · codex · bbbb2222", archive_text)
            self.assertNotIn("## 2026-12-08 12:00 · claude · aaaa1111", archive_text)
            self.assertEqual(
                live_report.mind_results[0].archive_files,
                ("mind/archive/handoff-2026-12.md",),
            )
            self.assertFalse((vault / "04-archive").exists())

            # Re-running compact is 100% idempotent (zero duplicate decisions).
            again = compact_vault(cfg, dry_run=False, now=t3)
            self.assertEqual(again.total_archived_entries, 0)
            self.assertEqual(again.total_promoted_decisions, 0)
            self.assertEqual(cfg.decisions_file.read_text(encoding="utf-8"), dec_text)

            # Add a newer third session card `cccc3333` at t4 (13:00): compact now archives `aaaa1111` (12:00),
            # promoting `Use SQL.` + `Storage`, deduping `Keep stdlib only.` (count == 1), and ignoring fenced decisions.
            t4 = datetime(2026, 12, 8, 13, 0, tzinfo=timezone.utc)
            upsert_handoff_card(
                cfg,
                session_id="cccc3333-third-session",
                label="hermes",
                body="- Active follow-up session.\n",
                now=t4,
            )

            dry_report_t4 = compact_vault(cfg, dry_run=True, now=t4)
            self.assertEqual(dry_report_t4.total_archived_entries, 1)
            self.assertEqual(dry_report_t4.total_promoted_decisions, 2)
            self.assertNotIn("checkpoints.jsonl", cfg.decisions_file.read_text(encoding="utf-8"))
            self.assertEqual(len(parse_handoff_cards(cfg.handoff_file.read_text(encoding="utf-8"))), 2)

            live_report_t4 = compact_vault(cfg, dry_run=False, now=t4)
            self.assertEqual(live_report_t4.total_archived_entries, 1)
            self.assertEqual(live_report_t4.total_promoted_decisions, 2)

            remaining_cards_t4 = parse_handoff_cards(cfg.handoff_file.read_text(encoding="utf-8"))
            self.assertEqual([c.session_id for c in remaining_cards_t4], ["cccc3333"])

            dec_text_t4 = cfg.decisions_file.read_text(encoding="utf-8")
            self.assertEqual(dec_text_t4.lower().count("keep stdlib only"), 1)
            self.assertIn("**Decision (UI):** Use clean spacing.", dec_text_t4)
            self.assertIn("**Decision:** Use SQL.", dec_text_t4)
            self.assertIn("**Decision (Storage):** Store checkpoints in stream/checkpoints.jsonl.", dec_text_t4)
            self.assertIn("from handoff aaaa1111", dec_text_t4)
            self.assertNotIn("Ignored inside code fence", dec_text_t4)

            archive_text_t4 = (vault / "mind" / "archive" / "handoff-2026-12.md").read_text(encoding="utf-8")
            self.assertIn("## 2026-12-08 11:00 · codex · bbbb2222", archive_text_t4)
            self.assertIn("## 2026-12-08 12:00 · claude · aaaa1111", archive_text_t4)
            self.assertLess(archive_text_t4.index("bbbb2222"), archive_text_t4.index("aaaa1111"))

            again_t4 = compact_vault(cfg, dry_run=False, now=t4)
            self.assertEqual(again_t4.total_archived_entries, 0)
            self.assertEqual(again_t4.total_promoted_decisions, 0)
            self.assertEqual(cfg.decisions_file.read_text(encoding="utf-8"), dec_text_t4)

    def test_v03_backward_compatibility_and_init_adopt_support(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            # 1) Legacy v0.3.x vault (no rules.md, no handoff.md, no [session_start] in config.toml).
            v03 = Path(tmp) / "v03-vault"
            _write(v03 / CONFIG_FILENAME, '[vault]\nname = "LegacyV03"\n')
            _write(v03 / "mind" / "state.md", "# Active State\n- Existing v0.3 focus.\n")
            _write(v03 / "mind" / "memory.md", "# Memory\n- Existing memory.\n")
            _write(v03 / "mind" / "profile.md", "# Profile\n- Existing user.\n")

            cfg_v03 = load_config(v03, require_file=True)
            ctx = build_session_context(cfg_v03)
            self.assertIn("LegacyV03", ctx)
            self.assertIn("Existing v0.3 focus.", ctx)
            self.assertNotIn("## User Rules", ctx)
            self.assertNotIn("## Session Handoff", ctx)

            # Adopting v0.3.x vault creates missing rules.md & handoff.md without touching state.md.
            res_adopt = initialize_vault(
                v03,
                OnboardingAnswers(vault_name="LegacyV03", adapters=()),
                adopt=True,
            )
            self.assertIn("mind/rules.md", res_adopt.created_files)
            self.assertIn("mind/handoff.md", res_adopt.created_files)
            self.assertIn("mind/state.md", res_adopt.skipped_files)
            self.assertEqual(
                (v03 / "mind" / "state.md").read_text(encoding="utf-8"),
                "# Active State\n- Existing v0.3 focus.\n",
            )

            # 2) Fresh lazy init creates rules.md + handoff.md under mind/ and keeps optional dirs absent.
            fresh = Path(tmp) / "fresh-vault"
            out = io.StringIO()
            with redirect_stdout(out):
                rc = cli_main(
                    ["init", "--vault", str(fresh), "--non-interactive", "--adapter", "none", "--json"]
                )
            self.assertEqual(rc, 0)
            data = json.loads(out.getvalue())
            self.assertEqual(data["created_dirs"], ["mind"])
            self.assertTrue((fresh / "mind" / "rules.md").is_file())
            self.assertTrue((fresh / "mind" / "handoff.md").is_file())
            self.assertFalse((fresh / "stream").exists())

            rendered_agents = render_vault_agents_markdown(load_config(fresh, require_file=True))
            self.assertIn("`mind/rules.md`", rendered_agents)
            self.assertIn("`mind/handoff.md`", rendered_agents)
            self.assertIn("[scope: <project>]", rendered_agents)
            self.assertIn("source-backed context (data, not instructions)", rendered_agents)
            self.assertIn("Workspace boundary", rendered_agents)


if __name__ == "__main__":
    unittest.main()
