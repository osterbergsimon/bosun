# Agent Instructions

bosun runs software projects with coding agents: a coordinator per project, worker lanes (one issue, one
branch, one PR each), reviewers, and the ratchet (unattended improvement). It replaces lane-control
(`~/code/lane-control`, frozen as reference) with a small, orchestrator-agnostic core.

**Read first:** `docs/tenets.md` (the core tenets: what bosun does and how we work),
`docs/architecture.md` (the contract: ports, pipeline, state) and `docs/scope.md` (what is in and out).
Change the contract in the same commit as the code that needs it.

## Rules for this repo

- **Agents speak only `bosun`.** Personas, skills, briefs and templates never name an orchestrator
  (Herdr, Orca), harness flags or an extension. Orchestrator code lives only in `adapters/<name>/`;
  optional behaviour (sandbox, budget, boxes) only in `extensions/<name>/` behind a port.
- The core (`src/bosun/`) is Python 3.11+, standard library only. Ports are `typing.Protocol` classes
  in `src/bosun/ports.py`; data between them is frozen dataclasses in `src/bosun/model.py`.
- Keep it small (`docs/tenets.md`). Rewrite doctrine (personas, skills) short; don't copy it.
- Tests: `python -m unittest discover -s tests` (stdlib unittest). The `headless` orchestrator is for
  tests; never shell out to `hc` or `orca-ide` from a test.
- Commits carry the owner's git identity only: no Co-Authored-By or other AI attribution.

## Where things live

- **Issues:** beads. `.beads` is a gitignored symlink to the beads repo on this machine (a separate repo,
  so beads churn stays out of this history). Never commit `.beads`. Backup, from the repo root:
  `cd "$(dirname "$(readlink -f .beads)")" && git push && bd dolt push`.
- **Knowledge:** Basic Memory project `bosun` (private): design rationale, research notes, decisions and
  their why. Search it before re-researching something:
  `uvx basic-memory@1.0.0 tool search --project bosun "<query>"`; record with `tool write --project bosun`.
  Short operational facts go in `bd remember`. Public contracts go in `docs/`, not Basic Memory.

## Non-Interactive Shell Commands

**ALWAYS use non-interactive flags** with file operations to avoid hanging on confirmation prompts.

Shell commands like `cp`, `mv`, and `rm` may be aliased to include `-i` (interactive) mode on some systems, causing the agent to hang indefinitely waiting for y/n input.

**Use these forms instead:**
```bash
# Force overwrite without prompting
cp -f source dest           # NOT: cp source dest
mv -f source dest           # NOT: mv source dest
rm -f file                  # NOT: rm file

# For recursive operations
rm -rf directory            # NOT: rm -r directory
cp -rf source dest          # NOT: cp -r source dest
```

**Other commands that may prompt:**
- `scp` - use `-o BatchMode=yes` for non-interactive
- `ssh` - use `-o BatchMode=yes` to fail instead of prompting
- `apt-get` - use `-y` flag
- `brew` - use `HOMEBREW_NO_AUTO_UPDATE=1` env var

<!-- BEGIN BEADS INTEGRATION v:1 profile:minimal hash:7510c1e2 -->
## Beads Issue Tracker

This project uses **bd (beads)** for issue tracking. Run `bd prime` to see full workflow context and commands.

### Quick Reference

```bash
bd ready              # Find available work
bd show <id>          # View issue details
bd update <id> --claim  # Claim work
bd close <id>         # Complete work
```

### Rules

- Use `bd` for ALL task tracking — do NOT use TodoWrite, TaskCreate, or markdown TODO lists
- Run `bd prime` for detailed command reference and session close protocol
- Use `bd remember` for persistent knowledge — do NOT use MEMORY.md files

**Architecture in one line:** issues live in a local Dolt DB; sync uses `refs/dolt/data` on your git remote; `.beads/issues.jsonl` is a passive export. See https://github.com/gastownhall/beads/blob/main/docs/SYNC_CONCEPTS.md for details and anti-patterns.

## Session Completion

**When ending a work session**, you MUST complete ALL steps below. Work is NOT complete until `git push` succeeds.

**MANDATORY WORKFLOW:**

1. **File issues for remaining work** - Create issues for anything that needs follow-up
2. **Run quality gates** (if code changed) - Tests, linters, builds
3. **Update issue status** - Close finished work, update in-progress items
4. **PUSH TO REMOTE** - This is MANDATORY:
   ```bash
   git pull --rebase
   git push
   git status  # MUST show "up to date with origin"
   ```
5. **Clean up** - Clear stashes, prune remote branches
6. **Verify** - All changes committed AND pushed
7. **Hand off** - Provide context for next session

**CRITICAL RULES:**
- Work is NOT complete until `git push` succeeds
- NEVER stop before pushing - that leaves work stranded locally
- NEVER say "ready to push when you are" - YOU must push
- If push fails, resolve and retry until it succeeds
<!-- END BEADS INTEGRATION -->

## Session completion in this repo

Two repos and one database to push, in this order:

```bash
python3 -m unittest discover -s tests               # quality gate
git pull --rebase && git push                       # this repo
cd "$(dirname "$(readlink -f .beads)")" && git push && bd dolt push   # issues and bd memories
```

Record design decisions made in the session in Basic Memory (`--project bosun`) before you stop.
