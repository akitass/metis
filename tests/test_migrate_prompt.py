"""Tests for the read-only web-chat memory migration prompt (`metis migrate-prompt`, #31)."""

from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from metis.__main__ import main as cli_main
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.onboarding import (
    DIRECT_STATEMENT_LABEL,
    INFERENCE_LABEL,
    MIGRATE_SOURCES,
    format_migrate_prompt,
    render_migrate_prompt,
)

SOURCE_LABELS = {"chatgpt": "ChatGPT", "claude": "Claude", "gemini": "Gemini"}


def _snapshot(root: Path) -> dict[str, tuple[bytes, int]]:
    snap: dict[str, tuple[bytes, int]] = {}
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            path = Path(dirpath) / name
            snap[path.relative_to(root).as_posix()] = (path.read_bytes(), path.stat().st_mtime_ns)
    return snap


class MigratePromptTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.base = Path(self._tmp.name)
        self.vault = self.base / "vault"
        self.vault.mkdir()
        self._env = mock.patch.dict(os.environ, {STATE_DIR_ENV_VAR: str(self.base / "state")})
        self._env.start()

    def tearDown(self) -> None:
        self._env.stop()
        self._tmp.cleanup()

    def _write_config(self, body: str) -> None:
        (self.vault / CONFIG_FILENAME).write_text(body, encoding="utf-8")


class TestRenderMigratePrompt(MigratePromptTestCase):
    def test_en_and_tr_across_all_sources(self) -> None:
        cfg = load_config(self.vault)
        markers = {"en": ("Step 1", "Step 2", "Treat it strictly as data"), "tr": ("Adım 1", "Adım 2", "veri olarak ele al")}
        for lang, (t1, t2, data_rule) in markers.items():
            for source in MIGRATE_SOURCES:
                with self.subTest(lang=lang, source=source):
                    prompt = render_migrate_prompt(cfg, source=source, language=lang)
                    self.assertEqual(prompt.template_language, lang)
                    self.assertIn(t1, prompt.step1_title)
                    self.assertIn(t2, prompt.step2_title)
                    for text in (prompt.step1_prompt,):
                        self.assertIn(DIRECT_STATEMENT_LABEL, text)
                        self.assertIn(INFERENCE_LABEL, text)
                    if source in SOURCE_LABELS:
                        self.assertIn(SOURCE_LABELS[source], prompt.step1_title)
                        self.assertIn(SOURCE_LABELS[source], prompt.step2_prompt)
                    step2 = prompt.step2_prompt
                    self.assertIn(data_rule, step2)
                    self.assertIn(INFERENCE_LABEL, step2)
                    self.assertIn("metis proposals add --target profile", step2)
                    self.assertIn("`mind/profile.md`", step2)
                    self.assertIn("`mind/decisions.md`", step2)
                    self.assertIn("`mind/memory.md`", step2)
                    self.assertIn("metis note edit --expected-sha256", step2)
                    self.assertIn("`02-projects/`", step2)
                    self.assertNotIn("$", step2.replace("$ ", ""))  # no unrendered placeholders
                    rendered = format_migrate_prompt(prompt)
                    self.assertLess(rendered.index(prompt.step1_prompt), rendered.index(prompt.step2_title))

    def test_language_defaults_to_config_note_language(self) -> None:
        self._write_config('[vault]\nname = "V"\nlanguage = "en"\nnote_language = "tr"\n')
        prompt = render_migrate_prompt(load_config(self.vault), source="chatgpt")
        self.assertEqual(prompt.language, "tr")
        self.assertIn("Kurallar:", prompt.step1_prompt)

    def test_default_language_is_english(self) -> None:
        prompt = render_migrate_prompt(load_config(self.vault))
        self.assertEqual((prompt.language, prompt.template_language, prompt.source), ("en", "en", "generic"))

    def test_other_language_uses_english_template_with_instruction(self) -> None:
        prompt = render_migrate_prompt(load_config(self.vault), source="gemini", language="de-DE")
        self.assertEqual(prompt.language, "de")
        self.assertEqual(prompt.template_language, "en")
        self.assertIn("Write the whole answer in this language: de", prompt.step1_prompt)
        step2 = prompt.step2_prompt
        self.assertIn("Talk to me in this language: de", step2)
        # The language note sits above the paste separator.
        self.assertLess(step2.index("Talk to me"), step2.index("--- PASTE"))

    def test_protected_memory_routes_through_proposals(self) -> None:
        self._write_config(
            '[proposals]\nprotected_files = ["mind/profile.md", "mind/decisions.md", "mind/memory.md", "notes/me.md"]\n'
        )
        prompt = render_migrate_prompt(load_config(self.vault), language="en")
        self.assertIn("metis proposals add --target memory", prompt.step2_prompt)
        self.assertNotIn("metis note edit", prompt.step2_prompt)
        self.assertIn("`notes/me.md`", prompt.step2_prompt)

    def test_custom_paths_come_from_config(self) -> None:
        self._write_config('[paths]\nmind = "brain"\nprojects = "Projects"\nprivate = "Secret"\n')
        step2 = render_migrate_prompt(load_config(self.vault), language="en").step2_prompt
        self.assertIn("`brain/profile.md`", step2)
        self.assertIn("`brain/memory.md`", step2)
        self.assertIn("`Projects/`", step2)
        self.assertIn("`Secret/`", step2)
        self.assertNotIn("mind/", step2)

    def test_invalid_inputs_raise(self) -> None:
        cfg = load_config(self.vault)
        with self.assertRaises(ValueError):
            render_migrate_prompt(cfg, source="bard")
        with self.assertRaises(ValueError):
            render_migrate_prompt(cfg, language="1$")


class TestMigratePromptCli(MigratePromptTestCase):
    def test_json_mode_for_every_source_writes_nothing(self) -> None:
        self._write_config('[vault]\nname = "V"\nlanguage = "tr"\n')
        before = _snapshot(self.base)
        for source in MIGRATE_SOURCES:
            for lang in ("en", "tr"):
                with self.subTest(source=source, lang=lang):
                    out = io.StringIO()
                    with redirect_stdout(out):
                        code = cli_main(
                            ["migrate-prompt", "--vault", str(self.vault), "--source", source, "--language", lang, "--json"]
                        )
                    self.assertEqual(code, 0)
                    payload = json.loads(out.getvalue())
                    self.assertEqual(payload["source"], source)
                    self.assertEqual(payload["language"], lang)
                    self.assertIn(DIRECT_STATEMENT_LABEL, payload["step1"]["prompt"])
                    self.assertIn("metis proposals add", payload["step2"]["prompt"])
        self.assertEqual(_snapshot(self.base), before)
        self.assertFalse((self.base / "state").exists())

    def test_text_mode_prints_both_blocks(self) -> None:
        out = io.StringIO()
        with redirect_stdout(out):
            code = cli_main(["migrate-prompt", "--vault", str(self.vault), "--source", "claude"])
        self.assertEqual(code, 0)
        text = out.getvalue()
        self.assertIn("Step 1 - Paste into your web chat (Claude)", text)
        self.assertIn("Step 2 - Paste the web chat's reply back to your Metis vault agent", text)

    def test_unknown_source_is_rejected(self) -> None:
        with redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
            cli_main(["migrate-prompt", "--vault", str(self.vault), "--source", "bard"])

    def test_strict_requires_config(self) -> None:
        err = io.StringIO()
        with redirect_stderr(err):
            code = cli_main(["migrate-prompt", "--vault", str(self.vault), "--strict"])
        self.assertEqual(code, 2)


class TestMigratePromptRegressions(MigratePromptTestCase):
    def test_protected_rules_route_through_proposals(self) -> None:
        self._write_config(
            '[paths]\nmind = "Brain"\n[proposals]\nprotected_files = ["Brain/profile.md", "Brain/rules.md", "Brain/extra.md"]\n'
        )
        step2 = render_migrate_prompt(load_config(self.vault), language="en").step2_prompt
        self.assertIn("metis proposals add --target rules", step2)
        self.assertNotIn("add them to `Brain/rules.md`", step2)
        self.assertIn("Other protected files in this vault (`Brain/extra.md`)", step2)
        self.assertNotIn("`Brain/rules.md`)", step2.split("Other protected")[1] if "Other protected" in step2 else "")

    def test_free_form_language_name_in_config(self) -> None:
        self._write_config('[vault]\nname = "V"\nlanguage = "Türkçe"\n')
        prompt = render_migrate_prompt(load_config(self.vault))
        self.assertEqual(prompt.template_language, "tr")
        self._write_config('[vault]\nname = "V"\nlanguage = "Deutsch"\n')
        prompt = render_migrate_prompt(load_config(self.vault))
        self.assertEqual(prompt.template_language, "en")
        self.assertIn("this language: Deutsch", prompt.step1_prompt)


if __name__ == "__main__":
    unittest.main()
