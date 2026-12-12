# Metis — Agent Install & Upgrade Protocol

This file is written for AI coding agents (Claude Code, Codex, Google Antigravity, Hermes Agent). A user can start a full setup or upgrade with one sentence:

```text
Read https://raw.githubusercontent.com/akitass/metis/main/INSTALL.md and set up (or upgrade) my Metis vault in this folder.
```

Follow the steps in order. Do not skip the preview steps. Talk to the user in their own language; keep commands, paths, and file names exactly as written here.

## Ground rules

- **Target folder:** the vault is the folder the user opened you in (your current working directory) unless the user names another path. Call it `<vault>` below and always pass it as `--vault "<vault>"`.
- **Never clone this repository into the vault.** Metis is installed as a CLI package outside the vault.
- **Never delete, move, or rewrite user notes.** Every Metis command below is non-destructive; use `--dry-run` first whenever this protocol says so.
- **Always pass `--non-interactive` to `metis init`** so it never waits for terminal input.
- **Adapter:** use the one that matches you: Claude Code → `claude`, Codex → `codex`, Google Antigravity → `antigravity`, Hermes Agent → `hermes`. Call it `<client>` below.
- **Install first, interview last.** Finish **all** installation steps (Steps 1-4: install, vault files, adapter setup, and `metis doctor --strict`) before you ask the user any onboarding or introduction question. `metis init` creates an `AGENTS.md` and an empty profile file; the first-run introduction described in that `AGENTS.md` does **not** apply during installation. Do not start it mid-install: it happens once, in Step 5.
- **Stop and report** if a command exits with a non-zero code you cannot explain. Do not improvise workarounds that edit files by hand.

## Step 1 — Check Python and install Metis

1. Check for Python 3.11 or newer: run `python --version` (on Windows also try `py -3 --version`; on macOS/Linux also try `python3 --version`). If no 3.11+ interpreter exists, stop and ask the user to install Python 3.11+ from https://www.python.org/downloads/.
2. If `metis --version` already works, upgrade it with the same tool it was installed with (`pipx upgrade metis`, `uv tool upgrade metis`, or `<python> -m pip install --upgrade git+https://github.com/akitass/metis.git`).
3. Otherwise install it with the first available option:
   - `pipx install git+https://github.com/akitass/metis.git`
   - `uv tool install git+https://github.com/akitass/metis.git`
   - `<python> -m pip install git+https://github.com/akitass/metis.git`
4. Confirm with `metis --version`. If `metis` is not on `PATH`, use `<python> -P -m metis` everywhere below.

## Step 2 — Detect the folder type

Inspect `<vault>` read-only and pick exactly one case:

| Case | How to recognize it | Go to |
| --- | --- | --- |
| **A. Existing Metis vault** | `<vault>/config.toml` exists and contains a `[vault]` or `[paths]` table | Step 3A |
| **B. Existing Obsidian / Markdown vault** | No Metis `config.toml`, but `<vault>/.obsidian/` exists or the folder contains `.md` files | Step 3B |
| **C. Empty folder** | No `config.toml`, no `.obsidian/`, and no `.md` files (hidden files such as `.git/` do not count) | Step 3C |

If `config.toml` exists but has no `[vault]` / `[paths]` table, it belongs to another tool: stop and ask the user before continuing.

## Step 3A — Upgrade an existing Metis vault

1. Preview: `metis upgrade --vault "<vault>" --dry-run`
2. Summarize the planned changes for the user (config keys to add, hook files to refresh, whether a guide template update is available). Nothing has been written yet.
3. After the user agrees, run `metis upgrade --vault "<vault>"`.
   - It appends only missing `config.toml` keys (existing values are never changed), refreshes Metis hook entries of already-installed adapters (other hooks are kept), syncs the search index, and runs a health check.
   - To add your own adapter if it is missing, append `--adapter <client>`.
4. If the report says `AGENTS.md` or `CLAUDE.md` has a template update available, ask the user whether to refresh it. Only on a yes, run `metis upgrade --vault "<vault>" --refresh-guides`. The previous files are archived first as `guides-backup-<timestamp>/AGENTS.md.bak` / `CLAUDE.md.bak` under the vault's archive folder.

## Step 3B — Adopt an existing Obsidian vault

1. Preview: `metis init --vault "<vault>" --adopt --dry-run --non-interactive --adapter <client>`
2. Show the user the discovered folder mappings and the files that would be created. Existing notes, `.obsidian/`, and existing `AGENTS.md` / `CLAUDE.md` content are preserved (Metis adds a marked block instead of overwriting).
3. After the user agrees, run the same command without `--dry-run`.

## Step 3C — Create a new vault

1. Run: `metis init --vault "<vault>" --non-interactive --adapter <client> --language <code>`
   - `<code>` is the language the user is writing to you in (for example `en` or `tr`). Do not ask for it.
2. Do not ask for names, focus, or style yet, even though the new profile file is empty and the new `AGENTS.md` mentions an introduction. Continue with Step 4.

## Step 4 — Verify the installation

1. Make sure the adapter is set up: the output of Step 3 must list the hook file for `<client>`. If it does not, run `metis setup --vault "<vault>" --adapter <client>`.
2. Run `metis doctor --vault "<vault>" --strict`.
   - Exit code `0` means healthy. If it reports issues, show them to the user verbatim and stop. Do not start onboarding on a broken install.
   - A warning that the search index could not be built in a sandbox is not fatal: the index builds on the next session start, or the user can run `metis index --vault "<vault>"` in their own terminal.

## Step 5 — Onboarding questions (only after `metis doctor --strict` passes, only when the profile is empty)

Find the profile file: it is `<paths.mind>/<mind_files.profile>` from `<vault>/config.toml` (`mind/profile.md` by default; never assume the default if the config says otherwise). If it has content, skip this step and never re-interview the user.

If it is empty or missing, ask **at most 3 short questions in the user's language**, in one message:

1. How should I address you, and would you like to give your assistant a name?
2. What is your main focus right now (work, projects, studies)?
3. How do you prefer me to communicate (for example: brief and direct, detailed, casual)?

The profile is a protected file, so never write it directly. Queue each answer with `metis proposals add --vault "<vault>" --target profile --summary "<one fact>" --quote "<the user's own words>"` (the `profile` shorthand resolves the configured path). Show the queued items with `metis proposals list --vault "<vault>"`, and approve them with `metis proposals approve <id> --vault "<vault>"` only after the user confirms. If the user names the assistant, also set `name` under `[assistant]` in `<vault>/config.toml`. Record only what the user said; never add guesses. This replaces the `AGENTS.md` first-run introduction, so do not repeat it.

## Step 6 — Final checklist and setup receipt

1. Confirm every item, in this order:
   - [ ] `metis --version` works.
   - [ ] The vault files exist and the `<client>` hook file is installed.
   - [ ] `metis doctor --vault "<vault>" --strict` exited with code `0`.
   - [ ] Only after all of the above: onboarding questions asked, or skipped because the profile already has content or the user declined.
2. Print a short receipt in the user's language, using this structure:

```text
Metis setup receipt
- Vault:        <vault>
- Action:       new vault | adopted Obsidian vault | upgraded Metis vault
- Metis:        <output of metis --version>
- Client hooks: <client> (<hook file path>)
- Profile:      filled | skipped by user | already present
- Health:       metis doctor --strict -> OK
- Next step:    open a new <client> session in this folder
```

3. Optionally mention that existing ChatGPT / Claude / Gemini memory can be migrated safely with `metis migrate-prompt --vault "<vault>" --source <chatgpt|claude|gemini>`, which prints a two-step copy-paste prompt and never writes files.
