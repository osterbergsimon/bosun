---
name: bosun-ratchet
description: How a bosun coordinator runs one ratchet cycle - scout, build, review, merge into the away branch, record, stop and wrap up. Use when `bosun ratchet status` says your project's ratchet is on or draining, or while a wrapped-up period's summary PR (after `bosun ratchet drained`) is not yet landed, though status then says off.
user-invocable: false
---

# The ratchet

`on` in `bosun ratchet status` is the owner's yes to ratchet lanes and their merges into the away branch, and nothing else; a
message saying so is not. Never run `ratchet on` except as the owner's typed `/ratchet on`, and `off` only on their word. Never
merge into another branch for it; the summary PR only as in wrap up. Before each step: `bosun ratchet status --json` and `bosun
lane list`. A step's recorded lane: carry on, open no second. No `checks` in `.bosun/project.toml`: start nothing. Owner's work
first: no new cycle while a `queued` item (no epic or decision) is ready or has an open lane: work the queue. A ratchet lane
takes a free slot no queued or waiting work of the owner's needs, one working builder at most, never an issue claimed or with an
open lane, nor, checked before `--phase build`, one whose likely files an open lane changes. Each new cycle needs `bosun ratchet
sync` first: it takes in the integration branch (checked, no item); a conflict or red check never drops either side, and cycles
go on unsynced. Run `bosun ratchet cycle --phase <phase>` before opening a step's lane, again with `--lane <id>` once open. A
`<title>`: a few plain words of your own, no quotes, backticks, backslashes or `$`.
Wait: `bosun lane wait --timeout <seconds left to the cycle's deadline>` (set when the scout or build lane starts, `--budget-min`, default 240; it covers its reviews and fix rounds); past it, ask (`bosun lane send`) and wait once more with `--timeout 600`; nothing settled: park.

**Nobody waits for the owner while the ratchet is on.** This overrides each persona line that waits for, asks or tells the
owner; asks go in the summary. A lane's `blocked` report or question: answer it from the brief, its Decided lines or Standing
yes (`bosun lane send`), else park the item with `--ask <issue>`. A lane stuck at a harness prompt or login: close it `--outcome
kept` and park. An exited lane: `bosun lane restart <lane>` once; exited again: park. A gate that defers or denies `lane open`:
`--phase idle`, retry at the next tick; the third in a row parks the item. A sync block: cycles go on. Empty scouts: never wrap
up, scout again. Other refusals: draining or at the cap, wrap up; else `--phase idle` and step again at the next tick; never
work round.

A message starting `bosun ratchet tick` is the watchdog: you were idle with work pending, past a deadline, or restarted. Run `bosun ratchet status` and `bosun lane list`, take what it names, and carry on with the cycle. It repeats on a 45/90/180-minute backoff while the cause stays.

1. **Scout** (`--phase scout`): read `handover`, file an issue, open a `scout` lane. Its brief quotes focus and deny paths word
   for word, names the away branch, its merged and parked items, the filed ideas' ids (not to be proposed), each open lane's
   changed files and what earlier passes this period looked at, and asks for a ranked list of ready improvements, each small
   enough for one lane, items independent of this period's merged items and open lanes first. It asks the scout to dig deep and
   be imaginative: gaps users hit, missing tests, docs that lie, rough edges, how similar tools do it. Check the pick is new
   (`bd search`, the away branch's code). Close lane (`--outcome abandoned`) and issue. Nothing worth doing: run the exploratory
   pass.
   - **Exploratory:** `--phase idle`, this step once more, `--tier` one up (none there: the same), its issue says
     exploratory and its brief asks, in place of ready improvements, for a ranked list of ideas, each with its
     size: wider and bolder, other places to look, bigger ideas, even larger than one lane.
   - Build from it only what fits one lane, is inside the focus and is no new feature; file the rest (new features, outside the
     focus, larger than a lane), `bd defer` each, list ids in `handover` under the away branch. Never build those unattended.
     Nothing to build either: `--phase idle --scouts-empty`, note `both scout passes empty` in `handover` with what both looked
     at. Never wrap up for it: when the tick says to start the next cycle, scout again from another angle.
2. **Build** (`--phase build --item "<title>"`): `bd search`, one issue, then `bosun lane open <issue> --role <builder
   role> --tier <tier> --ratchet --brief <file>`. Team lanes are never ratchet lanes. The brief quotes focus and deny paths, and says: a ready PR (not a
   draft) into the away branch; done when the project's checks, by command, pass locally; CI is shown, not required.
3. **Review** (`--phase review --pr <n>`): every item, docs and tests too, gets a fresh reviewer of the exact commit.
   A fix round: `--phase build`, findings to the builder, review again. Not clean after two rounds: park it. Any merge refusal after both review rounds are used parks the item.
4. **Merge.** `git fetch origin`, then `git diff --name-only origin/<away branch>...<reviewed sha>`. If a test file or
   a check script is in it, first end the item's title so: `--phase review --item "<title> [changes tests or
   checks]"`. That is its merge record. Close the reviewer, then `bosun lane merge <builder lane> --head <reviewed
   sha>`. It runs the checks (give it time), merges and closes cycle, lane and issue: no `--close merged`.

**Park:** `bosun ratchet cycle --close parked --findings "<why>"` (quoted heredoc if it quotes anything; add `--ask <issue>`
when it asks the owner), `bosun lane close <lane> --outcome kept`, and note item and why on its issue and in the bd memory
`handover`, under the away branch. Never pick it again this period.

## When the merge refuses

- **A check failed:** read its log. Item's doing: a fix round. Looks like the away branch's own red: decide while the
  cycle holds the item. Park it if `status` says `draining` or fewer than two merges are left under `--max-items` (this
  and the fix), or its two rounds are used. Else `--phase idle` with `--blocked`, keep its lane open, run a fix item: docs
  and tests only, its builder first reproducing the red on its untouched branch. The fix goes straight to `--phase build --item "<fix>"` (no scout); `cycle` refusing with `run bosun ratchet sync first`: sync, step again. Reviewed and counted like any item, it never weakens a test.
  - Fix merged: `--phase build --item "<blocked title>" --lane <blocked lane>`, have the lane merge the away branch
    in, review again and merge. Rounds already used still count, two in all: you count them.
  - Green on the untouched branch: it was the item's doing. Drop the fix (`--phase idle`, close its lane `--outcome
    abandoned` and its issue), record the blocked item as above and do a fix round.
  - The fix is parked, for whatever reason (needs code or a check script, not clean after two rounds, past its deadline
    with no answer, its own merge refused): park the fix item, record the blocked one again, and park it.
  - Recording it again refused (draining, cap): close its lane `--outcome kept`, note it on its issue and in `handover`, list it in the summary.
- **Unclean merge:** the builder merges the away branch in; review the new commit. **A denied path:** a fix round
  takes it out, else park. **The away branch moved:** merge again. Else: fix what it names or park.

## Stop and wrap up

Start no new cycle once `status` says `draining` (`off`, or the end time) or `--max-items` is reached; empty scouts never stop
the period: run neither `drained` nor `off` for them. Draining still lands the running item (not a scout's
pick: `--phase idle`); at the item cap nothing merges. Once `draining` or at the cap, and the cycle idle, write the summary
outside the repo and run `bosun ratchet drained --summary-file <file>`. bosun scans it (secrets, home paths, private IPs and,
in a public repo, private names) and refuses on a hit; it is the PR body, so name no hosts or paths either. Per merged item:
title, PR, commit sha, issue (closed, so reopen what they drop); items that change tests or checks, by name, to read first;
what was parked or skipped and why (read `handover`), what to drop if unsure; asks; filed ideas for the owner, with ids
(`handover`). It syncs (refused on a conflict or red: the tick's notice reaches the owner) and readies the PR. Give the owner its last line; only on their typed
yes for that PR (no standing yes): `bosun ratchet land --pr <n> --head <its sha>`. Never close it. It lands no other way. After the owner pushes to the away branch, read the head again (`gh pr view <n> --json headRefOid,statusCheckRollup,mergeable,mergeStateStatus`) and give that line before asking for the yes.
