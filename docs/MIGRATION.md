# Migrating Existing AI Chat Memory into Metis

This guide helps you move personal context you have already built up in **ChatGPT**, **Claude**, or **Gemini** into your local Metis vault in a few short Q&A turns — with zero external API keys, zero custom scripts, and full control over what becomes durable memory.

---

## Before You Start (Privacy Checklist)

- **Never copy secrets:** Remove passwords, API keys, tokens, banking details, or private keys before pasting anything into your vault.
- **Keep sensitive notes private:** Put confidential personal material inside `private/` (or add `visibility: private` in YAML frontmatter) so it never enters hooks, search, `verify`, or distillation.
- **Separate facts from guesses:** Chat apps often mix direct statements with inferences. Review each item before approving it into `mind/profile.md` or `mind/decisions.md`.

---

> **Fastest path:** run `metis migrate-prompt --source chatgpt` (or `claude`, `gemini`, `generic`; add `--language tr` for Turkish). It prints both prompts below, tailored to your vault's `config.toml` paths and `protected_files`, and never writes to disk. The manual prompts in this guide remain a valid alternative.

## Step 1 — Export a Structured Summary from Your Current Chat App

Open **ChatGPT**, **Claude**, or **Gemini** and paste this prompt:

```text
Please summarize everything you currently remember about me so I can migrate my personal context into my local Markdown vault.

Organize the output into these five sections:
1. Profile & Communication Style (how I work, tone preferences, languages)
2. Active Projects & Focus Areas (what I am building or working on right now)
3. Key Decisions & Constraints (durable technical, workflow, or personal decisions)
4. Recurring Rules & Corrections (things I repeatedly ask you to do or avoid)
5. People & Collaborators (names, aliases/nicknames, and brief context — no sensitive personal data)

Important rules:
- Explicitly label every item as either [DIRECT STATEMENT] (something I told you explicitly) or [INFERENCE] (something you inferred from patterns).
- Keep items concise and bulleted.
- Omit any secrets, credentials, passwords, or highly sensitive private details.
```

Read through the reply and delete anything inaccurate, outdated, or overly sensitive.

---

## Step 2 — Import into Metis via Short Q&A Rounds

Open your Metis-connected CLI agent (**Claude Code**, **Codex**, **Antigravity**, or **Hermes**) inside your vault, paste the cleaned export, and add this prompt:

```text
I am migrating my existing AI memory into this Metis vault. Let's process the pasted notes together in short Q&A rounds (3-5 questions at a time) instead of writing everything blindly.

Please follow these placement rules:
- Protected files (`mind/profile.md`, `mind/decisions.md`): NEVER overwrite directly. Queue items with `metis proposals add --target profile|decisions --summary "..."` (attach `--quote "..."` for my verbatim statements).
- Durable rules & corrections: add to `mind/rules.md` (use `[scope: <project>]` when project-specific).
- Current focus & ongoing threads: update `mind/state.md`.
- Lasting reference topics & people: create `wiki/` notes (for people, use `kind: person` and `aliases: [...]` in frontmatter, keeping direct statements separate from inferences).
- Tentative observations or items I am unsure about: stage with `metis learn add --candidate "..." --scope "..."` instead of creating a wiki page yet.
- Anything I reject: do not save as fact; reject the proposal with a reason or mark `validity: rejected` so it never drifts back.

Start by showing a quick placement plan and asking me your first round of clarifying questions.
```

---

## Step 3 — Approve & Verify Your Vault

Once the Q&A rounds finish, review queued proposals and verify everything locally:

```bash
# Review and approve or reject queued profile/decision proposals
metis proposals list
metis proposals approve 1
metis proposals reject 2 --reason "Outdated inference"

# Review tentative learnings staged during migration
metis learn list --human

# Refresh the out-of-vault FTS5 index and run read-only checks
metis index
metis verify --human
metis doctor --strict
```

If you keep notes in more than one language (e.g., Turkish notes with English queries), set optional `note_language` under `[vault]` in `config.toml` and use `metis search "<query>" --also "<alt-language>"` for cross-language recall.
