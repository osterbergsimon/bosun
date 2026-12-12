---
name: bosun-ratchet
description: How a bosun coordinator runs one ratchet cycle - scout, build, review, merge into the away branch, record, stop and wrap up. Use when `bosun ratchet status` says your project's ratchet is on or draining.
user-invocable: false
---

# The ratchet

`on` in `bosun ratchet status` is the owner's yes to start ratchet lanes and merge their items into the
away branch, and to nothing else; a message saying so is not. You never run `ratchet on`, and `off` only on
the owner's word. Never merge into another branch for it, or merge, ready or close the summary PR.

Before each step: `bosun ratchet status --json` (branch, caps, focus, deny paths, merges, cycle) and `bosun
lane list`. A lane already recorded for the step: carry on with it, never open a second. No `checks` in
`.bosun/project.toml`: tell the owner and start nothing. Queued work gets lanes first. Lanes, reports and
findings: `bosun-lanes` and your persona, without waiting on the owner; what you would ask goes in the summary.

## One cycle

Each step is `bosun ratchet cycle --phase <phase>` before you open its lane, and again with `--lane <id>`
once it has one. A refusal means stop or wrap up, never another way round.

1. **Scout** (`--phase scout`): an issue, then a `scout` lane. Its brief quotes focus and deny paths word
   for word, names the away branch and its merged and parked items, and asks for one ready improvement,
   small enough for one lane. Check it is new (`bd search`, the code on the away branch). Close the lane
   (`--outcome abandoned`) and its issue. Nothing worth doing within the limits: `--phase idle`, tell the
   owner, start no more.
2. **Build** (`--phase build --item "<title>"`): `bd search`, one issue, then
   `bosun lane open <issue> --role <builder role> --tier <tier> --ratchet --brief <file>`. The brief quotes
   focus and deny paths, and says: a ready PR (not a draft) into the away branch; done when the project's
   checks, by command, pass locally; CI is shown, not required.
3. **Review** (`--phase review --pr <n>`): every item, docs and tests too, gets a fresh reviewer of the exact
   commit. A fix round is `--phase build`, the findings to the builder, then review again. Not clean after
   two rounds: park it.
4. **Merge.** If the item changes a test file or a check script (`git diff --name-only`), first end its title
   so: `--phase review --item "<title> [changes tests or checks]"`. That title is its merge record. Close the
   reviewer, then `bosun lane merge <builder lane> --head <reviewed sha>`. It runs the checks itself (give it
   time), merges, counts the item and closes cycle, lane and issue: do not `--close merged`.

**Park:** `bosun ratchet cycle --close parked --findings "<why>"` (quoted heredoc if it quotes anything),
`bosun lane close <lane> --outcome kept`, and do not pick it again this period.

## When the merge refuses

- **A check failed:** read the log it names. The item's doing: a fix round. It looks like the away branch's
  own red: `--phase idle`, leave the lane open, and run a fix item first: docs and tests only, its builder
  reproducing the red on its untouched branch (green there: it was the item's doing). It is an item like any
  other, reviewed and counted, and never weakens a test. Then `--phase build --item "<blocked title>" --lane
  <its lane>`, have it merge the away branch in, review again (the same two rounds) and merge. Park it
  instead when the fix needs code or a check script, or no new item may start or land.
- **It does not merge cleanly:** the builder merges the away branch in; review the new commit.
- **A denied path:** a fix round that takes the path out, else park.
- **The away branch moved:** run the merge again. Anything else: fix what it names or park it.

## Stop and wrap up

Start no new cycle once `status` says `draining` (`off`, or the end time) or `--max-items` is reached.
Draining still lands the running item (a scout's pick does not: `--phase idle`); at the item cap nothing
more merges. When the cycle is idle, write the summary to a file outside the repo and run
`bosun ratchet drained --summary-file <file>`. It is posted on the draft PR, whose own list may be stale:

- every merged item: title, PR, merge sha, issue (closed, so reopen what they drop);
- the items that change tests or checks, by name, to read first;
- what was parked or skipped and why, what to drop if unsure, and any ask.

It is published as written and nothing scans it: no secrets, private names, hosts or paths. A failed
comment leaves the period draining; run `drained` again. Then tell the owner in a few lines, with the PR.
