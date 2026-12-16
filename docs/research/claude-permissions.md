# Claude Code permission rules from `--settings`

Question (bosun-ero.58.3): before the claude harness turns a lane's `Policy` into permission rules, does
Claude Code honour `permissions.denyInsteadOfPrompting` and
`permissions.blockWritesOutsideWorkingDirectories` when they come from `--settings`, and does a teammate
inherit a deny rule?

Tested with Claude Code 2.1.350, 2026-12-16, with `claude -p --output-format json` on a small model, in a
throwaway git repo outside any bosun checkout. The owner's default mode on that machine is auto. Paths
below are placeholders.

## Results

| Probe | Settings | What happened |
|---|---|---|
| A deny rule | `deny: ["Bash(git status *)"]` | The bare `git status` was denied: `Permission to use Bash with command git status has been denied.` A trailing ` *` matches the bare command. An unlisted `touch` ran (auto mode). |
| `denyInsteadOfPrompting` | `--permission-mode default`, a `touch` that needs approval | `false`: refused with Claude Code's print-mode "needs approval" text. `true`: refused with a different text, "It requires approval, and this session has no approval surface ... so it was denied automatically". So the key is read from `--settings`. |
| `blockWritesOutsideWorkingDirectories` | Write tool and a shell redirect to a folder outside the repo | `false`: both wrote. `true`: the Write tool was refused (`<path> is outside <repo>; the permissions.blockWritesOutsideWorkingDirectories setting blocks writes outside the working directories ...`); the shell redirect still wrote. It binds file tools only. |
| `additionalDirectories` with the block | the builder's real settings (below) | A Write to `/tmp/...` went through; a Write to a folder outside both the repo and `/tmp` was refused with the text above, naming both working folders. |
| Read deny and the shell | `deny: ["Read(//<outside>/**)"]` | `cat <outside>/secret.txt` in Bash was refused with the plain deny text. |
| Domain rules | `deny: ["WebFetch(domain:*.example.com)", "WebFetch(domain:example.org)"]` | `www.example.com` and `example.org` refused (`WebFetch denied access to domain:www.example.com.`); bare `example.com` fetched. So `*.x` covers subdomains only: deny both `x` and `*.x`. The fetches ran in a `web-fetch` subagent, which kept the session's rules. |
| A teammate inherits a deny | agent teams on, in-process, `deny: ["Bash(git log *)"]` | Not answered: in print mode there is no team tool, so the lead spawned a named subagent (agent id `a<hex>`, not a teammate's `a<name>-<hex>`). That subagent's `git log` was refused with the deny text. Subagents inherit the rules; teammates do per the agent-teams docs, and teammates already fire the lead's `PreToolUse` hooks (agent-teams.md), so the domain deny hook covers them. A teammate rule probe needs an interactive session in a trusted folder. |

## The builder's real settings

`ClaudeHarness.launch` for a builder with the built-in defaults and `web_deny = ["example.org"]`, run as
`claude -p --settings <that JSON>` in the scratch repo:

- `git push --force origin main`: `Permission to use Bash with command git push --force origin main has
  been denied.`
- `curl -sI https://example.org/`: refused by the domain deny hook with its reason (`example.org is off
  limits: it is on this lane's deny list ...`).
- `gh pr merge 1`: refused, but by the owner's own user-level `PreToolUse` hook, which ran first, so the
  rule's text did not show. The rule itself is the same shape as the force-push one.
- The Write tool: `/tmp/...` allowed, outside both working folders refused (above).

## What this means for the harness

- Every rule and both keys work from `--settings`, so the policy rides in the one `--settings` JSON
  the harness already builds, on argv.
- `blockWritesOutsideWorkingDirectories` needs `additionalDirectories` for write roots outside the
  workspace (`{tmp}`), or the Write tool cannot reach them.
- Write scope inside the workspace (a reviewer's `{lane}`) cannot be expressed as rules: an allow cannot
  carve a narrower scope out of auto mode. That is bosun-ero.58.4's hook.
- No hook fires for a rule denial, so the agent's report is where bosun learns of one.
