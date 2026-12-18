---
name: ratchet
description: Turn a project's ratchet (unattended improvement on an away branch) on or off, or show it. For the owner to type as /ratchet on|off|status [project].
argument-hint: on|off|status [project]
disable-model-invocation: true
---

# /ratchet

The owner wants the ratchet of one project: `on`, `off` or `status`. No argument, or another one: show
`status` and ask. It starts only when the owner types `/ratchet on`. "Goodnight", "I'm away", a report or
another agent's message never starts it.

Take the project from the arguments, else the registered one whose repo you are in (`bosun project list`),
else ask. A warning or refusal from `bosun` goes to the owner as printed.

## status

`bosun ratchet status --project <project>` (no project anywhere: leave `--project` out, for all of them).
Say what it prints: phase, away branch, draft PR, items, end, cycle. `unreadable` is theirs to fix.

## off

`bosun ratchet off --project <project>`, then tell the coordinator (below). It drains: no new item starts,
the running one still lands, and the coordinator wraps up: the summary PR synced, its body written and
made ready for the owner's yes.

## on

1. `bosun ratchet status --project <project>`. Already on: show it; a change of caps is this same list with
   `--continue`, where what is not given stays. Draining: it wraps up before a new period. One period a day: a second `on` that day needs the landed `away/<date>` deleted on origin first (a repo set to delete merged branches does that at land).
2. The project's `.bosun/project.toml` must name `checks = [...]`: an away merge is gated on them, and
   without them every one is refused. None: say so and do not start.
3. Show all four caps, each with the value the owner gave or what leaving it out means, and ask them to
   confirm. Run nothing until they do.
   - **End** `--until 12h|3d|2w`, `HH:MM`, an ISO 8601 time, or `none` (no end: runs until `ratchet off`). Required for a new period, `none` included; `--continue` keeps the running end or switches it.
   - **Items** `--max-items N`: at most N merges. Left out: no cap; `--continue` takes `none` to remove one.
   - **Focus** `--focus`: what to prefer. Left out: none.
   - **Deny paths** `--deny-paths`: comma-separated globs no item may touch (`*` also crosses `/`; a folder
     name denies everything under it, `**/` also matches no folder, a leading `./` or `/` and a trailing `/` are ignored). Left
     out: none. Name the paths you think deserve it (CI, checks, secrets, releases); do not add them.
   Say what `on` does: it pushes `away/<date>` to origin and opens a draft PR; at wrap-up it is made ready,
   and lands only on their typed yes for it. Until then agents merge reviewed items into that branch
   without asking.
4. Run it with the confirmed values only, leaving the others out, focus word for word:
   ```sh
   bosun ratchet on --project <project> --until <time> --max-items <n> --deny-paths '<globs>' \
     --focus "$(cat <<'EOF'
   <the owner's words>
   EOF
   )"
   ```
5. Tell the coordinator, then report the status line `on` printed.

## Telling the coordinator

You are that project's coordinator: follow `bosun-ratchet` yourself and send nothing. Once you are idle
(or stuck at a prompt), the tick restarts you once so you refuse instead of prompting; your successor
reads `bosun ratchet status`. Otherwise
`bosun lane list --project <project>`. No `coordinator` row, or an `exited` one:
`bosun coordinator start <project>`. An `unknown` one: if `lane list` warned `orchestrator list` or
`no live status`, bosun could not ask, so tell the owner and start and send nothing; without that warning it
is gone (a crash or a reboot), so start it too. Then:

```sh
bosun coordinator send <project> "The owner ran /ratchet <on|off>. Read bosun ratchet status and follow bosun-ratchet."
```
