"""Strictly read-only scheduler template & command generator (`metis schedule`).

Hard security invariants:
- Pure Python 3.11+ standard library only.
- NEVER invokes OS schedulers (`schtasks`, `crontab`, `launchctl`) and NEVER
  writes to disk, `~/Library/LaunchAgents/`, or `~/.hermes/`.
- Resolves every vault path dynamically from `VaultConfig` (zero hardcoding).
- Produces copy-paste-ready, syntax-valid templates for:
  - `hermes` (first-class Hermes cron prompt: `metis maintain --json` first,
    then conditional `metis distill` with proposal-only writes on protected notes)
  - `cron` (POSIX crontab entry)
  - `windows` (Windows Task Scheduler `schtasks /Create` with cmd.exe-safe quoting)
  - `launchd` (macOS LaunchAgent `.plist` XML with out-of-vault log paths)
"""

from __future__ import annotations

import hashlib
import re
import shlex
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from xml.sax.saxutils import escape as xml_escape

from metis._io import rel_posix
from metis.adapters import METIS_MODULE_ARGS, format_python_command_for_shell
from metis.config import ConfigError, VaultConfig
from metis.distill import is_protected_distill_target

VALID_SCHEDULE_FORMATS: tuple[str, ...] = ("hermes", "cron", "windows", "launchd")
DEFAULT_SCHEDULE_TIME = "03:00"
_TIME_RE = re.compile(r"^(\d{2}):(\d{2})$")
_SLUG_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_SCHTASKS_TR_MAX_LEN = 261
_CMD_META_CHARS = frozenset("^&|<>")


@dataclass(frozen=True)
class ScheduleTemplate:
    """Strictly read-only rendered scheduler template and copy-paste instructions."""

    format: str
    time: str
    cron_expression: str
    vault_root: str
    python_cmd: str
    job_name: str
    command: str
    template: str
    instructions: tuple[str, ...] = ()
    warnings: tuple[str, ...] = field(default_factory=tuple)
    read_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": self.format,
            "time": self.time,
            "cron_expression": self.cron_expression,
            "vault_root": self.vault_root,
            "python_cmd": self.python_cmd,
            "job_name": self.job_name,
            "command": self.command,
            "template": self.template,
            "instructions": list(self.instructions),
            "warnings": list(self.warnings),
            "read_only": self.read_only,
        }


def parse_schedule_time(time_str: str) -> tuple[int, int]:
    """Parse and validate `HH:MM` (24-hour clock) into `(hour, minute)`."""
    if not isinstance(time_str, str):
        raise ValueError(f"Invalid schedule time: {time_str!r}. Expected HH:MM (00:00-23:59).")
    match = _TIME_RE.match(time_str.strip())
    if not match:
        raise ValueError(f"Invalid schedule time: {time_str!r}. Expected HH:MM (00:00-23:59).")
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        raise ValueError(f"Invalid schedule time: {time_str!r}. Hour must be 00-23 and minute 00-59.")
    return hour, minute


def _validate_no_control_chars(value: str, *, label: str) -> None:
    if any(ord(ch) < 0x20 or ord(ch) == 0x7F for ch in value):
        raise ValueError(f"{label} must not contain control characters.")


def _sanitize_markdown_inline(value: str) -> str:
    """Sanitize display text so it cannot break quotes or Markdown code fences."""
    cleaned = re.sub(r"[\r\n\t]+", " ", value).strip()
    cleaned = cleaned.replace("```", "'''").replace('"', "'")
    return cleaned or "Vault"


def _make_job_slug(vault_name: str, vault_root: Path) -> str:
    raw = vault_name.strip() or vault_root.name or "vault"
    base = _SLUG_RE.sub("-", raw).strip("-").lower()[:22] or "vault"
    digest = hashlib.sha256(str(vault_root.resolve()).encode("utf-8")).hexdigest()[:8]
    return f"{base}-{digest}"


def _split_python_argv(python_cmd: str | None, *, posix_target: bool = True) -> list[str]:
    """Split a Python command into safe argv tokens for POSIX/launchd templates."""
    formatted = format_python_command_for_shell(python_cmd)
    _validate_no_control_chars(formatted, label="Python command")

    # Single fully double-quoted executable path (e.g. `"/Users/Jane Doe/bin/python"`).
    if len(formatted) >= 2 and formatted[0] == '"' and formatted[-1] == '"' and '"' not in formatted[1:-1]:
        return [formatted[1:-1]]

    try:
        if Path(formatted).is_file() or shutil.which(formatted):
            return [formatted]
    except (OSError, ValueError):
        pass

    try:
        parts = shlex.split(formatted, posix=posix_target)
    except ValueError as exc:
        raise ValueError(f"Could not parse Python command {python_cmd!r}: {exc}") from exc
    if not parts:
        raise ValueError("Python command must not be empty.")
    return parts


def _quote_posix_arg(value: str) -> str:
    return shlex.quote(value)


def _quote_windows_arg(value: str) -> str:
    """Wrap a Windows argument in double quotes using Win32 `CommandLineToArgvW` rules."""
    escaped = re.sub(r'(\\*)"', lambda m: m.group(1) * 2 + r'\"', value)
    escaped = re.sub(r'(\\+)$', lambda m: m.group(1) * 2, escaped)
    return f'"{escaped}"'


def _format_schtasks_tr_arg(tr_inner: str) -> str:
    """Format `/TR "..."` so `cmd.exe` passes `tr_inner` verbatim to `schtasks.exe`.

    1. Apply Win32 `CommandLineToArgvW` escaping for inner quotes and trailing backslashes.
    2. Track `cmd.exe` quote parity across the `/TR "..."` argument (`cmd.exe` flips quote
       state on every `"` regardless of preceding `\\`) and caret-escape `^`, `&`, `|`,
       `<`, `>` whenever `cmd.exe` is in its unquoted state.
    """
    argv_escaped = re.sub(r'(\\*)"', lambda m: m.group(1) * 2 + r'\"', tr_inner)
    argv_escaped = re.sub(r'(\\+)$', lambda m: m.group(1) * 2, argv_escaped)

    out: list[str] = ['"']
    in_cmd_quotes = True
    for ch in argv_escaped:
        if ch == '"':
            in_cmd_quotes = not in_cmd_quotes
            out.append(ch)
        elif not in_cmd_quotes and ch in _CMD_META_CHARS:
            out.append("^" + ch)
        else:
            out.append(ch)
    out.append('"')
    return "".join(out)


def _build_hermes_schedule(
    config: VaultConfig,
    *,
    hour: int,
    minute: int,
    python_cmd: str | None,
) -> ScheduleTemplate:
    vault_root = config.vault_root.resolve()
    vault_str = str(vault_root)
    _validate_no_control_chars(vault_str, label="Vault path")

    py_argv = _split_python_argv(python_cmd, posix_target=True)
    py_posix = " ".join(_quote_posix_arg(tok) for tok in py_argv)
    vault_posix = _quote_posix_arg(vault_str)

    slug = _make_job_slug(config.vault_name, vault_root)
    job_name = f"metis-maintain-{slug}"
    safe_vault_name = _sanitize_markdown_inline(config.vault_name)
    time_str = f"{hour:02d}:{minute:02d}"
    cron_expr = f"{minute} {hour} * * *"

    maintain_cmd = f"{py_posix} {METIS_MODULE_ARGS} maintain --vault {vault_posix} --json"
    distill_prepare_cmd = f"{py_posix} {METIS_MODULE_ARGS} distill prepare --vault {vault_posix}"
    distill_done_cmd = f"{py_posix} {METIS_MODULE_ARGS} distill mark-done --vault {vault_posix}"
    note_cmd = f"{py_posix} {METIS_MODULE_ARGS} note read|create|edit --vault {vault_posix}"
    proposals_list_cmd = f"{py_posix} {METIS_MODULE_ARGS} proposals list --vault {vault_posix}"

    inbox_rel = rel_posix(config.inbox_dir, vault_root)
    stream_rel = rel_posix(config.stream_dir, vault_root)
    wiki_rel = rel_posix(config.wiki_dir, vault_root)
    wiki_index_rel = (
        rel_posix(config.wiki_index_file, vault_root)
        if config.wiki_index_file is not None
        else ""
    )
    memory_rel = rel_posix(config.memory_file, vault_root)
    state_rel = rel_posix(config.state_file, vault_root)
    profile_rel = rel_posix(config.profile_file, vault_root)
    decisions_rel = rel_posix(config.decisions_file, vault_root)
    proposals_rel = rel_posix(config.proposals_file, vault_root)

    direct_targets = [
        f"`{wiki_rel}/` (+ `{wiki_index_rel}`)" if wiki_index_rel else f"`{wiki_rel}/`"
    ]
    if not is_protected_distill_target(config, config.memory_file):
        direct_targets.append(f"`{memory_rel}`")
    if not is_protected_distill_target(config, config.state_file):
        direct_targets.append(f"`{state_rel}`")
    if len(direct_targets) == 1:
        direct_targets_desc = direct_targets[0]
    elif len(direct_targets) == 2:
        direct_targets_desc = f"{direct_targets[0]} and {direct_targets[1]}"
    else:
        direct_targets_desc = f"{', '.join(direct_targets[:-1])}, and {direct_targets[-1]}"

    protected_rels = config.protected_files
    is_default_protected = protected_rels == (profile_rel, decisions_rel)
    target_placeholder = "profile|decisions" if is_default_protected else "<target>"
    distill_propose_cmd = (
        f'{py_posix} {METIS_MODULE_ARGS} distill propose --vault {vault_posix} '
        f'--target {target_placeholder} --summary "<concise summary>" --rationale "<reason>"'
    )

    if protected_rels:
        quoted_protected = [f"`{p}`" for p in protected_rels]
        if len(quoted_protected) == 1:
            protected_desc = quoted_protected[0]
        elif len(quoted_protected) == 2:
            protected_desc = f"{quoted_protected[0]} or {quoted_protected[1]}"
        else:
            protected_desc = f"{', '.join(quoted_protected[:-1])}, or {quoted_protected[-1]}"
        write_boundary_lines = [
            f"   - HARD WRITE BOUNDARY: NEVER edit {protected_desc} directly. "
            f"Queue any proposed updates into `{proposals_rel}` for human approval via:",
            f"     {distill_propose_cmd}",
        ]
    else:
        write_boundary_lines = [
            f"   - WRITE BOUNDARY: No `protected_files` are configured; "
            f"queue uncertain updates into `{proposals_rel}` if needed.",
        ]

    private_rels = [rel_posix(p, vault_root) for p in config.private_paths]
    private_paths_desc = ", ".join(f"`{p}/`" for p in private_rels)
    vis_values_desc = ", ".join(f"`visibility: {v}`" for v in config.privacy.private_visibility_values)

    prompt = "\n".join(
        [
            f"Run scheduled Metis maintenance for vault '{safe_vault_name}' ({vault_str}).",
            "",
            "1. Deterministic maintenance first (zero LLM cost):",
            f"   Run: {maintain_cmd}",
            "2. Inspect the JSON output (`ok`, `doctor.errors`, `summary.distill_needed`, "
            "`summary.distill_pending_inbox`, `summary.distill_pending_stream`, `summary.proposals_pending`).",
            "3. If `ok` is false, report `doctor.errors` clearly to the user and stop without modifying notes.",
            "4. If `summary.distill_needed` is false, finish immediately with a concise status summary "
            "(do not run distillation).",
            "5. ONLY if `summary.distill_needed` is true:",
            f"   - Run: {distill_prepare_cmd}",
            f"   - Synthesize pending public `{inbox_rel}/` and `{stream_rel}/` material into "
            f"{direct_targets_desc} using "
            f"`{note_cmd}` with `--expected-sha256`.",
            *write_boundary_lines,
            f"   - PRIVACY HARD BOUNDARY: NEVER read, quote, or transmit anything under {private_paths_desc} "
            f"or any note with frontmatter {vis_values_desc}.",
            f"   - Finish with: {distill_done_cmd}",
            f"   - Report what was compiled and how many proposals await user review (`{proposals_list_cmd}`).",
        ]
    )

    fence = "~~~~" if "```" in prompt else "```"
    template = "\n".join(
        [
            f"# Hermes Agent Cron Job Template — {job_name}",
            "# Read-only template: Metis NEVER modifies ~/.hermes/ automatically.",
            f"# Schedule (daily {time_str} local time): {cron_expr}",
            "",
            "## Option A — Schedule via Hermes Chat (cronjob_manage)",
            f'Send this to Hermes: "Schedule a daily cron job named \'{job_name}\' at {time_str} ({cron_expr}) with the prompt below."',
            "",
            "### Self-Contained Hermes Cron Prompt",
            f"{fence}text",
            prompt,
            fence,
            "",
            "## Option B — Zero-Token Maintenance Only (Hermes no_agent script)",
            "```bash",
            maintain_cmd,
            "```",
            "",
        ]
    )

    instructions = (
        "Metis did NOT write to ~/.hermes/ or register any cron job automatically.",
        f"Copy the prompt above into Hermes chat (`cronjob_manage`) or `hermes cron create` with schedule '{cron_expr}'.",
        f"Review queued proposals anytime with `{proposals_list_cmd}` and approve with `metis proposals approve <id>`.",
    )

    return ScheduleTemplate(
        format="hermes",
        time=time_str,
        cron_expression=cron_expr,
        vault_root=vault_str,
        python_cmd=py_posix,
        job_name=job_name,
        command=maintain_cmd,
        template=template,
        instructions=instructions,
    )


def _build_cron_schedule(
    config: VaultConfig,
    *,
    hour: int,
    minute: int,
    python_cmd: str | None,
) -> ScheduleTemplate:
    vault_root = config.vault_root.resolve()
    vault_str = str(vault_root)
    _validate_no_control_chars(vault_str, label="Vault path")

    py_argv = _split_python_argv(python_cmd, posix_target=True)
    py_posix = " ".join(_quote_posix_arg(tok) for tok in py_argv)
    slug = _make_job_slug(config.vault_name, vault_root)
    job_name = f"metis-maintain-{slug}"
    time_str = f"{hour:02d}:{minute:02d}"
    cron_expr = f"{minute} {hour} * * *"

    raw_cmd = f"{py_posix} {METIS_MODULE_ARGS} maintain --vault {_quote_posix_arg(vault_str)}"
    # POSIX crontab treats unescaped `%` as newline; escape `%` safely.
    cron_cmd = raw_cmd.replace("%", r"\%")
    cron_line = f"{cron_expr} {cron_cmd}"

    template = "\n".join(
        [
            f"# Metis deterministic vault maintenance ({_sanitize_markdown_inline(config.vault_name)}) — daily at {time_str}",
            "# Read-only template: Metis NEVER modifies your crontab automatically.",
            cron_line,
            "",
        ]
    )

    instructions = (
        "Metis did NOT modify your crontab automatically.",
        "Run `crontab -e`, paste the cron line above, save, and verify with `crontab -l`.",
    )

    return ScheduleTemplate(
        format="cron",
        time=time_str,
        cron_expression=cron_expr,
        vault_root=vault_str,
        python_cmd=py_posix,
        job_name=job_name,
        command=cron_line,
        template=template,
        instructions=instructions,
    )


def _build_windows_schedule(
    config: VaultConfig,
    *,
    hour: int,
    minute: int,
    python_cmd: str | None,
) -> ScheduleTemplate:
    vault_root = config.vault_root.resolve()
    vault_str = str(vault_root)
    _validate_no_control_chars(vault_str, label="Vault path")

    py_shell = format_python_command_for_shell(python_cmd)
    _validate_no_control_chars(py_shell, label="Python command")

    slug = _make_job_slug(config.vault_name, vault_root)
    job_name = f"MetisMaintain-{slug}"
    time_str = f"{hour:02d}:{minute:02d}"
    cron_expr = f"{minute} {hour} * * *"

    tr_inner = f"{py_shell} {METIS_MODULE_ARGS} maintain --vault {_quote_windows_arg(vault_str)}"
    tr_arg = _format_schtasks_tr_arg(tr_inner)
    create_cmd = (
        f'schtasks /Create /SC DAILY /TN "{job_name}" '
        f"/TR {tr_arg} /ST {time_str} /F"
    )
    query_cmd = f'schtasks /Query /TN "{job_name}" /V /FO LIST'
    delete_cmd = f'schtasks /Delete /TN "{job_name}" /F'

    warnings: list[str] = []
    if len(tr_inner) > _SCHTASKS_TR_MAX_LEN:
        warnings.append(
            f"Windows Task Scheduler /TR command is {len(tr_inner)} characters "
            f"(exceeds the {_SCHTASKS_TR_MAX_LEN}-character limit); consider wrapping it in a short .cmd script."
        )
    if "%" in vault_str or "%" in py_shell:
        warnings.append(
            "Path contains '%'; verify cmd.exe environment variable expansion does not alter it in Task Scheduler."
        )

    template = "\n".join(
        [
            f":: Metis deterministic vault maintenance ({_sanitize_markdown_inline(config.vault_name)}) — daily at {time_str}",
            ":: Read-only template: Metis NEVER runs schtasks automatically.",
            create_cmd,
            "",
            ":: Verify task:",
            query_cmd,
            "",
            ":: Remove task:",
            delete_cmd,
            "",
        ]
    )

    instructions = (
        "Metis did NOT run schtasks or register any Windows Scheduled Task automatically.",
        "Copy and run the `schtasks /Create ...` command above in Command Prompt (cmd.exe); in PowerShell prefix with `cmd /c` or use `--%`.",
        f"Verify with `{query_cmd}` or remove anytime with `{delete_cmd}`.",
    )

    return ScheduleTemplate(
        format="windows",
        time=time_str,
        cron_expression=cron_expr,
        vault_root=vault_str,
        python_cmd=py_shell,
        job_name=job_name,
        command=create_cmd,
        template=template,
        instructions=instructions,
        warnings=tuple(warnings),
    )


def _build_launchd_schedule(
    config: VaultConfig,
    *,
    hour: int,
    minute: int,
    python_cmd: str | None,
) -> ScheduleTemplate:
    vault_root = config.vault_root.resolve()
    vault_str = str(vault_root)
    _validate_no_control_chars(vault_str, label="Vault path")

    py_argv = _split_python_argv(python_cmd, posix_target=True)
    slug = _make_job_slug(config.vault_name, vault_root)
    label = f"dev.metis.maintain.{slug}"
    time_str = f"{hour:02d}:{minute:02d}"
    cron_expr = f"{minute} {hour} * * *"

    program_args = [*py_argv, *METIS_MODULE_ARGS.split(), "maintain", "--vault", vault_str]
    arg_lines = "\n".join(f"    <string>{xml_escape(arg)}</string>" for arg in program_args)

    warnings: list[str] = []
    log_block_lines: list[str] = []
    try:
        log_path = str(config.runtime_state_dir / "maintain.log")
        _validate_no_control_chars(log_path, label="Log path")
        log_block_lines = [
            "  <key>StandardOutPath</key>",
            f"  <string>{xml_escape(log_path)}</string>",
            "  <key>StandardErrorPath</key>",
            f"  <string>{xml_escape(log_path)}</string>",
        ]
    except ConfigError as exc:
        warnings.append(f"Skipped LaunchAgent log paths because runtime_state_dir is invalid: {exc}")

    plist_lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">',
        '<plist version="1.0">',
        "<dict>",
        "  <key>Label</key>",
        f"  <string>{xml_escape(label)}</string>",
        "  <key>ProgramArguments</key>",
        "  <array>",
        arg_lines,
        "  </array>",
        "  <key>WorkingDirectory</key>",
        f"  <string>{xml_escape(vault_str)}</string>",
        "  <key>StartCalendarInterval</key>",
        "  <dict>",
        "    <key>Hour</key>",
        f"    <integer>{hour}</integer>",
        "    <key>Minute</key>",
        f"    <integer>{minute}</integer>",
        "  </dict>",
        *log_block_lines,
        "  <key>RunAtLoad</key>",
        "  <false/>",
        "</dict>",
        "</plist>",
        "",
    ]
    plist_xml = "\n".join(plist_lines)
    plist_dest = f"~/Library/LaunchAgents/{label}.plist"
    load_cmd = f"launchctl load -w {plist_dest}"

    instructions = (
        "Metis did NOT write to ~/Library/LaunchAgents/ or run launchctl automatically.",
        f"Ensure the log directory exists (run `metis index` once) and save the plist XML above to {plist_dest}.",
        f"Enable it with `{load_cmd}` (unload anytime with `launchctl unload -w {plist_dest}`).",
    )

    return ScheduleTemplate(
        format="launchd",
        time=time_str,
        cron_expression=cron_expr,
        vault_root=vault_str,
        python_cmd=format_python_command_for_shell(python_cmd),
        job_name=label,
        command=load_cmd,
        template=plist_xml,
        instructions=instructions,
        warnings=tuple(warnings),
    )


def generate_schedule_template(
    config: VaultConfig,
    *,
    fmt: str,
    time_str: str = DEFAULT_SCHEDULE_TIME,
    python_cmd: str | None = None,
) -> ScheduleTemplate:
    """Generate a strictly read-only scheduler template for `fmt` at `time_str`."""
    normalized_fmt = fmt.strip().lower() if isinstance(fmt, str) else ""
    if normalized_fmt not in VALID_SCHEDULE_FORMATS:
        raise ValueError(
            f"Unsupported schedule format: {fmt!r}. Expected one of: {', '.join(VALID_SCHEDULE_FORMATS)}."
        )
    hour, minute = parse_schedule_time(time_str)

    if normalized_fmt == "hermes":
        return _build_hermes_schedule(config, hour=hour, minute=minute, python_cmd=python_cmd)
    if normalized_fmt == "cron":
        return _build_cron_schedule(config, hour=hour, minute=minute, python_cmd=python_cmd)
    if normalized_fmt == "windows":
        return _build_windows_schedule(config, hour=hour, minute=minute, python_cmd=python_cmd)
    return _build_launchd_schedule(config, hour=hour, minute=minute, python_cmd=python_cmd)


def format_schedule_output(schedule: ScheduleTemplate) -> str:
    """Render a `ScheduleTemplate` for human-readable terminal display."""
    lines = [
        schedule.template.rstrip("\n"),
        "",
        "Next steps (read-only output; nothing was installed):",
    ]
    for step in schedule.instructions:
        lines.append(f"  - {step}")
    if schedule.warnings:
        lines.append("")
        lines.append("Warnings:")
        for warn in schedule.warnings:
            lines.append(f"  - {warn}")
    return "\n".join(lines)
