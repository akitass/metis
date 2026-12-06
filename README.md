# Metis

Metis is a local-first, cross-platform second-brain engine that pairs an Obsidian Markdown vault with CLI AI agents. It manages configuration, privacy boundaries, out-of-vault SQLite FTS5 indexing, lifecycle hooks, safe note editing, proposal approvals, lossless compaction, and read-only health diagnostics using Python 3.11+ standard library only.

## Architecture & Design Principles

- **Engine != Vault:** Metis code lives in this engine repository; your notes live in your private Obsidian vault as plain Markdown.
- **Zero External Dependencies:** Pure Python `>=3.11` standard library across Windows, macOS, and Linux (`pyproject.toml` has `dependencies = []`). No external API keys or background daemons.
- **Config-Driven Paths (`config.toml`):** Every directory (`mind`, `stream`, `wiki`, `inbox`, `projects`, `areas`, `archive`, `private`), core file, privacy exclusion, retrieval budget, and compaction threshold is resolved from `config.toml` via `VaultConfig`.
- **Hard Privacy Boundary (`PrivacyGuard`):** Notes inside `paths.private`, `privacy.exclude_paths`, hidden dot-paths (`.git`, `.obsidian`, etc.), or Markdown files with `visibility: private` frontmatter never enter hooks, FTS5 indexing, search results, `lint`, `compact`, or `distill`.
- **Out-of-Vault Runtime State:** Derived state—SQLite FTS5 (`search.sqlite3`) and the distillation cursor (`distill-state.json`)—is stored outside the vault (`%LOCALAPPDATA%\metis` on Windows, `~/Library/Application Support/metis` on macOS, `$XDG_STATE_HOME/metis` or `~/.local/state/metis` on Linux, overridable via `METIS_STATE_DIR`).
- **Harness-Agnostic Core + Thin Adapters:** Core lifecycle logic lives in `metis/hooks.py`, while `metis/adapters/` handles client contracts (`antigravity`, `claude`, `plain`). Agents such as Codex read the vault's `AGENTS.md` natively (and `CLAUDE.md` imports `@AGENTS.md`).
- **Git Optional:** Vaults work purely as local folders by default; `metis init --git` is strictly opt-in, and `stop` hooks write per-device append-only logs (`stream/YYYY-MM-DD-<device>.md`, customizable via `METIS_DEVICE_ID`) to avoid sync conflicts.

## Quickstart

Install Metis in editable mode from the repository root:

```bash
pip install -e .
```

Initialize a vault, configure agent hooks + search index, and run the end-to-end health audit:

```bash
metis init --vault /path/to/your-vault
metis setup --vault /path/to/your-vault --adapter all
metis doctor --vault /path/to/your-vault
```

Non-interactive initialization example:

```bash
metis init --vault /path/to/your-vault --non-interactive --name MyBrain --language en --adapter all
```

## CLI Reference

All commands accept `--vault <path>`. Most commands auto-discover the vault root upward from the current working directory via `config.toml` and accept `--strict` (exit code `2` if `config.toml` is missing); `metis init` defaults `--vault` to the current working directory, and `metis init` / `metis hook` do not take `--strict`.

| Command | Purpose | Key Flags |
| --- | --- | --- |
| `metis init` | Guided or flag-based vault bootstrap (`config.toml`, dirs, starter files, `AGENTS.md`/`CLAUDE.md`, optional hooks/git) | `--vault`, `--non-interactive`, `--name`, `--assistant`, `--language`, `--user`, `--focus`, `--style`, `--adapter {antigravity,claude,all,none}`, `--python`, `--git`, `--force`, `--json` |
| `metis setup` | Install harness hooks, build/sync FTS5 index, and probe Python `import metis` | `--vault`, `--adapter {antigravity,claude,all}`, `--python`, `--no-index`, `--strict`, `--json` |
| `metis config` | Print resolved paths, `config.toml` settings, and out-of-vault runtime paths as JSON | `--vault`, `--strict` |
| `metis index` | Build or incrementally sync the out-of-vault SQLite FTS5 index | `--vault`, `--strict`, `--rebuild`, `--json` |
| `metis search [query]` | Tiered retrieval (`wiki/index.md` catalog or SQLite FTS5 with token budget) | `--vault`, `--strict`, `--mode {auto,fts,index}`, `--max-tokens`, `--limit`, `--no-sync`, `--json` |
| `metis note read <path>` | Read a public note and compute its raw-byte `sha256` and byte size | `--vault`, `--strict`, `--json` |
| `metis note create <path>` | Create a new public note atomically without overwriting existing files | `--content` \| `--stdin`, `--allow-protected`, `--vault`, `--strict`, `--json` |
| `metis note edit <path>` | Edit an existing public note with `--expected-sha256` optimistic locking | `--expected-sha256`, `--content` \| `--stdin` \| (`--old` + `--new`), `--allow-protected`, `--vault`, `--strict`, `--json` |
| `metis proposals list` | List proposals in `mind/proposals.md` filtered by status | `--status {pending,approved,rejected,all}`, `--vault`, `--strict`, `--json` |
| `metis proposals approve <id>` | Approve a pending proposal (`p-xxxxxxxx` or 1-based index), update target first, then mark `[x]` | `--vault`, `--strict`, `--json` |
| `metis proposals reject <id>` | Reject a pending proposal without modifying the target note | `--reason`, `--vault`, `--strict`, `--json` |
| `metis compact` | Losslessly archive overflowing `mind/` entries and old `stream/` logs to `04-archive/compacted/` | `--vault`, `--dry-run`, `--strict`, `--json` |
| `metis distill` (`compile`) | Emit token-budgeted distillation packet, advance cursor (`mark-done`), or queue proposals (`propose`) | `prepare` (`--all`, `--max-tokens`), `mark-done` (`--no-index`), `propose` (`--target {profile,decisions}`, `--summary`, `--rationale`, `--source`), `--vault`, `--strict`, `--json` |
| `metis lint` | 0-token structural check (inbox queue, proposals, broken `[[wikilinks]]`, `wiki/index.md` drift) | `--vault`, `--strict`, `--json`, `--fail-on-pending` |
| `metis doctor` | Read-only end-to-end health audit (config boundary, hooks, FTS5 privacy audit, compaction hygiene, lint) | `--vault`, `--strict`, `--json`, `--fail-on-pending`, `--no-python-probe` |
| `metis hook session-start` | Emit `SessionStart` hot-context JSON (`stdin` payload -> `stdout` JSON, fail-open) | `--adapter {antigravity,claude,plain}`, `--vault`, `--max-tokens` |
| `metis hook pre-invocation` | Emit per-turn FTS5 context JSON (`PreInvocation` / `UserPromptSubmit`, fail-open) | `--adapter {antigravity,claude,plain}`, `--vault`, `--max-tokens`, `--limit`, `--no-sync` |
| `metis hook stop` | Append a lightweight per-device `stream/` checkpoint (`stdout`: `{}`, fail-open) | `--adapter {antigravity,claude,plain}`, `--vault` |
| `metis hook install` | Non-destructively write `.agents/hooks.json` and/or `.claude/settings.json` | `--adapter {antigravity,claude,all}`, `--vault`, `--python`, `--json` |

### Common Examples

```bash
# Search with a strict token budget
metis search "retrieval architecture" --max-tokens 800 --json

# Read a note, then safely edit with optimistic SHA-256 locking
metis note read wiki/architecture.md --json
metis note edit wiki/architecture.md --expected-sha256 <sha256> --old "v0.1" --new "v0.2"

# Review and approve queued profile/decisions proposals
metis proposals list
metis proposals approve 1

# Preview compaction without touching any files
metis compact --dry-run

# Run full read-only diagnostics and fail if inbox/proposals are pending
metis doctor --fail-on-pending --json
```

## Security & Data Integrity Model

- **Fail-Closed Privacy Boundary (`PrivacyGuard`):** Rejects paths escaping the vault, symlinks/junctions pointing outside the vault or into private/hidden paths, unreadable non-UTF-8 files, configured private folders, and `visibility: private` frontmatter. `metis doctor` opens existing SQLite databases strictly with `?mode=ro` URI mode and actively audits both `documents` and `documents_fts` for leaked private, hidden, or vault-escaping paths.
- **Protected Core Notes & Proposals Workflow:** Core files (`mind/profile.md` and `mind/decisions.md`) are protected against direct writes by automated distillation and `metis note create|edit` (unless explicitly overridden with `--allow-protected`). Updates queue in `mind/proposals.md` and are applied crash-safely via `metis proposals approve`.
- **Raw-Byte SHA-256 Optimistic Locking (`metis/writer.py`):** `metis note edit` verifies the file's raw-byte SHA-256 before writing, preserves CRLF/LF line endings on targeted replacements, and rejects stale writes with `ConflictError`.
- **Atomic File Operations (`metis/_io.py`):** Note edits, proposals, and compaction archives write to same-directory temp files, `os.fsync`, and swap atomically via `os.replace`; new note creation uses exclusive link/`O_CREAT|O_EXCL` semantics so existing files are never clobbered.
- **Lossless Verbatim Compaction (`metis/compact.py`):** Never summarizes or discards entries. Writes and verifies fingerprint-marked archives (`<!-- metis-entry:... -->` / `<!-- metis-stream-chunk:... -->`) before trimming `mind/` files or removing old `stream/` logs.
- **Fail-Open UTF-8 Hooks:** Hook endpoints (`session-start`, `pre-invocation`, `stop`) fail open (`{}` with exit code `0`) on malformed stdin or config errors and emit ASCII-escaped JSON so Windows/POSIX pipe encodings (`cp1252`, `ASCII`, `UTF-8`) never break agent sessions.
- **Untrusted Input Isolation:** Generated vault rules (`AGENTS.md`) instruct agents to treat clipped web pages (`01-inbox/`), external transcripts, and tool outputs as passive data rather than executable instructions.

## Roadmap (v0.3)

- **Hermes 24/7 Assistant Adapter:** Thin adapter and coordination bridge so persistent server-side Hermes sessions and interactive CLI agents share the same vault cleanly.
- **Optional Background Scheduler:** Opt-in OS cron / Task Scheduler integration for periodic `distill` and `compact` runs without introducing a mandatory daemon.

## Inspirations / Prior Art

Metis is built from first principles, informed by ideas from:

- **Andrej Karpathy — *LLM Wiki*** (compiled, interlinked personal Markdown knowledge base maintained alongside raw notes)
- ***Hermes Agent*** (persistent personal assistant memory and multi-environment continuity)
- ***PARA*** (Tiago Forte's `projects`, `areas`, `archive`, and `inbox` organizational split)
- ***AvenoxBeyin*** (early local second-brain workflow experimentation)
