**English** | [Türkçe](README.tr.md)

# Metis

[![CI](https://github.com/akitass/metis/actions/workflows/ci.yml/badge.svg)](https://github.com/akitass/metis/actions/workflows/ci.yml)
[![Python 3.11+](https://img.shields.io/badge/python-3.11%2B-blue)](https://www.python.org/)
[![Zero Dependencies](https://img.shields.io/badge/dependencies-zero-brightgreen)](pyproject.toml)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Metis is a local-first, cross-platform second-brain engine that connects an Obsidian Markdown vault to CLI AI agents. It manages vault configuration, hard privacy boundaries, out-of-vault SQLite FTS5 indexing, lifecycle hooks, SHA-256 optimistic-locking note edits, approval-gated proposals, lossless compaction, deterministic maintenance, and read-only diagnostics using the Python 3.11+ standard library only.

## Design Principles

- **Engine != Vault:** Metis code lives in this repository; your notes stay in your local Obsidian vault as plain Markdown.
- **Zero External Dependencies:** Pure Python `>=3.11` standard library across Windows, macOS, and Linux (`dependencies = []`). No API keys or mandatory background daemons.
- **Config-Driven Paths (`config.toml`):** Every folder (`mind`, `stream`, `wiki`, `inbox`, `projects`, `areas`, `archive`, `private`), core file, privacy exclusion, retrieval budget, and compaction threshold is resolved from `config.toml` via `VaultConfig`.
- **Fail-Closed Privacy Boundary (`PrivacyGuard`):** Notes under `paths.private`, `privacy.exclude_paths`, hidden dot-paths (`.obsidian/`, `.git/`, etc.), or Markdown files with `visibility: private` frontmatter never enter hooks, FTS5 indexing, search, `lint`, `compact`, `distill`, or `maintain`.
- **Out-of-Vault Runtime State:** Derived state—SQLite FTS5 (`search.sqlite3`) and the distillation cursor (`distill-state.json`)—is stored outside your vault (`%LOCALAPPDATA%\metis` on Windows, `~/Library/Application Support/metis` on macOS, `$XDG_STATE_HOME/metis` or `~/.local/state/metis` on Linux; overridable via `METIS_STATE_DIR`).
- **Harness-Agnostic Core + Thin Adapters:** Core lifecycle logic lives in `metis/hooks.py`; client-specific adapters live under `metis/adapters/` (`antigravity`, `claude`, `codex`, `hermes`, `plain`).
- **Git Optional:** Vaults work as plain local folders by default (`metis init --git` is opt-in), and `stop` hooks append to per-device stream files (`stream/YYYY-MM-DD-<device>.md`, customizable via `METIS_DEVICE_ID`).

## Installation

Install directly from GitHub with your preferred tool (Python 3.11+ required):

```bash
# Recommended isolated CLI installs
pipx install git+https://github.com/akitass/metis.git
# or
uv tool install git+https://github.com/akitass/metis.git

# Or with pip
pip install git+https://github.com/akitass/metis.git
```

For local development from a cloned repository:

```bash
pip install -e .
```

> **Isolated installs (`pipx`, `uv tool`, or a virtualenv):** By default, `metis init` and `metis setup` embed the active `sys.executable` into generated hooks so isolated installs work out of the box without `--python`. Pass `--python <path>` only if you want to override the interpreter.

## Install with an AI Agent

Paste this single-sentence prompt into Claude Code, Antigravity, Codex, or Hermes:

```text
Install and configure Metis (https://github.com/akitass/metis) for my Obsidian vault at <path-to-vault> following the agent installation rules in its README.
```

### Rules for the AI Agent

1. **Never clone the Metis repository inside the user's Obsidian vault.** Install Metis as a CLI package via `pipx install git+https://github.com/akitass/metis.git` (or `uv tool install git+https://github.com/akitass/metis.git` / `pip install git+https://github.com/akitass/metis.git`).
2. **Always pass `--non-interactive`** so the terminal never hangs waiting on `input()`. For an existing Obsidian vault, preview first without modifying any files:
   `metis init --vault <path> --adopt --dry-run --non-interactive --adapter <client>`
3. **Wait for user approval**, then run the command without `--dry-run` (omit `--adopt` for a brand-new vault).
4. **Verify health** with `metis doctor --vault <path> --strict --json` and confirm `"ok": true`. On the first conversation, if `mind/profile.md` (or the configured profile file) is empty, run a brief 3–4 question onboarding chat to populate user preferences.

## Quickstart

### New Vault

```bash
metis init --vault /path/to/my-brain --adapter all
metis maintain --vault /path/to/my-brain --strict
metis doctor --vault /path/to/my-brain --strict
```

Non-interactive initialization (installs only `antigravity` by default unless `--adapter` is specified):

```bash
metis init --vault /path/to/my-brain --non-interactive --name MyBrain --language en --adapter codex
```

### Existing Obsidian Vault (Zero-Destructive Adoption)

Preview discovered folder mappings and planned changes without writing a single byte:

```bash
metis init --vault /path/to/existing-vault --adopt --dry-run
```

Apply non-destructively (preserves `.obsidian/`, all existing notes, and integrates existing `AGENTS.md`/`CLAUDE.md` via `<!-- metis:start --> ... <!-- metis:end -->` markers):

```bash
metis init --vault /path/to/existing-vault --adopt --adapter claude codex
metis maintain --vault /path/to/existing-vault --strict
```

## Supported Agent Adapters

| Adapter | Vault Artifacts Written | Events / Bridge |
| --- | --- | --- |
| `antigravity` | `.agents/hooks.json` | `SessionStart`, `PreInvocation`, `Stop` |
| `claude` | `.claude/settings.json` | `SessionStart`, `UserPromptSubmit`, `Stop` |
| `codex` | `.codex/hooks.json`, `.codex/config.toml` (`[features] hooks = true`) | `SessionStart`, `UserPromptSubmit`, `Stop` |
| `hermes` | `.hermes/skills/metis-memory/SKILL.md`, `.hermes/hooks/metis-memory/HOOK.yaml`, `.hermes/hooks/metis-memory/handler.py` | `SKILL.md` CLI bridge (`metis hook ... --adapter hermes`) + Gateway events (`session:start`, `agent:end`, `session:end`). Never writes `~/.hermes/` or invents a JSON hook file. |
| `plain` | None (CLI runtime adapter only) | Generic `{"context": ...}` JSON contract for custom scripts and runners |

## Sample Output (`metis maintain` & `metis doctor`)

Captured from a clean-venv smoke vault (paths anonymized):

```text
$ metis maintain --vault /path/to/my-brain --strict
Metis Maintain [OK]
Vault: /path/to/my-brain

1. FTS5 Index: synced 8 notes (+8 added, ~0 updated, -0 removed, =0 unchanged)
2. Compaction: nothing to archive (within configured thresholds)
3. Doctor Audit [OK]: 0 error(s), 0 warning(s), privacy_leaks=0
4. Queue & Distillation Summary:
   - Inbox pending: 0
   - Proposals awaiting approval: 0
   - Distill needed: no (pending sources: 0 inbox, 0 stream; last distilled: never)
```

```text
$ metis doctor --vault /path/to/my-brain --strict
Metis Doctor [OK]
Vault: /path/to/my-brain (8 public notes scanned)

1. Config & State Boundary [OK]
   - config.toml: present (/path/to/my-brain/config.toml)
   - runtime_state_dir: /var/state/metis/vaults/my-brain-b89a5ccec9ec (outside vault: yes)
2. Harness Hooks [OK]
   - antigravity: installed (events: SessionStart, PreInvocation, Stop; python import: ok)
   - claude: installed (events: SessionStart, UserPromptSubmit, Stop; python import: ok)
   - codex: installed (events: SessionStart, UserPromptSubmit, Stop; python import: ok; features.hooks: enabled)
   - hermes: installed (events: session:start, agent:end, session:end; python import: ok)
3. Search Index (FTS5) [OK]
   - db_path: /var/state/metis/vaults/my-brain-b89a5ccec9ec/search.sqlite3
   - documents: 8, fts_rows: 8, public_notes: 8
   - sync: missing=0, outdated=0, extra=0
4. Memory Hygiene [OK]
   - archive_dir: 04-archive/compacted
   - mind_overflows: 0, old_stream_logs: 0
5. Vault Lint & Proposals [OK]
   - inbox pending: 0
   - proposals awaiting approval: 0
   - broken wikilinks: 0
   - wiki index: OK (0 pages indexed)
```

## CLI Reference

All commands accept `--vault <path>`. Most commands auto-discover the vault root upward via `config.toml` and support `--strict` (exit code `2` if `config.toml` is missing); `metis init` defaults `--vault` to the current directory, and `metis init` / `metis hook` do not take `--strict`.

| Command | Purpose | Key Flags |
| --- | --- | --- |
| `metis init` | Bootstrap a new vault or adopt an existing Obsidian vault (`--adopt`, `--dry-run`) | `--vault`, `--non-interactive`, `--name`, `--assistant`, `--language`, `--user`, `--focus`, `--style`, `--adapter {antigravity,claude,codex,hermes,all,none}`, `--python`, `--adopt`, `--dry-run`, `--git`, `--force`, `--json` |
| `metis setup` | Install harness adapter configs, warm FTS5 index, and probe Python `import metis` | `--vault`, `--adapter {antigravity,claude,codex,hermes,all}`, `--python`, `--no-index`, `--strict`, `--json` |
| `metis maintain` | Deterministic zero-LLM maintenance (`index` -> `compact` -> `doctor` -> distill queue summary) | `--vault`, `--dry-run`, `--no-python-probe`, `--strict`, `--json` |
| `metis schedule` | Read-only copy-paste scheduler templates (never modifies OS schedulers or `~/.hermes/`) | `--format {hermes,cron,windows,launchd}`, `--time`, `--vault`, `--python`, `--strict`, `--json` |
| `metis config` | Print resolved vault paths, vault metadata, and out-of-vault runtime paths as JSON | `--vault`, `--strict` |
| `metis index` | Build or incrementally sync the out-of-vault SQLite FTS5 index | `--vault`, `--strict`, `--rebuild`, `--json` |
| `metis search [query]` | Tiered retrieval (`wiki/index.md` catalog or SQLite FTS5 within token budget) | `--vault`, `--strict`, `--mode {auto,fts,index}`, `--max-tokens`, `--limit`, `--no-sync`, `--json` |
| `metis note read <path>` | Read a public Markdown note and its raw-byte `sha256` and byte size | `--vault`, `--strict`, `--json` |
| `metis note create <path>` | Create a new public note atomically without overwriting existing files | `--content` \| `--stdin`, `--allow-protected`, `--vault`, `--strict`, `--json` |
| `metis note edit <path>` | Edit an existing public note with `--expected-sha256` optimistic locking | `--expected-sha256`, `--content` \| `--stdin` \| (`--old` + `--new`), `--allow-protected`, `--vault`, `--strict`, `--json` |
| `metis proposals list` | List proposals in `mind/proposals.md` filtered by status | `--status {pending,approved,rejected,all}`, `--vault`, `--strict`, `--json` |
| `metis proposals approve <id>` | Approve a pending proposal (`p-xxxxxxxx` or 1-based index), updating target before marking `[x]` | `--vault`, `--strict`, `--json` |
| `metis proposals reject <id>` | Reject a pending proposal without touching the target note | `--reason`, `--vault`, `--strict`, `--json` |
| `metis compact` | Losslessly archive overflowing `mind/` entries and old `stream/` logs to `04-archive/compacted/` | `--vault`, `--dry-run`, `--strict`, `--json` |
| `metis distill` (`compile`) | Emit token-budgeted distillation packet, advance cursor (`mark-done`), or queue proposals (`propose`) | `prepare` (`--all`, `--max-tokens`), `mark-done` (`--no-index`), `propose` (`--target {profile,decisions}`, `--summary`, `--rationale`, `--source`), `--vault`, `--strict`, `--json` |
| `metis lint` | 0-token structural check (inbox queue, proposals, broken `[[wikilinks]]`, `wiki/index.md` drift) | `--vault`, `--strict`, `--json`, `--fail-on-pending` |
| `metis doctor` | Read-only health audit (config boundary, adapters, FTS5 privacy audit, compaction hygiene, lint) | `--vault`, `--strict`, `--json`, `--fail-on-pending`, `--no-python-probe` |
| `metis hook session-start` | Emit `SessionStart` hot-context JSON (`stdin` payload -> `stdout` JSON, fail-open) | `--adapter {antigravity,claude,codex,hermes,plain}`, `--vault`, `--max-tokens` |
| `metis hook pre-invocation` | Emit per-turn FTS5 context JSON (`PreInvocation` / `UserPromptSubmit`, fail-open) | `--adapter {antigravity,claude,codex,hermes,plain}`, `--vault`, `--max-tokens`, `--limit`, `--no-sync` |
| `metis hook stop` | Append a lightweight per-device `stream/` checkpoint (`stdout`: `{}`, fail-open) | `--adapter {antigravity,claude,codex,hermes,plain}`, `--vault` |
| `metis hook install` | Non-destructively write harness adapter files into a vault | `--adapter {antigravity,claude,codex,hermes,all}`, `--vault`, `--python`, `--json` |

### Common Examples

```bash
# Preview maintenance with zero disk or SQLite writes
metis maintain --dry-run --json

# Generate a read-only Hermes cron template for 03:00 daily maintenance + conditional distill
metis schedule --format hermes --time 03:00

# Generate a read-only Windows Task Scheduler (schtasks) or macOS launchd template
metis schedule --format windows --time 03:00
metis schedule --format launchd --time 03:00

# Read and edit a note safely with SHA-256 optimistic locking
metis note read wiki/architecture.md --json
metis note edit wiki/architecture.md --expected-sha256 <sha256> --old "v0.2" --new "v0.3"

# Review and approve queued profile/decisions proposals
metis proposals list
metis proposals approve 1
```

## Security & Data Integrity Model

- **Fail-Closed Privacy Boundary (`PrivacyGuard`):** Rejects paths escaping the vault, symlinks/junctions pointing outside the vault or into private/hidden paths, unreadable non-UTF-8 files, configured private folders, and private frontmatter visibility. `metis doctor` opens SQLite databases strictly with `?mode=ro` URI mode and audits both `documents` and `documents_fts` for leaked private, hidden, or escaped paths.
- **Protected Core Notes & Proposals Workflow:** Core files (`mind/profile.md` and `mind/decisions.md`, or configured equivalents) are protected against direct writes by automated distillation and `metis note create|edit` unless explicitly overridden with `--allow-protected`. Updates queue in `mind/proposals.md` and apply crash-safely via `metis proposals approve`.
- **Raw-Byte SHA-256 Optimistic Locking (`metis/writer.py`):** `metis note edit` verifies raw-byte SHA-256 before writing, preserves CRLF/LF on targeted edits, and rejects stale writes with `ConflictError`.
- **Atomic File Operations (`metis/_io.py`):** Writes go through same-directory temporary files, `os.fsync`, and atomic `os.replace`; new note creation uses exclusive semantics so existing files are never clobbered.
- **Read-Only Guarantees:** `metis doctor`, `metis schedule`, `metis maintain --dry-run`, `metis compact --dry-run`, and `metis init --dry-run` never mutate vault files, SQLite databases, OS schedulers, or `~/.hermes/`. `metis doctor` validates Hermes `handler.py` strictly via `ast.parse` without executing user code.
- **Fail-Open UTF-8 Hooks:** Hook endpoints fail open (`{}` with exit code `0`) on malformed stdin or config errors and emit ASCII-escaped JSON so Windows/POSIX pipe encodings never break agent sessions.

## Inspirations / Prior Art

Metis is built from first principles, informed by ideas from:

- **Andrej Karpathy — *LLM Wiki*** (compiled, interlinked personal Markdown knowledge base maintained alongside raw notes)
- ***Hermes Agent*** (persistent personal assistant memory, procedural skills, and multi-environment continuity)
- ***AvenoxBeyin*** (early local second-brain workflow experimentation)

## License

MIT — see [LICENSE](LICENSE). Contributions are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md) and [CHANGELOG.md](CHANGELOG.md).
