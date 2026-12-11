# Claude Code folder trust and lane worktrees

Question (bosun-eny.12): every lane runs an interactive Claude Code session in a fresh git worktree under
`~/.local/share/bosun/worktrees/<project>/<lane>`. Does each one stop at the "trust this folder" prompt,
and how can bosun avoid that without ever accepting trust on the owner's behalf?

Checked against Claude Code 2.1.345 and its docs, 2026-12.

## How trust is recorded

- Claude Code keeps per-project state in `~/.claude.json` (or `$CLAUDE_CONFIG_DIR/.claude.json`), under
  `projects["<absolute path>"]`. Trust is `projects["<path>"].hasTrustDialogAccepted: true`. The docs name
  this as the way to trust a folder by hand. [permissions: Project allow rules and workspace trust]
- The key is not the start directory. "In a repository, Claude Code keys the trust on the git repository
  root, so the trust covers the whole repository apart from any git repository nested inside it. In a
  worktree, it uses the main checkout's root." [permissions]
- Outside a repository, trust is keyed on the start directory and covers its subdirectories, "apart from
  a git repository nested inside it, such as a clone". [permissions]
- "Trusting a parent folder doesn't count for these rules." Inside a nested repository, an interactive
  session shows the dialog again. [permissions: What runs before you trust a folder]
- Trust accepted in the home directory is held for the session only and never written. [security]
- `claude -p` and SDK sessions never show the dialog. [security, `claude --help` on `-p`]. bosun lanes are
  interactive by design (`builtin/claude.py`), so this does not apply to them.
- `claude --worktree` refuses to start in a folder that has not been trusted. [worktrees]

## Supported ways to pre-trust

None, apart from accepting the dialog once or setting `hasTrustDialogAccepted` in `~/.claude.json` by
hand (the docs describe the hand edit). There is no settings key, CLI flag or environment variable for it
in `claude --help` or the settings docs.

## What this means for bosun

- **Worktrees inherit trust from the main checkout.** A lane worktree is a worktree of the project's main
  checkout, so Claude Code looks up the main checkout's root. Once the owner has trusted the main checkout,
  no lane worktree prompts, wherever it lives.
- **Trusting the worktree root folder would not help.** Each worktree is a git checkout, so a trusted
  `~/.local/share/bosun/worktrees` does not cover it. Moving worktrees under `<repo>/.bosun/worktrees`
  gains nothing either: they are still nested checkouts, and git-in-git adds status and tooling noise.
- **What happened on 2026-12-11:** the coordinator was started in a brand-new main checkout that had
  never had an interactive Claude session. That checkout was untrusted, so the coordinator stopped at the
  prompt and the follow-up `hc send` failed as `blocked (permission)`. Lanes opened from an untrusted
  checkout would stop in the same way.
- A read-only look at a real `~/.claude.json` (key names only) agrees: project entries carry
  `hasTrustDialogAccepted`, including entries for repositories that were never trusted (`false`).

## Decision

- No silent acceptance: bosun never writes `~/.claude.json`.
- `ClaudeHarness.trust_problem(repo)` reads `projects[<main checkout>].hasTrustDialogAccepted`, read-only.
  `bosun doctor` prints `UNTRUSTED: ...` for each registered project that fails the check, with the
  owner action, and exits 1. `bosun coordinator start` and `bosun lane open` print the same line as a
  warning before they spawn.
- One-time owner step per project: run `claude` once in the main checkout and accept the dialog.
- Spawn failures after the terminal exists (bosun-eny.13) are recorded, never lost. The CLI tells the
  owner to answer the prompt in that terminal, then resend with `bosun coordinator send`.

## Sources

- https://code.claude.com/docs/en/permissions (Project allow rules and workspace trust; What runs before
  you trust a folder)
- https://code.claude.com/docs/en/security (Additional safeguards: trust verification, home directory)
- https://code.claude.com/docs/en/worktrees (Start Claude in a worktree; What worktrees share)
- https://code.claude.com/docs/en/settings (`~/.claude.json` holds "per-project state such as trust
  decisions")
- `claude --help` (2.1.345): no trust flag; `-p` skips the dialog
