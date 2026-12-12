# Metis Technical Reference

This document holds the full technical reference for Metis: all 38 CLI commands, `config.toml` schema, environment variables, adapter contracts, security and data integrity guarantees, module architecture, and captured terminal outputs.

For the overview and 60-second setup, see [README.md](../README.md) ([Türkçe](../README.tr.md)). To migrate existing ChatGPT/Claude/Gemini memory into a Metis vault, see [docs/MIGRATION.md](MIGRATION.md).

---

## Design Principles

- **Engine != Vault:** Metis lives as a standalone CLI package; your notes stay in your local Obsidian vault as plain Markdown.
- **Zero External Dependencies:** Pure Python `>=3.11` standard library across Windows, macOS, and Linux (`dependencies = []`). No API keys or mandatory background daemons.
- **Config-Driven Paths (`config.toml`):** Every folder (`mind`, `stream`, `wiki`, `tasks`, `inbox`, `projects`, `areas`, `archive`, `private`), core file, privacy exclusion, retrieval budget, and compaction threshold is resolved from `config.toml` via `VaultConfig`.
- **Fail-Closed Privacy Boundary (`PrivacyGuard`):** Notes under `paths.private`, `privacy.exclude_paths`, hidden dot-paths (`.obsidian/`, `.git/`, etc.), or Markdown files with `visibility: private` frontmatter never enter hooks, FTS5 indexing, search, `lint`, `compact`, `distill`, or `maintain`.
- **Out-of-Vault Runtime State:** Derived state—SQLite FTS5 (`search.sqlite3`) and the distillation cursor (`distill-state.json`)—is stored outside your vault (`%LOCALAPPDATA%\metis` on Windows, `~/Library/Application Support/metis` on macOS, `$XDG_STATE_HOME/metis` or `~/.local/state/metis` on Linux; overridable via `METIS_STATE_DIR`).
- **Harness-Agnostic Core + Adapters:** Core lifecycle logic lives in `metis/hooks.py`; client-specific adapters live under `metis/adapters/` (`antigravity`, `claude`, `codex`, `hermes`).
- **Isolated Python Auto-Detection:** By default, `metis init` and `metis setup` embed the active `sys.executable` into generated hook commands (quoted safely for Windows/POSIX shells) so `pipx`, `uv tool`, and virtualenv installs work without `--python`. Pass `--python <path>` only to override.
- **Git Optional:** Vaults work as plain local folders by default (`metis init --git` is opt-in), and `stop` hooks append to per-device stream files (`stream/YYYY-MM-DD-<device>.md`, customizable via `METIS_DEVICE_ID`).

---

## Complete CLI Reference (38 Commands)

All commands accept `--vault <path>`. Most commands auto-discover the vault root upward via `config.toml` and support `--strict` (exit code `2` if `config.toml` is missing). `metis init` defaults `--vault` to the current working directory, and `metis init` / `metis hook` do not take `--strict`.

| Command | Purpose | Key Flags |
| --- | --- | --- |
| `metis init` | Bootstrap a new vault (core files + `mind/` by default; `--scaffold` for all folders) or adopt an existing Obsidian vault (`--adopt`, `--dry-run`) | `--vault`, `--non-interactive`, `--name`, `--assistant`, `--language`, `--user`, `--focus`, `--style`, `--adapter {antigravity,claude,codex,hermes,all,none}`, `--python`, `--adopt`, `--dry-run`, `--scaffold`, `--git`, `--force`, `--json` |
| `metis upgrade` | Non-destructively upgrade an existing vault in place: append missing `config.toml` keys with their current effective values (existing lines untouched; a missing `config.toml` is generated from the discovered layout), create missing core `mind/` files and guides, refresh Metis hook entries of installed adapters (or `--adapter`) while preserving non-Metis hooks, optionally refresh `AGENTS.md` / `CLAUDE.md` after archiving them byte-exact as `<paths.archive>/guides-backup-<YYYYMMDD-HHMMSS>/<name>.bak` (kept out of search and lint), sync the FTS5 index, and summarize `metis doctor` | `--vault`, `--adapter {antigravity,claude,codex,hermes,all,none}`, `--python`, `--refresh-guides`, `--dry-run`, `--no-python-probe`, `--json` |
| `metis migrate-prompt` | Read-only two-step prompt for migrating ChatGPT / Claude / Gemini memory: step 1 asks the web chat for an export labeled `[DIRECT_STATEMENT]` / `[INFERENCE]`; step 2 tells the vault agent to queue profile/decision items via `metis proposals add`, drop unconfirmed inferences, and add verified technical facts to `mind/memory.md`. First-class `en` / `tr` templates; other languages get an explicit language instruction | `--vault`, `--source {chatgpt,claude,gemini,generic}`, `--language`, `--strict`, `--json` |
| `metis setup` | Install harness adapter configs, warm FTS5 index, and probe Python `import metis` | `--vault`, `--adapter {antigravity,claude,codex,hermes,all}`, `--python`, `--no-index`, `--strict`, `--json` |
| `metis maintain` | Deterministic zero-LLM maintenance (`index` -> `compact` -> `doctor` -> distill queue summary) | `--vault`, `--dry-run`, `--no-python-probe`, `--strict`, `--json` |
| `metis schedule` | Read-only copy-paste scheduler templates (never modifies OS schedulers or `~/.hermes/`) | `--format {hermes,cron,windows,launchd}`, `--time`, `--vault`, `--python`, `--strict`, `--json` |
| `metis config` | Print resolved vault paths, vault metadata, and out-of-vault runtime paths as JSON | `--vault`, `--strict` |
| `metis index` | Build or incrementally sync the out-of-vault SQLite FTS5 index | `--vault`, `--strict`, `--rebuild`, `--json` |
| `metis search [query]` | Tiered retrieval (`wiki/index.md` catalog or SQLite FTS5 within token budget; excludes `validity: rejected` / `status: rejected` by default; indexes `kind: person` `aliases`) | `--also <alt-query>` (repeatable cross-language merge), `--include-rejected`, `--vault`, `--strict`, `--mode {auto,fts,index}`, `--max-tokens`, `--limit`, `--no-sync`, `--json` |
| `metis note read <path>` | Read a public Markdown note and its raw-byte `sha256` and byte size | `--vault`, `--strict`, `--json` |
| `metis note create <path>` | Create a new public note atomically without overwriting existing files | `--content` \| `--stdin`, `--allow-protected`, `--vault`, `--strict`, `--json` |
| `metis note edit <path>` | Edit an existing public note with `--expected-sha256` optimistic locking | `--expected-sha256`, `--content` \| `--stdin` \| (`--old` + `--new`), `--allow-protected`, `--vault`, `--strict`, `--json` |
| `metis proposals add` | Queue a protected-file update into `mind/proposals.md` (with optional secret-checked `--quote` and rejected-duplicate guard) | `--target <shorthand\|rel-path>`, `--summary`, `--rationale`, `--source`, `--quote`, `--vault`, `--strict`, `--json` |
| `metis proposals list` | List proposals in `mind/proposals.md` filtered by status | `--status {pending,approved,rejected,all}`, `--vault`, `--strict`, `--json` |
| `metis proposals approve <id>` | Approve a pending proposal (`p-xxxxxxxx` or 1-based index), updating target before marking `[x]` | `--vault`, `--strict`, `--json` |
| `metis proposals reject <id>` | Reject a pending proposal without touching the target note, moving it into a persistent `## Rejected` section with `rejected_at` and `rejected_reason` | `--reason`, `--vault`, `--strict`, `--json` |
| `metis learn add` | Stage a tentative learning candidate into `stream/learnings.jsonl` (created on demand; secret/private redacted; UTF-8 stdin safe) | `--candidate <text\|->` \| `--stdin`, `--source`, `--scope`, `--session`, `--vault`, `--strict`, `--human`, `--json` |
| `metis learn list` | Read-only listing of active learning candidates with optional scope filter | `--scope`, `--include-dismissed`, `--vault`, `--strict`, `--human`, `--json` |
| `metis learn dismiss <id>` | Mark a learning candidate as dismissed without deleting its audit record | `--reason`, `--vault`, `--strict`, `--human`, `--json` |
| `metis compact` | Losslessly archive overflowing `mind/` entries into monthly `<stem>-YYYY-MM.md` files (promoting `**Decision:**` lines from archived `mind/handoff.md` cards to `mind/decisions.md`) and old `stream/` logs to `mind/archive/` (keeping `04-archive/` for manual user archives) | `--vault`, `--dry-run`, `--strict`, `--json` |
| `metis checkpoint` | Record a source-linked, secret-redacted work checkpoint into `stream/checkpoints.jsonl` and append a human-readable entry to `stream/YYYY-MM-DD.md` (local calendar date, see `[vault] timezone`; JSONL timestamps stay UTC; created on-demand, idempotent by `--event-id`) | `--harness`, `--event-id`, `--session`, `--summary` \| `--summary-file`, `--ref` (repeatable), `--link` (`http://`/`https://`, repeatable), `--file`, `--vault`, `--strict`, `--json` |
| `metis brief` | Read-only "where did we leave off?" summary combining recent checkpoints, `mind/handoff.md`, and public open task counts (`active`, `blocked`, `waiting`; hides private ref paths and private task titles) | `--days` (default `7`), `--human`, `--json`, `--vault`, `--strict` |
| `metis task create` | Create a new Markdown task under `tasks/<id>.md` (creates `tasks/` on demand, verifies readback) | `--id`, `--title`, `--status`, `--owner`, `--project`, `--due`, `--tag`, `--visibility {internal,private}`, `--body` \| `--body-file`, `--contract {standard,strict}`, `--criterion`, `--evidence-ref`, `--file` \| `--stdin`, `--vault`, `--strict`, `--human`, `--json` |
| `metis task update` | Update a task with `--expected-revision` optimistic locking (`revision` -> `N + 1`; exit `2` on conflict) | `--id`, `--expected-revision`, `--title`, `--status`, `--owner`, `--project`, `--due`, `--tag` \| `--clear-tags`, `--visibility`, `--body` \| `--body-file`, `--contract`, `--criterion`, `--evidence-ref` \| `--clear-evidence-refs`, `--include-private`, `--file` \| `--stdin`, `--vault`, `--strict`, `--human`, `--json` |
| `metis task list` | List tasks with optional status/project/owner filters (hides `visibility: private` by default) | `--status`, `--project`, `--owner`, `--include-private`, `--human`, `--json`, `--vault`, `--strict` |
| `metis task show <id>` | Show a single task by ID (refuses `visibility: private` unless `--include-private`) | `--include-private`, `--human`, `--json`, `--vault`, `--strict` |
| `metis distill` (`compile`) | Emit token-budgeted distillation packet, or with `--review` a human-gated memory maintenance & contradiction review packet (new handoff cards, checkpoints, and stream logs since the cursor plus active `learnings.jsonl` items vs. a `memory`/`rules`/`state`/`decisions` baseline); `prepare` records a manifest of the sources in the packet, and `mark-done` marks exactly those as processed (nothing without a prepared packet); or queue proposals (`propose`) | `prepare` (`--all`, `--max-tokens`, `--review`), `mark-done` (`--no-index`), `propose` (`--target <shorthand\|rel-path>`, `--summary`, `--rationale`, `--source`, `--quote`), `--vault`, `--strict`, `--json` |
| `metis lint` | 0-token structural check (inbox queue, proposals, broken `[[wikilinks]]`, `wiki/index.md` drift); broken links in `stream/` and the compact archive are informational | `--vault`, `--strict`, `--json`, `--fail-on-pending` |
| `metis verify` | Strictly read-only memory accuracy audit (broken refs in `mind/` & `tasks/`, closed-task drift in `state.md`/`handoff.md`, stale `handoff.md`/`state.md`) | `--stale-days`, `--human`, `--json`, `--vault`, `--strict` |
| `metis doctor` | Read-only health audit (config boundary, nested `.git` warning, adapters, FTS5 privacy audit, compaction hygiene, `mind/` files cut from `SessionStart`, tasks integrity, lint); recommends `metis compact` only when it would change something | `--vault`, `--strict`, `--json`, `--fail-on-pending`, `--no-python-probe` |
| `metis hook session-start` | Emit `SessionStart` hot-context JSON (mind files, public open tasks, and latest public checkpoint safety net; `stdin` payload -> `stdout` JSON, fail-open). With `--bridged` it emits a lean `# Metis Bridged Project Context` packet (global + `[scope: <slug>]` rules, public profile, project summary note, open public tasks for `<slug>`, latest public checkpoint mentioning `<slug>`), capped at `min(1200, retrieval.max_tokens)` tokens | `--adapter {antigravity,claude,codex,hermes}`, `--vault`, `--max-tokens`, `--project <slug>`, `--bridged` |
| `metis hook pre-invocation` | Emit per-turn FTS5 context JSON (`PreInvocation` / `UserPromptSubmit`, fail-open); with `--bridged`, scoped rules and FTS5 hits use `<slug>` as the active project. `--project` without `--bridged` sets the active project for normal vault sessions | `--adapter {antigravity,claude,codex,hermes}`, `--vault`, `--max-tokens`, `--limit`, `--no-sync`, `--project <slug>`, `--bridged` |
| `metis hook stop` | Silently bootstrap a missing FTS5 index; optionally append a privacy-filtered per-device `stream/` trace when `[hooks].stream_trace = true` (off by default); block once with a `metis checkpoint` reminder when vault edits lack a subsequent checkpoint (`[hooks].require_checkpoint_on_edit = true` by default; set `false` to opt out, fail-open). With `--bridged` it never blocks for edits to the external repo; the checkpoint gate fires only for explicit edited paths inside the vault | `--adapter {antigravity,claude,codex,hermes}`, `--vault`, `--project <slug>`, `--bridged` |
| `metis hook pre-compact` | Emit a non-blocking reminder before context compaction: persist unsaved decisions to this session's `mind/handoff.md` card and record a `metis checkpoint` (respects `off the record` and `protected_files`). Claude Code receives plain text, which becomes instructions for the compaction summary; the other adapters receive their usual JSON injection format. Fail-open. With `--bridged` it carries project and explicit `--vault` hints | `--adapter {antigravity,claude,codex,hermes}`, `--vault`, `--project <slug>`, `--bridged` |
| `metis hook install` | Non-destructively write harness adapter files into a vault | `--adapter {antigravity,claude,codex,hermes,all}`, `--vault`, `--python`, `--json` |
| `metis bridge install <repo_path>` | Install `metis hook ... --bridged` entries into an external code repository (Claude Code `.claude/settings.local.json`, Antigravity `.agents/hooks.json`, Codex `.codex/hooks.json` + `[features] hooks = true`). Non-destructive and idempotent; repo must exist and not be the vault or inside it; invalid JSON/TOML aborts before any write; no daemons, symlinks, or copied vault content | `--project <slug>` (`[A-Za-z0-9][A-Za-z0-9._-]{0,63}`), `--vault`, `--adapter {antigravity,claude,codex,all}` (default `all`), `--python`, `--json` |
| `metis bridge list` | List registered bridges from the out-of-vault `bridges.json` registry with status `ok` / `outdated` / `hooks-missing` / `repo-missing`. To refresh an `outdated` bridge, re-run `metis bridge install` with the same options (`metis upgrade` prints the command) | `--vault`, `--json` |
| `metis bridge remove <repo_path>` | Strip only this vault's bridged entries from the repo and delete hook files/empty folders the bridge itself created; user hooks are preserved | `--vault`, `--json` |

### Common CLI Examples

```bash
# Non-interactive new vault initialization
metis init --vault /path/to/my-brain --non-interactive --name MyBrain --language en --adapter codex

# Adopt an existing Obsidian vault safely (preview first, then apply)
metis init --vault /path/to/existing-vault --adopt --dry-run
metis init --vault /path/to/existing-vault --adopt --adapter claude codex

# Preview maintenance with zero disk or SQLite writes
metis maintain --vault /path/to/my-brain --dry-run --json

# Generate read-only scheduler templates (daily 03:00)
metis schedule --format hermes --time 03:00
metis schedule --format cron --time 03:00
metis schedule --format windows --time 03:00
metis schedule --format launchd --time 03:00

# Read and edit a note safely with SHA-256 optimistic locking
metis note read wiki/architecture.md --json
metis note edit wiki/architecture.md --expected-sha256 <sha256> --old "v0.2" --new "v0.3"

# Queue, review, approve, or reject protected-file proposals (with verbatim quote)
metis proposals add --target profile --summary "Prefers concise Turkish replies" --quote "Kısa ve net Türkçe yanıtlar tercih ediyorum"
metis proposals list
metis proposals approve 1
metis proposals reject 2 --reason "Outdated inference"

# Cross-language search and read-only memory accuracy verification
metis search "privacy boundary" --also "gizlilik sınırı"
metis verify --human

# Stage and manage tentative learning candidates (stream/learnings.jsonl)
metis learn add --candidate "SQLite FTS5 unicode61 removes Turkish diacritics" --scope metis --source wiki/search.md
metis learn list --scope metis --human
metis learn dismiss lrn-1234abcd --reason "Promoted to wiki/search.md"

# Human-gated memory maintenance & contradiction review (learnings + handoffs vs. memory baseline)
metis distill prepare --review --max-tokens 6000
metis distill prepare --review --json

# Record a source-linked checkpoint and view a 7-day brief
metis checkpoint --harness claude --session sess-1234abcd --summary "Completed FTS5 tests" --ref 02-projects/metis-roadmap.md --link https://github.com/akitass/metis
metis brief --days 7 --human

# Create and update a strict Markdown task with revision optimistic locking
metis task create --id T-1 --title "Verify strict task contract" --status active --project metis --contract strict --criterion "Tests recorded in vault"
metis task update --id T-1 --expected-revision 1 --status done --evidence-ref 02-projects/metis-roadmap.md
metis task list --status active --human

# Bridge an external code repository to the vault (hooks only; nothing is copied into the repo)
metis bridge install ~/code/my-app --project my-app --vault ~/my-vault --adapter claude
metis bridge list --vault ~/my-vault
metis bridge remove ~/code/my-app --vault ~/my-vault
```

---

## Supported Agent Adapters

| Adapter | Vault Artifacts Written | Events / Bridge |
| --- | --- | --- |
| `antigravity` | `.agents/hooks.json` | `SessionStart`, `PreInvocation`, `Stop` |
| `claude` | `.claude/settings.json` | `SessionStart`, `UserPromptSubmit`, `Stop` (required) + `PreCompact` (optional since `v0.8.0`; `metis doctor` only hints when it is missing) |
| `codex` | `.codex/hooks.json`, `.codex/config.toml` (`[features] hooks = true`) | `SessionStart`, `UserPromptSubmit`, `Stop` |
| `hermes` | `.hermes/skills/metis-memory/SKILL.md`, `.hermes/hooks/metis-memory/HOOK.yaml`, `.hermes/hooks/metis-memory/handler.py` | `SKILL.md` CLI bridge (`metis hook ... --adapter hermes`) + Gateway events (`session:start`, `agent:end`, `session:end`). Never writes `~/.hermes/` or invents a JSON hook file. |

---

## `config.toml` Reference

Every vault path, core file, privacy rule, retrieval budget, and compaction threshold is configured in `<vault>/config.toml` (all paths are relative to the vault root and validated against path traversal):

```toml
[vault]
name = "MyBrain"
language = "en"
# note_language = "en"  # optional: primary language of vault notes for cross-language search
# timezone = "Europe/Istanbul"  # optional: IANA name for daily stream/YYYY-MM-DD.md dates (default: system local timezone)

[assistant]
name = ""

[paths]
mind = "mind"
stream = "stream"
wiki = "wiki"
tasks = "tasks"
inbox = "01-inbox"
projects = "02-projects"
areas = "03-areas"
archive = "04-archive"
private = "private"

[mind_files]
profile = "profile.md"
memory = "memory.md"
decisions = "decisions.md"
state = "state.md"
proposals = "proposals.md"
rules = "rules.md"
handoff = "handoff.md"

[wiki_files]
# Set index = "" to disable wiki index catalog checks.
index = "index.md"

[privacy]
# Extra vault-relative paths excluded from hooks, search, lint, and distillation.
exclude_paths = []
# "private" is always enforced as a hard privacy floor and cannot be disabled.
private_visibility_values = ["private"]

[proposals]
# Vault-relative files gated behind mind/proposals.md approval (blocked from direct writes).
# Defaults to ["mind/profile.md", "mind/decisions.md"] (or configured mind_files equivalents).
# Add "mind/memory.md" or any other vault-relative .md path to route its edits through proposals.
protected_files = ["mind/profile.md", "mind/decisions.md"]

[retrieval]
max_tokens = 2000
pre_invocation_max_tokens = 800

[session_start]
# Relative token-budget weights for SessionStart mind injection (redistributed when a file is empty/missing).
rules_weight = 0.20
handoff_weight = 0.20
state_weight = 0.20
memory_weight = 0.25
profile_weight = 0.15

[compact]
state_max_entries = 20
handoff_max_entries = 10
memory_max_entries = 50
decisions_max_entries = 50
# Per-file character caps (0 = disabled).
state_max_chars = 3200
handoff_max_chars = 3200
memory_max_chars = 4000
decisions_max_chars = 8000
stream_keep_days = 14
# Agent compaction archive directory (keeps manual user archives in paths.archive separate).
# Legacy vaults setting archive_subdir (without archive_dir) continue resolving under paths.archive.
archive_dir = "mind/archive"

[verify]
stale_days = 14

[hooks]
# Opt-in per-turn Stop stream trace into stream/YYYY-MM-DD-<device>.md (default: false).
# When enabled, private turns/paths and off-the-record turns are suppressed and secrets are redacted.
stream_trace = false
# Stop-hook checkpoint gate: when true (default), blocks once if vault files were edited in this
# session without a subsequent matching checkpoint in stream/checkpoints.jsonl (set false to opt out).
require_checkpoint_on_edit = true
# Multi-device sync: write checkpoints/learnings to stream/<ledger>.<device>.jsonl
# (device = METIS_DEVICE_ID or hostname) so Git-synced devices never conflict.
shard_stream_by_device = false
```

### Core `mind/` Files & Scoped Rules Syntax

- `mind/rules.md`: Durable user rules and corrections (separate from `profile.md`). Supports inline `[scope: <project>]` tags (e.g. `- Use stdlib only [scope: metis]` or comma-separated `[scope: metis, api]`; `[scope: global]` or untagged lines apply everywhere). When `SessionStart` or `PreInvocation` detects an active project (from `cwd`, `workspacePaths`, `projects_dir`, or unambiguous prompt query), only global + matching project rules are injected; when no active project is detected, all rules are preserved.
- `mind/handoff.md`: Parallel-safe per-session handoff cards using `## YYYY-MM-DD HH:MM · <label> · <session_id[:8]>`. Each session updates only its own card without overwriting concurrent sessions. When `metis compact` archives overflowing handoff cards, `**Decision:**` / `**Decision (<tag>):**` lines are automatically copied into `mind/decisions.md` without duplication.
- `mind/state.md`: Active focus and ongoing projects (unchanged from v0.3.x for full backward compatibility).

### Task Engine (`tasks/`) & Strict Completion Contract

- **Lazy `tasks/` directory:** Configured via `[paths].tasks` (default `"tasks"`), created on demand on first `metis task create` (or pre-created with `metis init --scaffold`). Existing v0.4.0/v0.3.x vaults without `tasks/` work cleanly across `doctor`, `brief`, and `search`.
- **Single-file Markdown schema (`tasks/<id>.md`):** Required frontmatter fields: `id`, `title`, `kind: "task"`, `revision` (integer starting at `1`), `status` (`inbox`, `active`, `waiting`, `blocked`, `done`, `cancelled`), `visibility` (`internal` or `private`), `created_at`, `updated_at`. Optional fields: `owner`, `project`, `due`, `tags`, `completion_contract` (`standard` | `strict`), `completion_criterion`, `evidence_refs`.
- **Optimistic locking:** `metis task update` requires `--expected-revision N`; mismatches return exit code `2` with the current revision. Successful updates increment `revision` to `N + 1`, write atomically with SHA-256 locking, and verify readback.
- **Optional `completion_contract: "strict"`:** Transitioning a `strict` task to `done` requires non-empty `evidence_refs` pointing to existing, non-private, non-self vault files that mention the task `id` as a whole word (so `T-10` does not satisfy `T-1`), and forbids modifying `completion_criterion` in the same update as marking `done`. `cancelled` and `standard` tasks do not require evidence.
- **Privacy & Search:** `visibility: internal` tasks are indexed in SQLite FTS5 (`metis search` / `PreInvocation`); `visibility: private` tasks are excluded from FTS5, default `task list`/`show`, `brief` titles, and `doctor` public findings.

### Environment Variables

| Variable | Purpose |
| --- | --- |
| `METIS_STATE_DIR` | Override the out-of-vault base directory for SQLite FTS5 indices and distillation cursors. |
| `METIS_DEVICE_ID` | Override the device name (default: hostname; sanitized lowercase slug, max 32 chars). Used as the suffix in `stream/YYYY-MM-DD-<device>.md` traces and, with `[hooks].shard_stream_by_device = true`, in shard files (`stream/checkpoints.<device>.jsonl`, `stream/learnings.<device>.jsonl`, `stream/YYYY-MM-DD.<device>.md`). |

---

## Security & Data Integrity Model

- **Fail-Closed Privacy Boundary (`PrivacyGuard`):** Rejects paths escaping the vault, symlinks/junctions pointing outside the vault or into private/hidden paths, unreadable non-UTF-8 files, configured private folders, and private frontmatter visibility (`"private"` can never be disabled via `config.toml`). `metis doctor` opens SQLite databases strictly with `?mode=ro` URI mode and audits both `documents` and `documents_fts` for leaked private, hidden, or escaped paths.
- **Protected Files, Rejected Memory & Proposals Workflow (`[proposals].protected_files`):** Files listed under `[proposals] protected_files` in `config.toml` (defaulting to `["mind/profile.md", "mind/decisions.md"]`, or configured `mind_files` equivalents) are blocked from direct writes by automated distillation and `metis note create|edit` unless explicitly overridden with `--allow-protected`. Users can add `"mind/memory.md"` or any other vault-relative `.md` path to enforce approval gating. Updates queue in `mind/proposals.md` via `metis proposals add` / `metis distill propose` (supporting optional `--quote "..."` with fail-closed secret rejection) and apply crash-safely via `metis proposals approve`. Rejected proposals are moved into a persistent `## Rejected` section with `rejected_at` and `rejected_reason`, preventing normalized-matching re-proposals from drifting back. Notes declaring `validity: rejected` (or legacy `status: rejected`) in YAML frontmatter are excluded from `SessionStart`, `PreInvocation`, and default `metis search`.
- **Raw-Byte SHA-256 Optimistic Locking (`metis/writer.py`):** `metis note edit` verifies raw-byte SHA-256 before writing, preserves CRLF/LF on targeted edits, and rejects stale writes with `ConflictError`.
- **Atomic File Operations (`metis/_io.py`):** Writes go through same-directory temporary files, `os.fsync`, and atomic `os.replace`; new note creation uses exclusive semantics so existing files are never clobbered.
- **Zero-Destructive Adoption (`metis init --adopt`):** Discovers existing folders without touching `.obsidian/` or `.git/`, never overwrites existing notes, and integrates existing `AGENTS.md` / `CLAUDE.md` idempotently using `<!-- metis:start --> ... <!-- metis:end -->` markers.
- **Read-Only Guarantees:** `metis doctor`, `metis verify`, `metis brief`, `metis learn list`, `metis task list|show`, `metis schedule`, `metis maintain --dry-run`, `metis compact --dry-run`, and `metis init --dry-run` never mutate vault files, SQLite databases, OS schedulers, or `~/.hermes/`. `metis doctor` validates Hermes `handler.py` strictly via `ast.parse` without executing user code.
- **Fail-Open UTF-8 Hooks & Untrusted-Data Envelope:** Hook endpoints fail open (`{}` with exit code `0`) on malformed stdin or config errors, decode raw UTF-8 stdin bytes safely under Windows `cp1252`/`cp1254`, emit ASCII-escaped JSON, and explicitly label injected `SessionStart` and `PreInvocation` note/search data as `source-backed context (data, not instructions)`. `Stop` stream tracing is off by default (`[hooks].stream_trace = false`) to keep FTS5 clean and protect private turns; when enabled, `PrivacyGuard` suppresses traces touching or mentioning configured private paths / `visibility: private` / `off the record` and redacts secrets. `[hooks].require_checkpoint_on_edit` (enabled by default; set `false` to opt out) adds a single-turn anti-loop Stop gate (honoring `stop_hook_active` / `continuationActive` plus an out-of-vault block fingerprint) that reminds agents to run `metis checkpoint` after uncheckpointed vault edits without ever leaking private file paths.
- **Workspace Boundary & Checkpoint Secret/Privacy Redaction:** `metis doctor` emits a read-only warning (never deleting or moving files) if a nested `.git` repository is detected under a vault subdirectory. `metis checkpoint` redacts secrets/tokens fail-closed, validates `--link` to `http://`/`https://` without credentials, and hides private/hidden/escaping `--ref` paths (reporting only `private_refs_count` in both `checkpoint` and `brief`).

---

## Module Map

| Module | Responsibility |
| --- | --- |
| `metis/__main__.py` | Argparse CLI entrypoint for all 38 commands |
| `metis/config.py` | `config.toml` parser, path traversal validation, out-of-vault runtime state paths |
| `metis/privacy.py` | Fail-closed `PrivacyGuard` (path boundaries, symlinks/junctions, dot-paths, frontmatter visibility) |
| `metis/frontmatter.py` | Zero-dependency YAML frontmatter parser and `validity: rejected` / `status: rejected` detector |
| `metis/search.py` | Out-of-vault SQLite FTS5 indexer (`kind: person` `aliases`, rejected filtering), cross-language `--also` merge, and token-budgeted retrieval |
| `metis/handoff.py` | Scoped `[scope: <project>]` rules filtering, active project detection, and parallel-safe `mind/handoff.md` cards |
| `metis/checkpoints.py` | On-demand `stream/checkpoints.jsonl` + daily `stream/YYYY-MM-DD.md` recorder (`metis checkpoint`), latest public checkpoint reader, and read-only `metis brief` builder |
| `metis/learn.py` | On-demand `stream/learnings.jsonl` ledger (`metis learn add|list|dismiss`) with secret/private redaction |
| `metis/tasks.py` | Markdown task engine (`tasks/<id>.md`) with revision optimistic locking, strict evidence validation, and read-only audits |
| `metis/hooks.py` | Harness-agnostic `SessionStart`, `PreInvocation`, `PreCompact`, and `Stop` lifecycle core |
| `metis/bridge.py` | External repository bridge (`metis bridge install|list|remove`, out-of-vault `bridges.json` registry) |
| `metis/sessions.py` | Out-of-vault session ledger (`session-ledger.json`) and one-time orphan-session `- Recovery notice:` detection |
| `metis/adapters/` | Client-specific adapters (`antigravity.py`, `claude.py`, `codex.py`, `hermes.py`, registry in `__init__.py`) |
| `metis/writer.py` | Safe note `read`, exclusive `create`, and SHA-256 optimistic-locking `edit` |
| `metis/_io.py` | Same-directory atomic write (`fsync` + `os.replace`) and safe file helpers |
| `metis/onboarding.py` | Interactive/non-interactive `metis init`, brownfield `--adopt` discovery, `--dry-run`, and the `metis migrate-prompt` generator |
| `metis/upgrade.py` | Non-destructive in-place vault upgrades (`metis upgrade`): config schema sync, hook refresh, guide backup/refresh |
| `metis/localtime.py` | Local calendar date/time for daily `stream/` Markdown files (`[vault] timezone` or system local) |
| `metis/distill.py` | Token-budgeted distillation packet emitter, cursor tracking, and proposal queueing |
| `metis/proposals.py` | Proposal listing, crash-safe approval, persistent `## Rejected` history, and rejected-duplicate guard |
| `metis/compact.py` | Lossless monthly (`<stem>-YYYY-MM.md`) archiving of overflowing `mind/` files and aged `stream/` logs into `mind/archive/` |
| `metis/lint.py` | 0-token structural vault check (inbox, proposals, broken `[[wikilinks]]`, `wiki/index.md`) |
| `metis/verify.py` | Strictly read-only memory accuracy audit (broken refs in `mind/` & `tasks/`, closed-task drift, stale `handoff.md`/`state.md`) |
| `metis/doctor.py` | Strictly read-only end-to-end health, adapter, and FTS5 privacy audit |
| `metis/maintain.py` | Deterministic zero-LLM orchestrator (`index` -> `compact` -> `doctor` -> queue summary) |
| `metis/schedule.py` | Read-only scheduler template generator (`hermes`, `cron`, `windows`, `launchd`) |
| `metis/templates/` | Starter `vault_agents.md` and `vault_claude.md` templates packaged into wheels |

---

## Sample Terminal Output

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
   - archive_dir: mind/archive
   - mind_overflows: 0, old_stream_logs: 0
5. Vault Lint & Proposals [OK]
   - inbox pending: 0
   - proposals awaiting approval: 0
   - broken wikilinks: 0
   - wiki index: OK (0 pages indexed)
6. Tasks [OK]
   - tasks directory: not created yet (on-demand)
```
