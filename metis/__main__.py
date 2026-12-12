"""Minimal CLI entrypoint for Metis."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from metis import __version__
from metis.adapters import (
    HOOK_ADAPTERS,
    INSTALLABLE_ADAPTERS,
    resolve_install_adapters,
)
from metis.bridge import (
    BRIDGE_ADAPTERS,
    format_bridge_install,
    format_bridge_list,
    format_bridge_remove,
    install_bridge,
    list_bridges,
    remove_bridge,
    resolve_bridge_adapters,
)
from metis.checkpoints import (
    DEFAULT_BRIEF_DAYS,
    DEFAULT_HARNESS_NAME,
    _resolve_and_guard_external_input_path,
    build_brief,
    format_brief_human,
    format_checkpoint_result,
    load_checkpoint_input_file,
    read_summary_file,
    record_checkpoint,
)
from metis.compact import compact_vault, format_compact_report
from metis.config import ConfigError, DEFAULT_ASSISTANT_NAME, VaultConfig, find_vault_root, load_config
from metis.distill import (
    DistillBundle,
    ReviewPacket,
    append_proposal,
    collect_distill_bundle,
    collect_review_packet,
    mark_distilled,
    record_prepared_packet,
    render_distill_prompt,
    render_review_packet,
)
from metis.doctor import format_doctor_report, run_doctor
from metis.hooks import (
    DEFAULT_PRE_INVOCATION_LIMIT,
    handle_pre_compact,
    handle_pre_invocation,
    handle_session_start,
    handle_stop,
    install_hooks,
    setup_vault_hooks,
)
from metis.learn import (
    add_learning,
    dismiss_learning,
    format_learning_action,
    format_learnings_list,
    list_learnings,
)
from metis.lint import format_lint_report, run_lint
from metis.maintain import format_maintain_report, run_maintain
from metis.onboarding import (
    MIGRATE_SOURCES,
    OnboardingAnswers,
    collect_interactive_answers,
    format_init_result,
    format_migrate_prompt,
    initialize_vault,
    render_migrate_prompt,
)
from metis.proposals import (
    VALID_PROPOSAL_STATUSES,
    approve_proposal,
    format_proposal_action,
    format_proposals_list,
    list_proposals,
    reject_proposal,
)
from metis.schedule import (
    DEFAULT_SCHEDULE_TIME,
    VALID_SCHEDULE_FORMATS,
    format_schedule_output,
    generate_schedule_template,
)
from metis.search import format_search_response, index_vault, retrieve
from metis.tasks import (
    VALID_COMPLETION_CONTRACTS,
    VALID_TASK_STATUSES,
    VALID_TASK_VISIBILITIES,
    _UNSET as _TASK_UNSET,
    create_task,
    format_task_human,
    format_tasks_list_human,
    get_task,
    list_tasks,
    update_task,
)
from metis.verify import format_verify_report, run_verify
from metis.upgrade import format_upgrade_report, upgrade_vault
from metis.writer import create_note, edit_note, read_note


def _resolve_vault_arg(vault_arg: str | None) -> Path:
    if vault_arg:
        return Path(vault_arg).expanduser().resolve()
    discovered = find_vault_root()
    if discovered is not None:
        return discovered
    return Path.cwd().resolve()


def _cmd_config(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    payload = {
        "vault_root": str(cfg.vault_root),
        "config_path": str(cfg.config_path),
        "config_exists": cfg.config_path.is_file(),
        "vault_name": cfg.vault_name,
        "language": cfg.language,
        "note_language": cfg.effective_note_language,
        "assistant_name": cfg.assistant_name,
        "paths": {
            "mind": str(cfg.mind_dir),
            "stream": str(cfg.stream_dir),
            "wiki": str(cfg.wiki_dir),
            "tasks": str(cfg.tasks_dir),
            "inbox": str(cfg.inbox_dir),
            "projects": str(cfg.projects_dir),
            "areas": str(cfg.areas_dir),
            "archive": str(cfg.archive_dir),
            "private": str(cfg.private_dir),
        },
        "protected_files": list(cfg.protected_files),
        "compact": cfg.compact.to_dict(),
        "compact_archive_dir": str(cfg.compact_archive_dir),
        "verify": {"stale_days": cfg.verify.stale_days},
        "hooks": {
            "stream_trace": cfg.hooks.stream_trace,
            "require_checkpoint_on_edit": cfg.hooks.require_checkpoint_on_edit,
        },
        "runtime_state_dir": str(cfg.runtime_state_dir),
        "search_db_path": str(cfg.search_db_path),
    }
    _print_json_safe(payload)
    return 0


def _cmd_lint(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    report = run_lint(cfg)
    if args.json:
        _print_json_safe(report.to_dict())
    else:
        _print_text_safe(format_lint_report(report))

    if report.has_issues:
        return 1
    if args.fail_on_pending and report.has_pending:
        return 1
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    report = run_doctor(cfg, probe_python=not args.no_python_probe)
    if args.json:
        _print_json_safe(report.to_dict())
    else:
        _print_text_safe(format_doctor_report(report))

    if report.has_issues:
        return 1
    if args.fail_on_pending and report.has_pending:
        return 1
    return 0


def _cmd_index(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    stats = index_vault(cfg, force_rebuild=args.rebuild)
    if args.json:
        print(json.dumps(stats.to_dict(), indent=2, ensure_ascii=False))
    else:
        print(
            f"Indexed {stats.total_indexed} notes "
            f"(+{stats.added} added, ~{stats.updated} updated, "
            f"-{stats.removed} removed, ={stats.unchanged} unchanged)\n"
            f"DB: {stats.db_path}"
        )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    report = run_verify(cfg, stale_days=args.stale_days)
    if args.json:
        _print_json_safe(report.to_dict())
    else:
        _print_text_safe(format_verify_report(report))
    return 1 if report.has_issues else 0


def _cmd_search(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    query = " ".join(args.query).strip()
    response = retrieve(
        cfg,
        query,
        also=tuple(args.also or ()),
        mode=args.mode,
        max_tokens=args.max_tokens,
        limit=args.limit,
        auto_sync=not args.no_sync,
        include_rejected=bool(args.include_rejected),
    )
    if args.json:
        _print_json_safe(response.to_dict())
    else:
        _print_text_safe(format_search_response(response))
    return 0


def _read_stdin_json() -> dict[str, object]:
    if sys.stdin is None:
        return {}
    try:
        isatty_fn = getattr(sys.stdin, "isatty", None)
        if callable(isatty_fn) and isatty_fn():
            return {}
        raw_buffer = getattr(sys.stdin, "buffer", None)
        if raw_buffer is not None:
            raw = raw_buffer.read().decode("utf-8", errors="replace").lstrip("\ufeff").strip()
        else:
            raw = sys.stdin.read().lstrip("\ufeff").strip()
    except (OSError, UnicodeDecodeError, ValueError):
        return {}
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, ValueError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _configure_hook_stdio() -> None:
    """Reconfigure stdin/stdout/stderr to UTF-8 with replace fallback when supported."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if callable(reconfigure):
            try:
                reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _emit_hook_warning(exc: Exception) -> None:
    try:
        print(f"metis hook warning: {exc}", file=sys.stderr)
    except Exception:
        pass


def _emit_hook_json(output: dict[str, object]) -> None:
    # Pure-ASCII JSON prevents UnicodeEncodeError on cp1252/cp1254/LC_ALL=C stdout;
    # harness JSON parsers decode \uXXXX escapes back to full UTF-8 natively.
    print(json.dumps(output, ensure_ascii=True))


def _cmd_hook_session_start(args: argparse.Namespace) -> int:
    _configure_hook_stdio()
    try:
        payload = _read_stdin_json()
        output = handle_session_start(
            payload,
            adapter=args.adapter,
            explicit_vault=args.vault,
            max_tokens=args.max_tokens,
            project=args.project,
            bridged=args.bridged,
        )
    except Exception as exc:  # Fail open so hooks never block agent startup.
        _emit_hook_warning(exc)
        output = {}
    _emit_hook_json(output)
    return 0


def _cmd_hook_pre_invocation(args: argparse.Namespace) -> int:
    _configure_hook_stdio()
    try:
        payload = _read_stdin_json()
        output = handle_pre_invocation(
            payload,
            adapter=args.adapter,
            explicit_vault=args.vault,
            max_tokens=args.max_tokens,
            limit=args.limit,
            auto_sync=not args.no_sync,
            project=args.project,
            bridged=args.bridged,
        )
    except Exception as exc:  # Fail open so hooks never block agent execution.
        _emit_hook_warning(exc)
        output = {}
    _emit_hook_json(output)
    return 0


def _cmd_hook_stop(args: argparse.Namespace) -> int:
    _configure_hook_stdio()
    try:
        payload = _read_stdin_json()
        output = handle_stop(
            payload,
            adapter=args.adapter,
            explicit_vault=args.vault,
            project=args.project,
            bridged=args.bridged,
        )
    except Exception as exc:  # Fail open so hooks never trap or block agent stop.
        _emit_hook_warning(exc)
        output = {}
    _emit_hook_json(output)
    return 0


def _cmd_hook_pre_compact(args: argparse.Namespace) -> int:
    _configure_hook_stdio()
    try:
        payload = _read_stdin_json()
        output = handle_pre_compact(
            payload,
            adapter=args.adapter,
            explicit_vault=args.vault,
            project=args.project,
            bridged=args.bridged,
        )
    except Exception as exc:  # Fail open so hooks never block context compaction.
        _emit_hook_warning(exc)
        output = {}
    if isinstance(output, str):
        # Plain-text contract (Claude Code `PreCompact`): stdout feeds the compaction summary.
        if output.strip():
            try:
                print(output)
            except Exception:
                pass
        return 0
    _emit_hook_json(output)
    return 0


def _cmd_hook_install(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    adapters = resolve_install_adapters(args.adapters)
    written = install_hooks(
        vault_root,
        adapters=adapters,
        python_cmd=args.python,
    )
    if args.json:
        print(json.dumps({"installed": [str(p) for p in written]}, indent=2, ensure_ascii=False))
    else:
        for path in written:
            print(f"Installed hook config: {path}")
    return 0


def _cmd_bridge_install(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=True)
    result = install_bridge(
        cfg,
        args.repo_path,
        project=args.project,
        adapters=resolve_bridge_adapters(args.adapters),
        python_cmd=args.python,
    )
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        _print_text_safe(format_bridge_install(result))
        for warn in result.get("warnings", []):
            print(f"warning: {warn}", file=sys.stderr)
    return 0


def _cmd_bridge_list(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root)
    bridges = list_bridges(cfg)
    if args.json:
        print(json.dumps({"vault_root": str(cfg.vault_root), "bridges": bridges}, indent=2, ensure_ascii=False))
    else:
        _print_text_safe(format_bridge_list(bridges))
    return 0


def _cmd_bridge_remove(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root)
    result = remove_bridge(cfg, args.repo_path)
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        _print_text_safe(format_bridge_remove(result))
    return 0


def _cmd_setup(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    adapters = resolve_install_adapters(args.adapters)
    result = setup_vault_hooks(
        vault_root,
        adapters=adapters,
        python_cmd=args.python,
        sync_index=not args.no_index,
        require_config=args.strict,
    )
    if args.json:
        print(json.dumps(result, indent=2, ensure_ascii=False))
    else:
        print(f"Configured Metis hooks for vault: {result['vault_root']}")
        for path in result["installed"]:
            print(f"Installed hook config: {path}")
        events_map = result.get("events", {})
        if events_map:
            events_summary = ", ".join(
                f"{adapter} ({', '.join(evts)})"
                for adapter, evts in events_map.items()
            )
            print(f"Enabled events: {events_summary}")
        idx = result.get("index_stats")
        if isinstance(idx, dict):
            print(
                f"Indexed {idx['total_indexed']} notes "
                f"(+{idx['added']} added, ~{idx['updated']} updated, "
                f"-{idx['removed']} removed, ={idx['unchanged']} unchanged)\n"
                f"DB: {idx['db_path']}"
            )
        else:
            print("Index sync skipped.")
        for warn in result.get("warnings", []):
            print(f"warning: {warn}", file=sys.stderr)
    return 0


def _record_prepared_packet(cfg: VaultConfig, packet: DistillBundle | ReviewPacket) -> None:
    """Persist the packet manifest; a read-only state dir (sandbox) must not fail `prepare`."""
    try:
        record_prepared_packet(cfg, packet)
    except OSError as exc:
        print(
            f"warning: could not record the prepared packet ({exc}); 'metis distill mark-done' "
            "will not mark its sources. Re-run 'metis distill prepare' where the state directory is writable.",
            file=sys.stderr,
        )


def _cmd_distill_prepare(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    if getattr(args, "review", False):
        packet = collect_review_packet(
            cfg,
            include_all=getattr(args, "all", False),
            max_tokens=getattr(args, "max_tokens", None),
        )
        if getattr(args, "json", False):
            _print_json_safe(packet.to_dict())
        else:
            _print_text_safe(render_review_packet(packet, cfg))
        _record_prepared_packet(cfg, packet)
        return 0
    bundle = collect_distill_bundle(
        cfg,
        include_all=getattr(args, "all", False),
        max_tokens=getattr(args, "max_tokens", None),
    )
    if getattr(args, "json", False):
        _print_json_safe(bundle.to_dict())
    else:
        _print_text_safe(render_distill_prompt(bundle, cfg))
    _record_prepared_packet(cfg, bundle)
    return 0


def _cmd_distill_mark_done(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    result = mark_distilled(cfg)
    if not getattr(args, "no_index", False):
        idx_stats = index_vault(cfg)
        result["index_stats"] = idx_stats.to_dict()
    if getattr(args, "json", False):
        _print_json_safe(result)
        return 0
    if not result["marked"]:
        _print_text_safe(
            "No prepared distill packet to mark done; nothing was marked. "
            "Run 'metis distill prepare' (or 'prepare --review') first."
        )
        return 0
    lines = [
        f"Marked the prepared {result['mode']} packet as done at {result['last_distilled_at']}: "
        f"{len(result['marked_files'])} inbox/stream file(s), {result['marked_handoff_cards']} handoff card(s), "
        f"{result['marked_checkpoints']} checkpoint(s)."
    ]
    if result["changed_since_prepare"]:
        lines.append(f"  Changed since prepare, still pending: {', '.join(result['changed_since_prepare'])}")
    if result["truncated_sources"]:
        lines.append(f"  Only partly shown in the packet: {', '.join(result['truncated_sources'])}")
    _print_text_safe("\n".join(lines))
    return 0


def _cmd_distill_propose(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    quote = getattr(args, "quote", "") or ""
    target_path = append_proposal(
        cfg,
        target=args.target,
        summary=args.summary,
        rationale=args.rationale or "",
        source=args.source or "",
        quote=quote,
    )
    if getattr(args, "json", False):
        payload: dict[str, object] = {
            "proposals_file": str(target_path),
            "target": args.target,
            "summary": args.summary,
        }
        if quote.strip():
            payload["quote"] = " ".join(quote.strip().split())
        _print_json_safe(payload)
    else:
        _print_text_safe(f"Queued [{args.target}] proposal in {target_path}")
    return 0


def _cmd_proposals_list(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    items = list_proposals(cfg, status=args.status)
    if getattr(args, "json", False):
        payload = {
            "vault_root": str(cfg.vault_root),
            "proposals_file": str(cfg.proposals_file),
            "status": args.status,
            "count": len(items),
            "proposals": [item.to_dict() for item in items],
        }
        _print_json_safe(payload)
    else:
        _print_text_safe(format_proposals_list(items, status=args.status))
    return 0


def _cmd_proposals_approve(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    result = approve_proposal(cfg, args.identifier)
    if getattr(args, "json", False):
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(format_proposal_action(result))
    return 0


def _cmd_proposals_reject(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    result = reject_proposal(cfg, args.identifier, reason=args.reason)
    if getattr(args, "json", False):
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(format_proposal_action(result))
    return 0


def _cmd_learn_add(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    if args.stdin and args.candidate is not None and args.candidate != "-":
        raise ValueError("Specify either --candidate or --stdin, not both.")

    if args.stdin or args.candidate == "-":
        candidate_text = _read_note_stdin()
    elif args.candidate is not None:
        candidate_text = args.candidate
    else:
        raise ValueError("Specify --candidate or --stdin for the learning candidate.")

    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    result = add_learning(
        cfg,
        candidate=candidate_text,
        source=args.source or "",
        scope=args.scope or "",
        session=args.session or "",
    )
    if getattr(args, "json", False):
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(format_learning_action(result))
    return 0


def _cmd_learn_list(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    records = list_learnings(
        cfg,
        scope=args.scope,
        include_dismissed=bool(args.include_dismissed),
    )
    if getattr(args, "json", False):
        payload = {
            "vault_root": str(cfg.vault_root),
            "learnings_file": str(cfg.learnings_file),
            "scope": args.scope or "",
            "count": len(records),
            "learnings": [rec.to_dict() for rec in records],
        }
        _print_json_safe(payload)
    else:
        _print_text_safe(format_learnings_list(records, scope=args.scope))
    return 0


def _cmd_learn_dismiss(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    result = dismiss_learning(cfg, args.id, reason=args.reason or "")
    if getattr(args, "json", False):
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(format_learning_action(result))
    return 0


def _read_note_stdin() -> str:
    if sys.stdin is None:
        raise ValueError("Cannot read note content from stdin: stdin is unavailable.")
    raw_buffer = getattr(sys.stdin, "buffer", None)
    if raw_buffer is not None:
        try:
            raw_bytes = raw_buffer.read()
        except (OSError, ValueError) as exc:
            raise ValueError(f"Failed to read note content from stdin: {exc}") from exc
        try:
            return raw_bytes.decode("utf-8")
        except UnicodeDecodeError as exc:
            raise ValueError(f"Stdin content is not valid UTF-8: {exc}") from exc
    try:
        return sys.stdin.read()
    except OSError as exc:
        raise ValueError(f"Failed to read note content from stdin: {exc}") from exc
    except UnicodeDecodeError as exc:
        raise ValueError(f"Stdin content is not valid UTF-8: {exc}") from exc


def _print_json_safe(payload: object) -> None:
    try:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
    except UnicodeEncodeError:
        print(json.dumps(payload, indent=2, ensure_ascii=True))


def _print_text_safe(text: str, *, end: str = "\n") -> None:
    try:
        print(text, end=end)
    except UnicodeEncodeError:
        encoding = getattr(sys.stdout, "encoding", None) or "ascii"
        safe = text.encode(encoding, errors="replace").decode(encoding)
        print(safe, end=end)


def _cmd_note_read(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    result = read_note(cfg, args.path)
    if getattr(args, "json", False):
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(f"Path: {result.path}")
        _print_text_safe(f"SHA-256: {result.sha256}")
        _print_text_safe(f"Size: {result.size_bytes} bytes")
        _print_text_safe("---")
        display = result.content.replace("\r\n", "\n")
        if display:
            end = "" if display.endswith("\n") else "\n"
            _print_text_safe(display, end=end)
    return 0


def _cmd_note_create(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    content = _read_note_stdin() if args.stdin else args.content
    result = create_note(
        cfg,
        args.path,
        content,
        allow_protected=bool(args.allow_protected),
    )
    if getattr(args, "json", False):
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(
            f"Created {result.path} (sha256: {result.sha256}, {result.size_bytes} bytes)"
        )
    return 0


def _cmd_note_edit(args: argparse.Namespace) -> int:
    has_content = args.content is not None
    has_stdin = bool(args.stdin)
    has_old = args.old_text is not None
    has_new = args.new_text is not None

    if has_content and has_stdin:
        raise ValueError("Specify either --content or --stdin, not both.")
    if (has_content or has_stdin) and (has_old or has_new):
        raise ValueError("Cannot combine --content/--stdin with --old/--new.")
    if has_old != has_new:
        raise ValueError("Both --old and --new are required for targeted replacement.")
    if not (has_content or has_stdin or (has_old and has_new)):
        raise ValueError("Specify --content, --stdin, or both --old and --new.")

    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    new_content = _read_note_stdin() if has_stdin else args.content
    result = edit_note(
        cfg,
        args.path,
        expected_sha256=args.expected_sha256,
        content=new_content,
        old_text=args.old_text,
        new_text=args.new_text,
        allow_protected=bool(args.allow_protected),
    )
    if getattr(args, "json", False):
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(
            f"Updated {result.path} (sha256: {result.sha256}, "
            f"previous: {result.previous_sha256}, {result.size_bytes} bytes)"
        )
    return 0


def _cmd_compact(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    report = compact_vault(cfg, dry_run=args.dry_run)
    if args.json:
        _print_json_safe(report.to_dict())
    else:
        _print_text_safe(format_compact_report(report))
    return 0


def _cmd_maintain(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    report = run_maintain(
        cfg,
        dry_run=bool(args.dry_run),
        probe_python=not bool(args.no_python_probe),
    )
    if args.json:
        _print_json_safe(report.to_dict())
    else:
        _print_text_safe(format_maintain_report(report))
    return 1 if report.has_issues else 0


def _cmd_schedule(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    schedule = generate_schedule_template(
        cfg,
        fmt=args.format,
        time_str=args.time,
        python_cmd=args.python,
    )
    if args.json:
        _print_json_safe(schedule.to_dict())
    else:
        _print_text_safe(format_schedule_output(schedule))
    return 0


def _cmd_checkpoint(args: argparse.Namespace) -> int:
    if args.summary is not None and args.summary_file is not None:
        raise ValueError("Specify either --summary or --summary-file, not both.")

    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)

    file_data: dict[str, object] = {}
    if args.file:
        file_data = load_checkpoint_input_file(cfg, args.file)

    summary = ""
    if args.summary is not None:
        summary = args.summary
    elif args.summary_file is not None:
        summary = read_summary_file(cfg, args.summary_file)
    elif "summary" in file_data and file_data["summary"] is not None:
        if not isinstance(file_data["summary"], str):
            raise ValueError("Checkpoint JSON field 'summary' must be a string.")
        summary = file_data["summary"]

    harness = args.harness
    if not harness:
        raw_h = file_data.get("harness")
        if raw_h is not None and not isinstance(raw_h, str):
            raise ValueError("Checkpoint JSON field 'harness' must be a string.")
        harness = raw_h if (isinstance(raw_h, str) and raw_h.strip()) else DEFAULT_HARNESS_NAME

    event_id = args.event_id
    if event_id is None and "event_id" in file_data and file_data["event_id"] is not None:
        if not isinstance(file_data["event_id"], str):
            raise ValueError("Checkpoint JSON field 'event_id' must be a string.")
        event_id = file_data["event_id"]

    session = args.session
    if session is None:
        raw_s = file_data.get("session")
        if raw_s is not None and not isinstance(raw_s, str):
            raise ValueError("Checkpoint JSON field 'session' must be a string.")
        session = raw_s or ""

    file_refs_raw = file_data.get("refs")
    if file_refs_raw is not None:
        if not isinstance(file_refs_raw, list) or not all(isinstance(item, str) for item in file_refs_raw):
            raise ValueError("Checkpoint JSON field 'refs' must be a list of strings.")
    combined_refs = [*(file_refs_raw or []), *(args.refs or [])]

    file_links_raw = file_data.get("links")
    if file_links_raw is not None:
        if not isinstance(file_links_raw, list) or not all(isinstance(item, str) for item in file_links_raw):
            raise ValueError("Checkpoint JSON field 'links' must be a list of URL strings.")
    combined_links = [*(file_links_raw or []), *(args.links or [])]

    raw_ts = file_data.get("timestamp")
    if raw_ts is not None and not isinstance(raw_ts, str):
        raise ValueError("Checkpoint JSON field 'timestamp' must be an ISO-8601 string.")
    timestamp = raw_ts.strip() if isinstance(raw_ts, str) and raw_ts.strip() else None

    result = record_checkpoint(
        cfg,
        summary=summary,
        harness=harness,
        event_id=event_id,
        session=session,
        refs=combined_refs,
        links=combined_links,
        timestamp=timestamp,
    )
    if args.json:
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(format_checkpoint_result(result))
    return 0


def _cmd_brief(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    report = build_brief(cfg, days=args.days)
    if args.json:
        _print_json_safe(report.to_dict())
    else:
        _print_text_safe(format_brief_human(report))
    return 0


def _load_task_json_payload(cfg, *, file_arg: str | None, use_stdin: bool) -> dict[str, object]:
    if file_arg and use_stdin:
        raise ValueError("Specify either --file or --stdin, not both.")
    if use_stdin:
        raw_text = _read_note_stdin().lstrip("\ufeff").strip()
        if not raw_text:
            raise ValueError("Task JSON input from stdin is empty.")
        try:
            parsed = json.loads(raw_text)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"Invalid JSON in task stdin payload: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError("Task stdin JSON payload must be a JSON object.")
        return parsed
    if file_arg:
        abs_path = _resolve_and_guard_external_input_path(
            cfg, file_arg, label="Task JSON input file"
        )
        try:
            raw_text = abs_path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as exc:
            raise ValueError(f"Could not read task JSON file {file_arg!r}: {exc}") from exc
        try:
            parsed = json.loads(raw_text)
        except (json.JSONDecodeError, ValueError) as exc:
            raise ValueError(f"Invalid JSON in task file {file_arg!r}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise ValueError(f"Task JSON file {file_arg!r} must contain a JSON object.")
        return parsed
    return {}


def _read_task_body_file(cfg, file_arg: str) -> str:
    abs_path = _resolve_and_guard_external_input_path(cfg, file_arg, label="Task body file")
    try:
        return abs_path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeDecodeError) as exc:
        raise ValueError(f"Could not read task body file {file_arg!r}: {exc}") from exc


def _cmd_task_create(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    if args.body is not None and args.body_file is not None:
        raise ValueError("Specify either --body or --body-file, not both.")

    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    payload = _load_task_json_payload(cfg, file_arg=args.file, use_stdin=bool(args.stdin))

    task_id = args.id if args.id is not None else payload.get("id")
    title = args.title if args.title is not None else payload.get("title")
    status = args.status if args.status is not None else payload.get("status", "inbox")
    visibility = args.visibility if args.visibility is not None else payload.get("visibility", "internal")
    owner = args.owner if args.owner is not None else payload.get("owner", "")
    project = args.project if args.project is not None else payload.get("project", "")
    due = args.due if args.due is not None else payload.get("due", "")
    contract = args.contract if args.contract is not None else payload.get("completion_contract", "standard")
    criterion = args.criterion if args.criterion is not None else payload.get("completion_criterion", "")

    tags = args.tags if args.tags is not None else payload.get("tags", ())
    evidence_refs = args.evidence_refs if args.evidence_refs is not None else payload.get("evidence_refs", ())

    if args.body is not None:
        body = args.body
    elif args.body_file is not None:
        body = _read_task_body_file(cfg, args.body_file)
    else:
        body = payload.get("body", "")

    task = create_task(
        cfg,
        task_id=task_id,  # type: ignore[arg-type]
        title=title,  # type: ignore[arg-type]
        status=status,  # type: ignore[arg-type]
        visibility=visibility,  # type: ignore[arg-type]
        owner=owner,  # type: ignore[arg-type]
        project=project,  # type: ignore[arg-type]
        due=due,  # type: ignore[arg-type]
        tags=tags,  # type: ignore[arg-type]
        completion_contract=contract,  # type: ignore[arg-type]
        completion_criterion=criterion,  # type: ignore[arg-type]
        evidence_refs=evidence_refs,  # type: ignore[arg-type]
        body=body,  # type: ignore[arg-type]
    )
    if getattr(args, "json", False):
        _print_json_safe(task.to_dict())
    else:
        _print_text_safe(format_task_human(task))
    return 0


def _cmd_task_update(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    if args.body is not None and args.body_file is not None:
        raise ValueError("Specify either --body or --body-file, not both.")
    if args.tags is not None and args.clear_tags:
        raise ValueError("Cannot combine --tag with --clear-tags.")
    if args.evidence_refs is not None and args.clear_evidence_refs:
        raise ValueError("Cannot combine --evidence-ref with --clear-evidence-refs.")

    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    payload = _load_task_json_payload(cfg, file_arg=args.file, use_stdin=bool(args.stdin))

    task_id = args.id if args.id is not None else payload.get("id")
    expected_rev = (
        args.expected_revision
        if args.expected_revision is not None
        else payload.get("expected_revision")
    )
    if expected_rev is None:
        raise ValueError("Missing required --expected-revision (or 'expected_revision' in JSON payload).")

    def _pick(cli_val: object, key: str) -> object:
        if cli_val is not None:
            return cli_val
        if key in payload:
            return payload[key]
        return _TASK_UNSET

    tags_val: object
    if args.clear_tags:
        tags_val = ()
    elif args.tags is not None:
        tags_val = args.tags
    elif "tags" in payload:
        tags_val = payload["tags"]
    else:
        tags_val = _TASK_UNSET

    evidence_val: object
    if args.clear_evidence_refs:
        evidence_val = ()
    elif args.evidence_refs is not None:
        evidence_val = args.evidence_refs
    elif "evidence_refs" in payload:
        evidence_val = payload["evidence_refs"]
    else:
        evidence_val = _TASK_UNSET

    body_val: object
    if args.body is not None:
        body_val = args.body
    elif args.body_file is not None:
        body_val = _read_task_body_file(cfg, args.body_file)
    elif "body" in payload:
        body_val = payload["body"]
    else:
        body_val = _TASK_UNSET

    task = update_task(
        cfg,
        task_id=task_id,  # type: ignore[arg-type]
        expected_revision=expected_rev,  # type: ignore[arg-type]
        title=_pick(args.title, "title"),
        status=_pick(args.status, "status"),
        visibility=_pick(args.visibility, "visibility"),
        owner=_pick(args.owner, "owner"),
        project=_pick(args.project, "project"),
        due=_pick(args.due, "due"),
        tags=tags_val,
        completion_contract=_pick(args.contract, "completion_contract"),
        completion_criterion=_pick(args.criterion, "completion_criterion"),
        evidence_refs=evidence_val,
        body=body_val,
        include_private=bool(args.include_private),
    )
    if getattr(args, "json", False):
        _print_json_safe(task.to_dict())
    else:
        _print_text_safe(format_task_human(task))
    return 0


def _cmd_task_list(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    tasks = list_tasks(
        cfg,
        status=args.status,
        project=args.project,
        owner=args.owner,
        include_private=bool(args.include_private),
    )
    if getattr(args, "json", False):
        _print_json_safe([t.to_dict() for t in tasks])
    else:
        _print_text_safe(format_tasks_list_human(tasks))
    return 0


def _cmd_task_show(args: argparse.Namespace) -> int:
    if args.human and args.json:
        raise ValueError("Specify either --human or --json, not both.")
    vault_root = _resolve_vault_arg(getattr(args, "vault", None))
    cfg = load_config(vault_root, require_file=getattr(args, "strict", False))
    task = get_task(cfg, args.id, include_private=bool(args.include_private))
    if getattr(args, "json", False):
        _print_json_safe(task.to_dict())
    else:
        _print_text_safe(format_task_human(task))
    return 0


def _cmd_init(args: argparse.Namespace) -> int:
    vault_root = (
        Path(args.vault).expanduser().resolve()
        if args.vault
        else Path.cwd().resolve()
    )

    if args.non_interactive or not (sys.stdin is not None and sys.stdin.isatty()):
        raw_adapters = args.adapters if args.adapters is not None else ["antigravity"]
        adapters = resolve_install_adapters(raw_adapters, allow_none=True)

        focus = tuple(
            part.strip()
            for part in (args.focus or "").split(",")
            if part.strip()
        )
        answers = OnboardingAnswers(
            vault_name=args.name or vault_root.name or "MyBrain",
            assistant_name=args.assistant,
            language=args.language,
            user_name=args.user or "",
            focus_areas=focus,
            communication_style=args.style or "",
            adapters=adapters,
            init_git=args.git,
            python_cmd=args.python,
            adopt=bool(args.adopt),
            scaffold=bool(args.scaffold),
        )
    else:
        explicit_adapters = (
            resolve_install_adapters(args.adapters, allow_none=True)
            if args.adapters is not None
            else None
        )
        answers = collect_interactive_answers(
            vault_root,
            explicit_adapters=explicit_adapters,
            adopt=bool(args.adopt),
            scaffold=bool(args.scaffold),
            python_cmd=args.python,
            init_git_default=bool(args.git),
            default_vault_name=args.name,
            default_assistant_name=args.assistant,
            default_language=args.language,
            default_user_name=args.user or "",
            default_focus=args.focus or "",
            default_style=args.style or "",
        )

    result = initialize_vault(
        vault_root,
        answers,
        force=bool(args.force),
        adopt=bool(args.adopt),
        dry_run=bool(args.dry_run),
        scaffold=bool(args.scaffold),
    )
    if args.json:
        _print_json_safe(result.to_dict())
    else:
        _print_text_safe(format_init_result(result))
        for warn in result.warnings:
            msg = f"warning: {warn}"
            try:
                print(msg, file=sys.stderr)
            except UnicodeEncodeError:
                enc = getattr(sys.stderr, "encoding", None) or "ascii"
                print(msg.encode(enc, errors="replace").decode(enc), file=sys.stderr)
    return 0


def _cmd_upgrade(args: argparse.Namespace) -> int:
    if args.vault:
        vault_root = Path(args.vault).expanduser().resolve()
    else:
        # Never turn an arbitrary cwd (a code repo, the home folder) into a vault implicitly.
        discovered = find_vault_root()
        if discovered is None:
            raise ValueError(
                "No Metis vault (config.toml) found from the current directory. "
                "Pass --vault <path> explicitly to upgrade or create one."
            )
        vault_root = discovered
    if args.adapters is not None and "none" in args.adapters and len(args.adapters) > 1:
        raise ValueError("--adapter none cannot be combined with other adapters.")
    adapters = (
        resolve_install_adapters(args.adapters, allow_none=True)
        if args.adapters is not None
        else None
    )
    report = upgrade_vault(
        vault_root,
        adapters=adapters,
        python_cmd=args.python,
        refresh_guides=bool(args.refresh_guides),
        dry_run=bool(args.dry_run),
        probe_python=not args.no_python_probe,
    )
    if args.json:
        _print_json_safe(report.to_dict())
    else:
        _print_text_safe(format_upgrade_report(report))
        for warn in report.warnings:
            msg = f"warning: {warn}"
            try:
                print(msg, file=sys.stderr)
            except UnicodeEncodeError:
                enc = getattr(sys.stderr, "encoding", None) or "ascii"
                print(msg.encode(enc, errors="replace").decode(enc), file=sys.stderr)
    return 0


def _cmd_migrate_prompt(args: argparse.Namespace) -> int:
    vault_root = _resolve_vault_arg(args.vault)
    cfg = load_config(vault_root, require_file=args.strict)
    prompt = render_migrate_prompt(cfg, source=args.source, language=args.language)
    if args.json:
        _print_json_safe(prompt.to_dict())
    else:
        _print_text_safe(format_migrate_prompt(prompt))
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="metis",
        description="Metis cross-platform second-brain engine.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )

    subparsers = parser.add_subparsers(dest="command", required=True)

    cfg_parser = subparsers.add_parser(
        "config",
        help="Print resolved vault configuration and paths as JSON.",
    )
    cfg_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    cfg_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    cfg_parser.set_defaults(func=_cmd_config)

    lint_parser = subparsers.add_parser(
        "lint",
        help="Run 0-token vault health checks (inbox, proposals, wikilinks, wiki index).",
    )
    lint_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    lint_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    lint_parser.add_argument(
        "--json",
        action="store_true",
        help="Output the health report as JSON.",
    )
    lint_parser.add_argument(
        "--fail-on-pending",
        action="store_true",
        help="Exit non-zero if inbox items or approval proposals are pending.",
    )
    lint_parser.set_defaults(func=_cmd_lint)

    doctor_parser = subparsers.add_parser(
        "doctor",
        help="Run a read-only end-to-end health audit (config, hooks, FTS5 privacy, hygiene, lint).",
    )
    doctor_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    doctor_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    doctor_parser.add_argument(
        "--json",
        action="store_true",
        help="Output the full diagnostic report as JSON.",
    )
    doctor_parser.add_argument(
        "--fail-on-pending",
        action="store_true",
        help="Exit non-zero if inbox items or approval proposals are pending.",
    )
    doctor_parser.add_argument(
        "--no-python-probe",
        action="store_true",
        help="Skip subprocess check verifying installed hook Python commands can import metis.",
    )
    doctor_parser.set_defaults(func=_cmd_doctor)

    verify_parser = subparsers.add_parser(
        "verify",
        help="Run a strictly read-only memory accuracy audit (broken refs, closed-task drift, stale handoff/state).",
    )
    verify_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    verify_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    verify_parser.add_argument(
        "--stale-days",
        dest="stale_days",
        type=int,
        default=None,
        help="Override staleness threshold in days for handoff.md / state.md (defaults to config.toml).",
    )
    verify_parser.add_argument(
        "--human",
        action="store_true",
        default=False,
        help="Render human-readable report (default unless --json is passed).",
    )
    verify_parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output the verification report as JSON.",
    )
    verify_parser.set_defaults(func=_cmd_verify)

    index_parser = subparsers.add_parser(
        "index",
        help="Build or incrementally sync the out-of-vault SQLite FTS5 search index.",
    )
    index_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    index_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    index_parser.add_argument(
        "--rebuild",
        action="store_true",
        help="Drop and rebuild the search index from scratch.",
    )
    index_parser.add_argument(
        "--json",
        action="store_true",
        help="Output index statistics as JSON.",
    )
    index_parser.set_defaults(func=_cmd_index)

    search_parser = subparsers.add_parser(
        "search",
        help="Search the vault using tiered retrieval (wiki/index.md + SQLite FTS5).",
    )
    search_parser.add_argument(
        "query",
        nargs="*",
        help="Search query (omit in auto/index mode to read wiki/index.md catalog).",
    )
    search_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    search_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    search_parser.add_argument(
        "--mode",
        choices=("auto", "fts", "index"),
        default="auto",
        help="Retrieval mode: auto (default), fts (SQLite FTS5), or index (wiki/index.md).",
    )
    search_parser.add_argument(
        "--max-tokens",
        type=int,
        default=None,
        help="Maximum token budget for returned results (defaults to config.toml).",
    )
    search_parser.add_argument(
        "--limit",
        type=int,
        default=20,
        help="Maximum number of candidate hits to evaluate.",
    )
    search_parser.add_argument(
        "--also",
        action="append",
        default=[],
        help="Additional cross-language/alternative query terms to search and merge without duplicates (repeatable).",
    )
    search_parser.add_argument(
        "--include-rejected",
        dest="include_rejected",
        action="store_true",
        default=False,
        help="Include notes marked validity: rejected (or status: rejected) in results.",
    )
    search_parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Query existing FTS5 index without rescanning the vault first.",
    )
    search_parser.add_argument(
        "--json",
        action="store_true",
        help="Output search results as JSON.",
    )
    search_parser.set_defaults(func=_cmd_search)

    hook_parser = subparsers.add_parser(
        "hook",
        help="Run or install cross-platform lifecycle hooks (Antigravity, Claude Code, Codex, Hermes).",
    )
    hook_sub = hook_parser.add_subparsers(dest="hook_command", required=True)

    ss_parser = hook_sub.add_parser(
        "session-start",
        help="Emit hot-context JSON for SessionStart hook.",
    )
    ss_parser.add_argument(
        "--adapter",
        choices=HOOK_ADAPTERS,
        default="antigravity",
        help="Target agent hook output contract.",
    )
    ss_parser.add_argument("--vault", help="Explicit path to vault root.")
    ss_parser.add_argument("--max-tokens", type=int, default=None, help="Context token budget.")
    ss_parser.add_argument(
        "--project",
        default=None,
        help="Active project slug (scopes rules; required context for --bridged).",
    )
    ss_parser.add_argument(
        "--bridged",
        action="store_true",
        help="External repository session installed by 'metis bridge install'.",
    )
    ss_parser.set_defaults(func=_cmd_hook_session_start)

    pi_parser = hook_sub.add_parser(
        "pre-invocation",
        help="Emit automatic FTS5 context JSON for PreInvocation / UserPromptSubmit hook.",
    )
    pi_parser.add_argument(
        "--adapter",
        choices=HOOK_ADAPTERS,
        default="antigravity",
        help="Target agent hook output contract.",
    )
    pi_parser.add_argument("--vault", help="Explicit path to vault root.")
    pi_parser.add_argument("--max-tokens", type=int, default=None, help="Context token budget.")
    pi_parser.add_argument(
        "--limit",
        type=int,
        default=DEFAULT_PRE_INVOCATION_LIMIT,
        help="Maximum candidate search hits.",
    )
    pi_parser.add_argument(
        "--no-sync",
        action="store_true",
        help="Query existing FTS5 index without rescanning the vault first.",
    )
    pi_parser.add_argument(
        "--project",
        default=None,
        help="Active project slug (scopes rules; required context for --bridged).",
    )
    pi_parser.add_argument(
        "--bridged",
        action="store_true",
        help="External repository session installed by 'metis bridge install'.",
    )
    pi_parser.set_defaults(func=_cmd_hook_pre_invocation)

    stop_parser = hook_sub.add_parser(
        "stop",
        help="Record lightweight append-only session trace for Stop hook.",
    )
    stop_parser.add_argument(
        "--adapter",
        choices=HOOK_ADAPTERS,
        default="antigravity",
        help="Source agent adapter label.",
    )
    stop_parser.add_argument("--vault", help="Explicit path to vault root.")
    stop_parser.add_argument(
        "--project",
        default=None,
        help="Active project slug (scopes rules; required context for --bridged).",
    )
    stop_parser.add_argument(
        "--bridged",
        action="store_true",
        help="External repository session installed by 'metis bridge install'.",
    )
    stop_parser.set_defaults(func=_cmd_hook_stop)

    pc_parser = hook_sub.add_parser(
        "pre-compact",
        help="Emit a non-blocking reminder to persist handoff/checkpoint before context compaction.",
    )
    pc_parser.add_argument(
        "--adapter",
        choices=HOOK_ADAPTERS,
        default="antigravity",
        help="Target agent hook output contract.",
    )
    pc_parser.add_argument("--vault", help="Explicit path to vault root.")
    pc_parser.add_argument(
        "--project",
        default=None,
        help="Active project slug (scopes rules; required context for --bridged).",
    )
    pc_parser.add_argument(
        "--bridged",
        action="store_true",
        help="External repository session installed by 'metis bridge install'.",
    )
    pc_parser.set_defaults(func=_cmd_hook_pre_compact)

    install_parser = hook_sub.add_parser(
        "install",
        help="Non-destructively write harness adapter configs into a vault.",
    )
    install_parser.add_argument("--vault", help="Path to vault root (defaults to auto-discovery/cwd).")
    install_parser.add_argument(
        "--adapter",
        dest="adapters",
        nargs="+",
        choices=(*INSTALLABLE_ADAPTERS, "all"),
        default=["all"],
        help="Adapters to install (default: all).",
    )
    install_parser.add_argument(
        "--python",
        default=None,
        help="Python command to embed in hook configs (defaults to OS convention).",
    )
    install_parser.add_argument("--json", action="store_true", help="Output installed paths as JSON.")
    install_parser.set_defaults(func=_cmd_hook_install)

    bridge_parser = subparsers.add_parser(
        "bridge",
        help="Bridge external code repositories to this vault's rules and project context.",
    )
    bridge_sub = bridge_parser.add_subparsers(dest="bridge_command", required=True)

    bridge_install = bridge_sub.add_parser(
        "install",
        help="Install bridged Metis hooks into an external repository (outside the vault).",
    )
    bridge_install.add_argument("repo_path", help="Path to the external repository.")
    bridge_install.add_argument("--project", required=True, help="Project slug for scoped context.")
    bridge_install.add_argument("--vault", default=None, help="Path to vault root (defaults to auto-discovery/cwd).")
    bridge_install.add_argument(
        "--adapter",
        dest="adapters",
        nargs="+",
        choices=(*BRIDGE_ADAPTERS, "all"),
        default=["all"],
        help="Harness adapters to bridge (default: all).",
    )
    bridge_install.add_argument(
        "--python",
        default=None,
        help="Python command to embed in hook commands (defaults to the current interpreter).",
    )
    bridge_install.add_argument("--json", action="store_true", help="Output result as JSON.")
    bridge_install.set_defaults(func=_cmd_bridge_install)

    bridge_list = bridge_sub.add_parser("list", help="List repositories bridged to this vault.")
    bridge_list.add_argument("--vault", default=None, help="Path to vault root.")
    bridge_list.add_argument("--json", action="store_true", help="Output bridges as JSON.")
    bridge_list.set_defaults(func=_cmd_bridge_list)

    bridge_remove = bridge_sub.add_parser(
        "remove",
        help="Remove this vault's bridged hooks from a repository (other hooks are preserved).",
    )
    bridge_remove.add_argument("repo_path", help="Path to the bridged repository.")
    bridge_remove.add_argument("--vault", default=None, help="Path to vault root.")
    bridge_remove.add_argument("--json", action="store_true", help="Output result as JSON.")
    bridge_remove.set_defaults(func=_cmd_bridge_remove)

    distill_parser = subparsers.add_parser(
        "distill",
        aliases=["compile"],
        help="On-demand distillation packet, cursor update, and proposal queue (zero API keys).",
    )
    distill_parser.add_argument("--vault", default=None, help="Path to vault root.")
    distill_parser.add_argument("--strict", action="store_true", default=False, help="Require config.toml.")
    distill_parser.add_argument("--all", action="store_true", default=False, help="Include unchanged sources.")
    distill_parser.add_argument("--max-tokens", type=int, default=None, help="Token budget for packet.")
    distill_parser.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    distill_parser.add_argument(
        "--review",
        action="store_true",
        default=False,
        help="Emit the human-gated memory maintenance & contradiction review packet instead.",
    )
    distill_parser.set_defaults(func=_cmd_distill_prepare)

    distill_sub = distill_parser.add_subparsers(dest="distill_command", required=False)

    dp_prepare = distill_sub.add_parser("prepare", help="Emit the distillation packet for your CLI agent.")
    dp_prepare.add_argument("--vault", default=argparse.SUPPRESS)
    dp_prepare.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    dp_prepare.add_argument("--all", action="store_true", default=argparse.SUPPRESS)
    dp_prepare.add_argument("--max-tokens", type=int, default=argparse.SUPPRESS)
    dp_prepare.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    dp_prepare.add_argument("--review", action="store_true", default=argparse.SUPPRESS)
    dp_prepare.set_defaults(func=_cmd_distill_prepare)

    dp_done = distill_sub.add_parser("mark-done", help="Mark the sources of the last prepared packet as processed and refresh index.")
    dp_done.add_argument("--vault", default=argparse.SUPPRESS)
    dp_done.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    dp_done.add_argument("--no-index", action="store_true", default=False, help="Skip refreshing FTS5 index.")
    dp_done.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    dp_done.set_defaults(func=_cmd_distill_mark_done)

    dp_prop = distill_sub.add_parser("propose", help="Queue a protected-file update into mind/proposals.md.")
    dp_prop.add_argument(
        "--target",
        required=True,
        help="Target shorthand (profile, decisions, memory, state, rules, handoff) or vault-relative .md path listed in protected_files.",
    )
    dp_prop.add_argument("--summary", required=True, help="Concise description of the proposed update.")
    dp_prop.add_argument("--rationale", default="", help="Optional reason for the update.")
    dp_prop.add_argument("--source", default="", help="Optional source note path.")
    dp_prop.add_argument(
        "--quote",
        default="",
        help="Optional verbatim user quote (fail-closed if secrets are detected).",
    )
    dp_prop.add_argument("--vault", default=argparse.SUPPRESS)
    dp_prop.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    dp_prop.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    dp_prop.set_defaults(func=_cmd_distill_propose)

    proposals_parser = subparsers.add_parser(
        "proposals",
        help="Add, list, approve, or reject queued proposals in mind/proposals.md.",
    )
    proposals_parser.add_argument("--vault", default=None, help="Path to vault root.")
    proposals_parser.add_argument("--strict", action="store_true", default=False, help="Require config.toml.")
    proposals_parser.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    proposals_sub = proposals_parser.add_subparsers(dest="proposals_command", required=True)

    prop_add = proposals_sub.add_parser(
        "add",
        help="Queue a protected-file update into mind/proposals.md (with optional --quote).",
    )
    prop_add.add_argument(
        "--target",
        required=True,
        help="Target shorthand (profile, decisions, memory, state, rules, handoff) or vault-relative .md path listed in protected_files.",
    )
    prop_add.add_argument("--summary", required=True, help="Concise description of the proposed update.")
    prop_add.add_argument("--rationale", default="", help="Optional reason for the update.")
    prop_add.add_argument("--source", default="", help="Optional source note path.")
    prop_add.add_argument(
        "--quote",
        default="",
        help="Optional verbatim user quote (fail-closed if secrets are detected).",
    )
    prop_add.add_argument("--vault", default=argparse.SUPPRESS)
    prop_add.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    prop_add.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    prop_add.set_defaults(func=_cmd_distill_propose)

    prop_list = proposals_sub.add_parser("list", help="List queued proposals.")
    prop_list.add_argument("--vault", default=argparse.SUPPRESS)
    prop_list.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    prop_list.add_argument(
        "--status",
        choices=VALID_PROPOSAL_STATUSES,
        default="pending",
        help="Filter proposals by status (default: pending).",
    )
    prop_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    prop_list.set_defaults(func=_cmd_proposals_list)

    prop_approve = proposals_sub.add_parser(
        "approve",
        help="Approve a pending proposal by ID or 1-based pending index.",
    )
    prop_approve.add_argument("identifier", help="Proposal ID (p-xxxxxxxx) or 1-based pending index.")
    prop_approve.add_argument("--vault", default=argparse.SUPPRESS)
    prop_approve.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    prop_approve.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    prop_approve.set_defaults(func=_cmd_proposals_approve)

    prop_reject = proposals_sub.add_parser(
        "reject",
        help="Reject a pending proposal by ID or 1-based pending index without touching target.",
    )
    prop_reject.add_argument("identifier", help="Proposal ID (p-xxxxxxxx) or 1-based pending index.")
    prop_reject.add_argument("--reason", default="", help="Optional rejection reason.")
    prop_reject.add_argument("--vault", default=argparse.SUPPRESS)
    prop_reject.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    prop_reject.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    prop_reject.set_defaults(func=_cmd_proposals_reject)

    compact_parser = subparsers.add_parser(
        "compact",
        help="Losslessly archive overflowing mind entries and old stream logs.",
    )
    compact_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    compact_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Report planned compaction actions without modifying files.",
    )
    compact_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    compact_parser.add_argument(
        "--json",
        action="store_true",
        help="Output compaction report as JSON.",
    )
    compact_parser.set_defaults(func=_cmd_compact)

    init_parser = subparsers.add_parser(
        "init",
        help="Initialize a new Metis vault via guided onboarding or CLI flags.",
    )
    init_parser.add_argument("--vault", help="Target directory for the vault (defaults to cwd).")
    init_parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Skip interactive prompts and use CLI flags/defaults.",
    )
    init_parser.add_argument("--name", default=None, help="Vault name.")
    init_parser.add_argument(
        "--assistant",
        default=DEFAULT_ASSISTANT_NAME,
        help="Assistant partner name (optional; empty by default).",
    )
    init_parser.add_argument("--language", default="en", help="Primary natural language for notes (e.g. tr, en).")
    init_parser.add_argument("--user", default="", help="User display name for initial mind/profile.md.")
    init_parser.add_argument("--focus", default="", help="Comma-separated focus areas for profile.md.")
    init_parser.add_argument("--style", default="", help="Communication style preference for profile.md.")
    init_parser.add_argument(
        "--adapter",
        dest="adapters",
        nargs="+",
        choices=(*INSTALLABLE_ADAPTERS, "all", "none"),
        default=None,
        help="Agent hook adapters to install (defaults to antigravity in non-interactive mode; prompted interactively when omitted).",
    )
    init_parser.add_argument("--python", default=None, help="Python command for generated hook configs.")
    init_parser.add_argument(
        "--adopt",
        action="store_true",
        help="Non-destructively adopt an existing Obsidian/Markdown vault (discover folder paths and preserve existing AGENTS.md/CLAUDE.md).",
    )
    init_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview planned init/adopt actions without writing a single byte to disk.",
    )
    init_parser.add_argument(
        "--scaffold",
        action="store_true",
        help="Pre-create all optional folders (01-inbox, 02-projects, 03-areas, 04-archive, stream, wiki, private) and wiki/index.md during init.",
    )
    init_parser.add_argument(
        "--git",
        action="store_true",
        help="Optionally initialize a Git repository in the vault (off by default).",
    )
    init_parser.add_argument(
        "--force",
        action="store_true",
        help="Overwrite existing starter files if present.",
    )
    init_parser.add_argument("--json", action="store_true", help="Output init summary as JSON.")
    init_parser.set_defaults(func=_cmd_init)

    upgrade_parser = subparsers.add_parser(
        "upgrade",
        help="Upgrade an existing vault in place (config keys, hooks, optional guides, index, doctor) without touching notes.",
    )
    upgrade_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    upgrade_parser.add_argument(
        "--adapter",
        dest="adapters",
        nargs="+",
        choices=(*INSTALLABLE_ADAPTERS, "all", "none"),
        default=None,
        help="Adapters to refresh (default: only adapters already installed in the vault).",
    )
    upgrade_parser.add_argument(
        "--python",
        default=None,
        help="Python command for refreshed hooks (default: the command already in each hook, else the current interpreter).",
    )
    upgrade_parser.add_argument(
        "--refresh-guides",
        action="store_true",
        help="Rewrite AGENTS.md / CLAUDE.md from the current template after archiving the old copies under paths.archive.",
    )
    upgrade_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print every planned action without writing a single byte to disk or SQLite.",
    )
    upgrade_parser.add_argument(
        "--no-python-probe",
        action="store_true",
        help="Skip the doctor check that hook Python commands can import metis.",
    )
    upgrade_parser.add_argument("--json", action="store_true", help="Output the upgrade report as JSON.")
    upgrade_parser.set_defaults(func=_cmd_upgrade)

    migrate_parser = subparsers.add_parser(
        "migrate-prompt",
        help="Print a read-only two-step prompt for migrating ChatGPT/Claude/Gemini memory into the vault safely.",
    )
    migrate_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    migrate_parser.add_argument(
        "--source",
        choices=MIGRATE_SOURCES,
        default="generic",
        help="Web chat the memory comes from (default: generic).",
    )
    migrate_parser.add_argument(
        "--language",
        default=None,
        help="Prompt language code (default: config note_language or language; first-class: en, tr).",
    )
    migrate_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    migrate_parser.add_argument("--json", action="store_true", help="Output both prompt steps as JSON.")
    migrate_parser.set_defaults(func=_cmd_migrate_prompt)

    maintain_parser = subparsers.add_parser(
        "maintain",
        help="Run deterministic maintenance (index -> compact -> doctor -> distill queue summary).",
    )
    maintain_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    maintain_parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Inspect maintenance plan without writing to vault files or SQLite DB.",
    )
    maintain_parser.add_argument(
        "--no-python-probe",
        action="store_true",
        help="Skip subprocess check verifying installed hook Python commands can import metis.",
    )
    maintain_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    maintain_parser.add_argument(
        "--json",
        action="store_true",
        help="Output maintenance report as JSON.",
    )
    maintain_parser.set_defaults(func=_cmd_maintain)

    schedule_parser = subparsers.add_parser(
        "schedule",
        help="Generate read-only scheduler templates/commands (Hermes, cron, Windows schtasks, macOS launchd).",
    )
    schedule_parser.add_argument(
        "--format",
        required=True,
        choices=VALID_SCHEDULE_FORMATS,
        help="Target scheduler template format (read-only; never auto-installs).",
    )
    schedule_parser.add_argument(
        "--time",
        default=DEFAULT_SCHEDULE_TIME,
        help=f"Daily local run time in HH:MM 24-hour format (default: {DEFAULT_SCHEDULE_TIME}).",
    )
    schedule_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    schedule_parser.add_argument(
        "--python",
        default=None,
        help="Python command to embed in generated templates (defaults to OS convention).",
    )
    schedule_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    schedule_parser.add_argument(
        "--json",
        action="store_true",
        help="Output schedule template metadata as JSON.",
    )
    schedule_parser.set_defaults(func=_cmd_schedule)

    setup_parser = subparsers.add_parser(
        "setup",
        help="Install harness hooks, warm the FTS5 index, and check Python integration.",
    )
    setup_parser.add_argument(
        "--vault",
        help="Path to the vault root (defaults to auto-discovery/cwd).",
    )
    setup_parser.add_argument(
        "--adapter",
        dest="adapters",
        nargs="+",
        choices=(*INSTALLABLE_ADAPTERS, "all"),
        default=["all"],
        help="Adapters to configure (default: all).",
    )
    setup_parser.add_argument(
        "--python",
        default=None,
        help="Python command to embed in hook configs (defaults to OS convention).",
    )
    setup_parser.add_argument(
        "--no-index",
        action="store_true",
        help="Skip building/syncing the out-of-vault FTS5 index during setup.",
    )
    setup_parser.add_argument(
        "--strict",
        action="store_true",
        help="Fail if config.toml does not exist in the vault root.",
    )
    setup_parser.add_argument(
        "--json",
        action="store_true",
        help="Output setup summary as JSON.",
    )
    setup_parser.set_defaults(func=_cmd_setup)

    note_parser = subparsers.add_parser(
        "note",
        help="Safely read, create, or edit public Markdown notes with SHA-256 locking.",
    )
    note_parser.add_argument(
        "--vault",
        default=None,
        help="Path to the vault root (defaults to auto-discovery from cwd).",
    )
    note_parser.add_argument(
        "--strict",
        action="store_true",
        default=False,
        help="Fail if config.toml does not exist in the vault root.",
    )
    note_parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Output JSON.",
    )
    note_sub = note_parser.add_subparsers(dest="note_command", required=True)

    note_read = note_sub.add_parser(
        "read",
        help="Read a public Markdown note and its raw-byte SHA-256.",
    )
    note_read.add_argument("path", help="Vault-relative path to the Markdown note.")
    note_read.add_argument("--vault", default=argparse.SUPPRESS)
    note_read.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    note_read.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    note_read.set_defaults(func=_cmd_note_read)

    note_create = note_sub.add_parser(
        "create",
        help="Create a new public Markdown note atomically without overwriting.",
    )
    note_create.add_argument("path", help="Vault-relative path for the new Markdown note.")
    create_src = note_create.add_mutually_exclusive_group(required=True)
    create_src.add_argument("--content", default=None, help="UTF-8 Markdown content for the new note.")
    create_src.add_argument("--stdin", action="store_true", default=False, help="Read UTF-8 content from stdin.")
    note_create.add_argument(
        "--allow-protected",
        action="store_true",
        default=False,
        help="Allow creating protected files configured in config.toml protected_files.",
    )
    note_create.add_argument("--vault", default=argparse.SUPPRESS)
    note_create.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    note_create.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    note_create.set_defaults(func=_cmd_note_create)

    note_edit = note_sub.add_parser(
        "edit",
        help="Edit an existing public Markdown note with optimistic SHA-256 locking.",
    )
    note_edit.add_argument("path", help="Vault-relative path to the existing Markdown note.")
    note_edit.add_argument(
        "--expected-sha256",
        required=True,
        help="Expected current SHA-256 hex digest of the note.",
    )
    note_edit.add_argument("--content", default=None, help="Full replacement UTF-8 Markdown content.")
    note_edit.add_argument("--stdin", action="store_true", default=False, help="Read full replacement content from stdin.")
    note_edit.add_argument("--old", dest="old_text", default=None, help="Unique text snippet to replace.")
    note_edit.add_argument("--new", dest="new_text", default=None, help="Replacement text for --old.")
    note_edit.add_argument(
        "--allow-protected",
        action="store_true",
        default=False,
        help="Allow editing protected files configured in config.toml protected_files.",
    )
    note_edit.add_argument("--vault", default=argparse.SUPPRESS)
    note_edit.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    note_edit.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    note_edit.set_defaults(func=_cmd_note_edit)

    checkpoint_parser = subparsers.add_parser(
        "checkpoint",
        help="Record a source-linked, secret-redacted work checkpoint into stream/checkpoints.jsonl.",
    )
    checkpoint_parser.add_argument("--vault", default=None, help="Path to vault root.")
    checkpoint_parser.add_argument("--strict", action="store_true", default=False, help="Require config.toml.")
    checkpoint_parser.add_argument(
        "--harness",
        default=None,
        help="Harness or client name (e.g. claude, codex, antigravity, hermes, manual).",
    )
    checkpoint_parser.add_argument(
        "--event-id",
        dest="event_id",
        default=None,
        help="Stable idempotency key (re-sending the same event-id is a no-op).",
    )
    checkpoint_parser.add_argument("--session", default=None, help="Optional session identifier.")
    checkpoint_parser.add_argument("--summary", default=None, help="Concise summary of the completed work.")
    checkpoint_parser.add_argument(
        "--summary-file",
        dest="summary_file",
        default=None,
        help="Read UTF-8 summary text from a file.",
    )
    checkpoint_parser.add_argument(
        "--ref",
        dest="refs",
        action="append",
        default=[],
        help="Vault-relative note/file reference (repeatable; private refs are hidden and counted only).",
    )
    checkpoint_parser.add_argument(
        "--link",
        dest="links",
        action="append",
        default=[],
        help="External reference URL (repeatable; http:// or https:// only).",
    )
    checkpoint_parser.add_argument(
        "--file",
        default=None,
        help="Load checkpoint fields from a JSON file (CLI flags override scalar values).",
    )
    checkpoint_parser.add_argument("--json", action="store_true", default=False, help="Output result as JSON.")
    checkpoint_parser.set_defaults(func=_cmd_checkpoint)

    brief_parser = subparsers.add_parser(
        "brief",
        help="Read-only 'where did we leave off?' summary combining recent checkpoints and mind/handoff.md.",
    )
    brief_parser.add_argument("--vault", default=None, help="Path to vault root.")
    brief_parser.add_argument("--strict", action="store_true", default=False, help="Require config.toml.")
    brief_parser.add_argument(
        "--days",
        type=int,
        default=DEFAULT_BRIEF_DAYS,
        help=f"Lookback window in days for checkpoints (default: {DEFAULT_BRIEF_DAYS}).",
    )
    brief_parser.add_argument(
        "--human",
        action="store_true",
        default=False,
        help="Render human-readable summary (default unless --json is passed).",
    )
    brief_parser.add_argument("--json", action="store_true", default=False, help="Output structured JSON.")
    brief_parser.set_defaults(func=_cmd_brief)

    task_parser = subparsers.add_parser(
        "task",
        help="Create, update (revision-locked), list, and inspect Markdown tasks under tasks/.",
    )
    task_parser.add_argument("--vault", default=None, help="Path to vault root.")
    task_parser.add_argument("--strict", action="store_true", default=False, help="Require config.toml.")
    task_parser.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    task_parser.add_argument("--human", action="store_true", default=False, help="Output readable text.")
    task_sub = task_parser.add_subparsers(dest="task_command", required=True)

    task_create = task_sub.add_parser(
        "create",
        help="Create a new Markdown task under tasks/<id>.md (creates tasks/ on demand).",
    )
    task_create.add_argument("--id", default=None, help="Unique task identifier (e.g. T-1).")
    task_create.add_argument("--title", default=None, help="Concise single-line task title.")
    task_create.add_argument("--status", choices=VALID_TASK_STATUSES, default=None, help="Initial status (default: inbox).")
    task_create.add_argument("--owner", default=None, help="Task owner.")
    task_create.add_argument("--project", default=None, help="Associated project name.")
    task_create.add_argument("--due", default=None, help="Optional due date string.")
    task_create.add_argument("--tag", dest="tags", action="append", default=None, help="Task tag (repeatable).")
    task_create.add_argument(
        "--visibility",
        choices=VALID_TASK_VISIBILITIES,
        default=None,
        help="Visibility: internal (default) or private.",
    )
    task_create.add_argument("--body", default=None, help="Inline UTF-8 Markdown task body.")
    task_create.add_argument("--body-file", dest="body_file", default=None, help="Read UTF-8 task body from a file.")
    task_create.add_argument(
        "--contract",
        choices=VALID_COMPLETION_CONTRACTS,
        default=None,
        help="Completion contract: standard (default) or strict.",
    )
    task_create.add_argument("--criterion", default=None, help="Completion criterion description.")
    task_create.add_argument(
        "--evidence-ref",
        dest="evidence_refs",
        action="append",
        default=None,
        help="Vault-relative evidence file path (repeatable; required for strict done).",
    )
    task_create.add_argument("--file", default=None, help="Read task creation payload from a JSON file.")
    task_create.add_argument("--stdin", action="store_true", default=False, help="Read UTF-8 task JSON payload from stdin.")
    task_create.add_argument("--vault", default=argparse.SUPPRESS)
    task_create.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    task_create.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    task_create.add_argument("--human", action="store_true", default=argparse.SUPPRESS)
    task_create.set_defaults(func=_cmd_task_create)

    task_update = task_sub.add_parser(
        "update",
        help="Update an existing task with --expected-revision optimistic locking.",
    )
    task_update.add_argument("--id", default=None, help="Task identifier to update.")
    task_update.add_argument(
        "--expected-revision",
        dest="expected_revision",
        type=int,
        default=None,
        help="Expected current integer revision (required for optimistic locking).",
    )
    task_update.add_argument("--title", default=None, help="Updated task title.")
    task_update.add_argument("--status", choices=VALID_TASK_STATUSES, default=None, help="Updated task status.")
    task_update.add_argument("--owner", default=None, help="Updated owner.")
    task_update.add_argument("--project", default=None, help="Updated project.")
    task_update.add_argument("--due", default=None, help="Updated due date.")
    task_update.add_argument("--tag", dest="tags", action="append", default=None, help="Replace tags (repeatable).")
    task_update.add_argument("--clear-tags", dest="clear_tags", action="store_true", default=False, help="Clear all tags.")
    task_update.add_argument("--visibility", choices=VALID_TASK_VISIBILITIES, default=None, help="Updated visibility.")
    task_update.add_argument("--body", default=None, help="Replacement UTF-8 Markdown body.")
    task_update.add_argument("--body-file", dest="body_file", default=None, help="Read replacement UTF-8 body from file.")
    task_update.add_argument("--contract", choices=VALID_COMPLETION_CONTRACTS, default=None, help="Updated completion contract.")
    task_update.add_argument("--criterion", default=None, help="Updated completion criterion.")
    task_update.add_argument(
        "--evidence-ref",
        dest="evidence_refs",
        action="append",
        default=None,
        help="Replace evidence references (repeatable).",
    )
    task_update.add_argument(
        "--clear-evidence-refs",
        dest="clear_evidence_refs",
        action="store_true",
        default=False,
        help="Clear all evidence references.",
    )
    task_update.add_argument(
        "--include-private",
        dest="include_private",
        action="store_true",
        default=False,
        help="Allow updating a visibility: private task.",
    )
    task_update.add_argument("--file", default=None, help="Read patch fields from a JSON file.")
    task_update.add_argument("--stdin", action="store_true", default=False, help="Read UTF-8 patch JSON payload from stdin.")
    task_update.add_argument("--vault", default=argparse.SUPPRESS)
    task_update.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    task_update.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    task_update.add_argument("--human", action="store_true", default=argparse.SUPPRESS)
    task_update.set_defaults(func=_cmd_task_update)

    task_list = task_sub.add_parser("list", help="List tasks with optional status/project/owner filters.")
    task_list.add_argument("--status", choices=VALID_TASK_STATUSES, default=None, help="Filter by status.")
    task_list.add_argument("--project", default=None, help="Filter by project.")
    task_list.add_argument("--owner", default=None, help="Filter by owner.")
    task_list.add_argument(
        "--include-private",
        dest="include_private",
        action="store_true",
        default=False,
        help="Include visibility: private tasks (hidden by default).",
    )
    task_list.add_argument("--vault", default=argparse.SUPPRESS)
    task_list.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    task_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    task_list.add_argument("--human", action="store_true", default=argparse.SUPPRESS)
    task_list.set_defaults(func=_cmd_task_list)

    task_show = task_sub.add_parser("show", help="Show full details for a single task by ID.")
    task_show.add_argument("id", help="Task identifier to inspect.")
    task_show.add_argument(
        "--include-private",
        dest="include_private",
        action="store_true",
        default=False,
        help="Allow showing a visibility: private task.",
    )
    task_show.add_argument("--vault", default=argparse.SUPPRESS)
    task_show.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    task_show.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    task_show.add_argument("--human", action="store_true", default=argparse.SUPPRESS)
    task_show.set_defaults(func=_cmd_task_show)

    learn_parser = subparsers.add_parser(
        "learn",
        help="Manage tentative learning candidates in stream/learnings.jsonl (created on demand).",
    )
    learn_parser.add_argument("--vault", default=None, help="Path to vault root.")
    learn_parser.add_argument("--strict", action="store_true", default=False, help="Require config.toml.")
    learn_parser.add_argument("--json", action="store_true", default=False, help="Output JSON.")
    learn_parser.add_argument("--human", action="store_true", default=False, help="Output readable text.")
    learn_sub = learn_parser.add_subparsers(dest="learn_command", required=True)

    learn_add = learn_sub.add_parser(
        "add",
        help="Record a new learning candidate (secret/private redacted, UTF-8 stdin safe).",
    )
    learn_add.add_argument(
        "--candidate",
        default=None,
        help="Tentative learning text (pass '-' or use --stdin to read UTF-8 from stdin).",
    )
    learn_add.add_argument(
        "--stdin",
        action="store_true",
        default=False,
        help="Read UTF-8 learning candidate text from stdin.",
    )
    learn_add.add_argument("--source", default="", help="Optional source note path or URL.")
    learn_add.add_argument("--scope", default="", help="Optional project or topic scope.")
    learn_add.add_argument("--session", default="", help="Optional session identifier.")
    learn_add.add_argument("--vault", default=argparse.SUPPRESS)
    learn_add.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    learn_add.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    learn_add.add_argument("--human", action="store_true", default=argparse.SUPPRESS)
    learn_add.set_defaults(func=_cmd_learn_add)

    learn_list = learn_sub.add_parser(
        "list",
        help="List active learning candidates (read-only; optional --scope filter).",
    )
    learn_list.add_argument("--scope", default=None, help="Filter by scope (case-insensitive).")
    learn_list.add_argument(
        "--include-dismissed",
        dest="include_dismissed",
        action="store_true",
        default=False,
        help="Include dismissed learning candidates.",
    )
    learn_list.add_argument("--vault", default=argparse.SUPPRESS)
    learn_list.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    learn_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    learn_list.add_argument("--human", action="store_true", default=argparse.SUPPRESS)
    learn_list.set_defaults(func=_cmd_learn_list)

    learn_dismiss = learn_sub.add_parser(
        "dismiss",
        help="Dismiss a learning candidate by ID without deleting its audit trail.",
    )
    learn_dismiss.add_argument("id", help="Learning candidate ID (e.g. lrn-xxxxxxxx).")
    learn_dismiss.add_argument("--reason", default="", help="Optional dismissal reason.")
    learn_dismiss.add_argument("--vault", default=argparse.SUPPRESS)
    learn_dismiss.add_argument("--strict", action="store_true", default=argparse.SUPPRESS)
    learn_dismiss.add_argument("--json", action="store_true", default=argparse.SUPPRESS)
    learn_dismiss.add_argument("--human", action="store_true", default=argparse.SUPPRESS)
    learn_dismiss.set_defaults(func=_cmd_learn_dismiss)

    return parser


def main(argv: list[str] | None = None) -> int:
    _configure_hook_stdio()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.func(args))
    except (ConfigError, ValueError, FileExistsError, FileNotFoundError) as exc:
        msg = f"error: {exc}"
        try:
            print(msg, file=sys.stderr)
        except UnicodeEncodeError:
            encoding = getattr(sys.stderr, "encoding", None) or "ascii"
            print(msg.encode(encoding, errors="replace").decode(encoding), file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
