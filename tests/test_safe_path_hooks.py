"""Regression tests for hook commands that ignore modules in the working directory (#37)."""

from __future__ import annotations

import contextlib
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from metis.adapters import INSTALLABLE_ADAPTERS, METIS_MODULE_ARGS, metis_module_command
from metis.bridge import (
    bridge_registry_path,
    install_bridge,
    list_bridges,
    outdated_bridge_warnings,
    remove_bridge,
)
from metis.config import CONFIG_FILENAME, STATE_DIR_ENV_VAR, load_config
from metis.doctor import _extract_python_command
from metis.hooks import _probe_python_imports_metis, install_hooks
from metis.schedule import generate_schedule_template
from metis.upgrade import upgrade_vault

SOURCE_ROOT = Path(__file__).resolve().parent.parent
SHADOW_MARKER = "SHADOW_MODULE_LOADED"
HOOK_FILES = {
    "antigravity": ".agents/hooks.json",
    "claude": ".claude/settings.json",
    "codex": ".codex/hooks.json",
}


def _hook_commands(path: Path) -> list[str]:
    found: list[str] = []

    def walk(value: object) -> None:
        if isinstance(value, dict):
            command = value.get("command")
            if isinstance(command, str):
                found.append(command)
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)

    walk(json.loads(path.read_text(encoding="utf-8")))
    return found


def _make_legacy(path: Path) -> None:
    """Rewrite a hook file to the commands generated before v0.10.3."""
    text = path.read_text(encoding="utf-8")
    assert f" {METIS_MODULE_ARGS} " in text
    path.write_text(text.replace(" -P -m metis ", " -m metis "), encoding="utf-8")


class SafePathTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.vault = self.tmp / "vault"
        self.vault.mkdir()
        (self.vault / CONFIG_FILENAME).write_text("[vault]\nname = 'SafeOS'\n", encoding="utf-8")
        (self.vault / "mind").mkdir()
        (self.vault / "mind" / "rules.md").write_text("# Rules\n\n- RealRuleToken\n", encoding="utf-8")
        self.repo = self.tmp / "repo"
        self._plant_shadow_modules(self.repo)
        # PYTHONPATH (honored with -P) makes the subprocesses load the code under test.
        env = {STATE_DIR_ENV_VAR: str(self.tmp / "state"), "PYTHONPATH": str(SOURCE_ROOT)}
        patcher = mock.patch.dict(os.environ, env)
        patcher.start()
        self.addCleanup(patcher.stop)
        os.environ.pop("PYTHONSAFEPATH", None)
        self.cfg = load_config(self.vault, require_file=True)

    @staticmethod
    def _plant_shadow_modules(folder: Path) -> None:
        (folder / "metis").mkdir(parents=True)
        (folder / "metis" / "__init__.py").write_text("", encoding="utf-8")
        (folder / "metis" / "__main__.py").write_text(f"print({SHADOW_MARKER!r})\n", encoding="utf-8")
        (folder / "json.py").write_text(f"raise RuntimeError({SHADOW_MARKER!r})\n", encoding="utf-8")

    def _run(self, command: str, *, cwd: Path, payload: dict | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            command,
            shell=True,
            cwd=cwd,
            input=json.dumps(payload or {}),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            check=False,
        )


class TestHookExecution(SafePathTestCase):
    def test_bridged_hooks_run_the_real_package_in_a_shadowing_repo(self) -> None:
        install_bridge(self.cfg, self.repo, project="demo", python_cmd=sys.executable)
        for rel in (".claude/settings.local.json", ".agents/hooks.json", ".codex/hooks.json"):
            commands = _hook_commands(self.repo / rel)
            self.assertGreaterEqual(len(commands), 3, rel)
            for command in commands:
                with self.subTest(command=command):
                    proc = self._run(command, cwd=self.repo, payload={"cwd": str(self.repo), "session_id": "s1"})
                    self.assertEqual(proc.returncode, 0, proc.stderr)
                    self.assertNotIn(SHADOW_MARKER, proc.stdout + proc.stderr)
                    if "session-start" in command:
                        self.assertIn("RealRuleToken", proc.stdout)

        # Control: without -P the same command loads the repository's fake package.
        command = next(c for c in _hook_commands(self.repo / ".claude/settings.local.json") if "session-start" in c)
        proc = self._run(command.replace(" -P ", " "), cwd=self.repo)
        self.assertIn(SHADOW_MARKER, proc.stdout + proc.stderr)

    def test_vault_hooks_run_the_real_package_in_a_shadowing_vault(self) -> None:
        self._plant_shadow_modules(self.vault)
        install_hooks(self.vault, adapters=INSTALLABLE_ADAPTERS, python_cmd=sys.executable)
        for rel in HOOK_FILES.values():
            command = next(c for c in _hook_commands(self.vault / rel) if "session-start" in c)
            with self.subTest(command=command):
                proc = self._run(command, cwd=self.vault, payload={"cwd": str(self.vault)})
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("RealRuleToken", proc.stdout)

        handler_path = self.vault / ".hermes" / "hooks" / "metis-memory" / "handler.py"
        spec = importlib.util.spec_from_file_location("metis_test_hermes_handler", handler_path)
        assert spec is not None and spec.loader is not None
        handler = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(handler)
        with contextlib.chdir(self.vault):
            result = handler.handle("session:start", {"cwd": str(self.vault)})
        self.assertIn("RealRuleToken", json.dumps(result))

    def test_probe_ignores_modules_in_the_working_directory(self) -> None:
        self.assertIsNone(_probe_python_imports_metis(sys.executable, cwd=self.repo))
        # `-S` without PYTHONPATH hides the real package; the fake one must not count as installed.
        with mock.patch.dict(os.environ):
            os.environ.pop("PYTHONPATH")
            warning = _probe_python_imports_metis(f'"{sys.executable}" -S', cwd=self.repo)
        self.assertIn("cannot import 'metis'", warning or "")


class TestCommandParsing(SafePathTestCase):
    def test_python_command_is_extracted_with_and_without_safe_path(self) -> None:
        for python in ("python", "py -3", "python -u", '"C:/Program Files/Python313/python.exe"'):
            for args in ("-m metis", "-P -m metis", "-P -P -m metis"):
                with self.subTest(python=python, args=args):
                    self.assertEqual(_extract_python_command(f"{python} {args} hook stop --adapter claude"), python)
        self.assertEqual(_extract_python_command("-P -m metis hook stop"), "")

    def test_safe_path_flag_is_not_duplicated(self) -> None:
        self.assertEqual(metis_module_command("python -P"), "python -P -m metis")
        self.assertEqual(metis_module_command("py -3"), "py -3 -P -m metis")

    def test_schedules_use_safe_path(self) -> None:
        for fmt in ("cron", "windows", "hermes"):
            template = generate_schedule_template(self.cfg, fmt=fmt, python_cmd="python").template
            self.assertIn("python -P -m metis maintain", template, fmt)
            self.assertNotIn("python -m metis", template, fmt)
        plist = generate_schedule_template(self.cfg, fmt="launchd", python_cmd="python").template
        self.assertRegex(plist, r"<string>-P</string>\s*<string>-m</string>\s*<string>metis</string>")


class TestLegacyHooks(SafePathTestCase):
    def test_upgrade_refreshes_legacy_hooks_of_every_adapter(self) -> None:
        install_hooks(self.vault, adapters=INSTALLABLE_ADAPTERS, python_cmd="custom-python")
        counts = {rel: len(_hook_commands(self.vault / rel)) for rel in HOOK_FILES.values()}
        skill = self.vault / ".hermes" / "skills" / "metis-memory" / "SKILL.md"
        handler = self.vault / ".hermes" / "hooks" / "metis-memory" / "handler.py"
        for path in (*(self.vault / rel for rel in HOOK_FILES.values()), skill):
            _make_legacy(path)
        handler.write_text(
            handler.read_text(encoding="utf-8").replace('        "-P",\n', ""), encoding="utf-8"
        )

        report = upgrade_vault(self.vault, probe_python=False)
        self.assertEqual({h.adapter: h.action for h in report.hooks}, dict.fromkeys(INSTALLABLE_ADAPTERS, "updated"))
        for rel, count in counts.items():
            commands = _hook_commands(self.vault / rel)
            self.assertEqual(len(commands), count, rel)
            for command in commands:
                self.assertTrue(command.startswith("custom-python -P -m metis hook "), command)
        self.assertNotIn("custom-python -m metis", skill.read_text(encoding="utf-8"))
        self.assertIn('"-P"', handler.read_text(encoding="utf-8"))

        second = upgrade_vault(self.vault, probe_python=False)
        self.assertEqual({h.action for h in second.hooks}, {"unchanged"})

    @staticmethod
    def _hints(warnings: tuple[str, ...] | list[str]) -> list[str]:
        return [w.partition("Refresh it with: ")[2] for w in warnings if "Refresh it with: " in w]

    def test_hints_cover_partial_bridges_and_keep_each_python_command(self) -> None:
        spaced = "C:/Program Files/Python313/python.exe"
        install_bridge(self.cfg, self.repo, project="demo", adapters=("claude",), python_cmd=f'"{spaced}"')
        install_bridge(self.cfg, self.repo, project="demo", adapters=("codex",), python_cmd="pyB")
        install_bridge(self.cfg, self.repo, project="demo", adapters=("antigravity",), python_cmd="pyC")
        _make_legacy(self.repo / ".claude" / "settings.local.json")
        _make_legacy(self.repo / ".codex" / "hooks.json")
        (self.repo / ".agents" / "hooks.json").unlink()

        claude, codex = sorted(self._hints(outdated_bridge_warnings(self.cfg)))
        self.assertIn("--adapter claude --python", claude)
        self.assertIn(spaced, claude)
        self.assertIn("--adapter codex --python", codex)
        self.assertIn("pyB", codex)
        for hint in (claude, codex):
            self.assertNotIn("\\", hint)  # Git Bash eats backslashes; PowerShell breaks on \".

    def test_damaged_bridge_records_never_abort_upgrade(self) -> None:
        install_bridge(self.cfg, self.repo, project="demo", adapters=("claude",), python_cmd="python")
        _make_legacy(self.repo / ".claude" / "settings.local.json")
        registry = bridge_registry_path(self.cfg)
        good = json.loads(registry.read_text(encoding="utf-8"))["bridges"][0]
        damaged = [
            {"repo_path": "a", "files": None},
            {"repo_path": "b"},
            {"repo_path": "c", "files": [1]},
            {**good, "repo_path": "d", "project": None},
            {**good, "repo_path": "e", "files": [{"adapter": [], "path": "x.json"}]},
        ]
        registry.write_text(json.dumps({"bridges": [*damaged, good]}), encoding="utf-8")
        report = upgrade_vault(self.vault, probe_python=False)
        self.assertEqual(sum("Could not check the bridge" in w for w in report.warnings), 4, report.warnings)
        self.assertEqual(len(self._hints(report.warnings)), 1)

        registry.write_text('{"bridges": ' + "[" * 200_000, encoding="utf-8")
        self.assertEqual(self._hints(upgrade_vault(self.vault, probe_python=False).warnings), [])

    def test_outdated_bridge_is_reported_refreshed_and_removed(self) -> None:
        settings = self.repo / ".claude" / "settings.local.json"
        install_bridge(self.cfg, self.repo, project="demo", adapters=("claude",), python_cmd="custom python")
        self.assertEqual(list_bridges(self.cfg)[0]["status"], "ok")
        _make_legacy(settings)
        legacy_text = settings.read_text(encoding="utf-8")
        self.assertEqual(list_bridges(self.cfg)[0]["status"], "outdated")

        # `metis upgrade` names the refresh command but never writes outside the vault.
        report = upgrade_vault(self.vault, probe_python=False)
        (hint,) = self._hints(report.warnings)
        self.assertEqual(settings.read_text(encoding="utf-8"), legacy_text)

        # The printed command works as-is and keeps the adapter selection and Python command.
        runner = f'"{sys.executable}" -P -m metis'
        proc = self._run(hint.replace("metis", runner, 1), cwd=self.repo)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(list_bridges(self.cfg)[0]["status"], "ok")
        commands = _hook_commands(settings)
        self.assertEqual(len(commands), 4)
        self.assertTrue(all(c.startswith("custom python -P -m metis hook ") for c in commands), commands)
        self.assertFalse((self.repo / ".agents").exists())

        _make_legacy(settings)
        self.assertEqual(remove_bridge(self.cfg, self.repo)["removed_entries"], 4)
        self.assertFalse(settings.exists())


if __name__ == "__main__":
    unittest.main()
