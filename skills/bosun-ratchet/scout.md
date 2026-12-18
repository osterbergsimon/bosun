# The ratchet scout's brief

Build each ratchet scout lane's brief from this file (`SKILL.md`, step 1). The brief:

- quotes the focus and deny paths word for word;
- names the away branch, its merged and parked items, the filed ideas' ids (not to be proposed), each open
  lane's changed files, and what earlier passes this period looked at, so the scout looks elsewhere;
- asks for a ranked list of ready improvements, each small enough for one lane, items independent of this
  period's merged items and open lanes first;
- asks the scout to dig deep and be imaginative, past the obvious: gaps users hit using it as a user would,
  missing tests, docs that lie, rough edges, how similar tools do it, what merged and parked items left undone.

## The shortlist

From an ordinary pass, build the top ready candidate and note the rest (title, likely files, one line each, best
first) in `handover` under the away branch as the shortlist; never an exploratory pass's ideas.

A cycle may build the top item without a scout while its likely files miss this period's merged paths and open
lanes. Check it as a fresh pick (issue, `bd search`, not parked) and drop it from the list when you start it. Scout
again when the list is empty, a sync took in commits, or 3 items were built since the last scout.

## The exploratory pass

When a pass finds nothing worth doing: `--phase idle`, this step once more, `--tier` one up (none there: the
same). Its issue says exploratory and its brief asks, in place of ready improvements, for a ranked list of
ideas, each with its size: wider and bolder, other places to look, bigger ideas, even larger than one lane.
Build from it only what fits one lane, is inside the focus and is no new feature; file the rest (new features,
outside the focus, larger than a lane), `bd defer` each, list ids in `handover` under the away branch. Never
build those unattended.

## Both passes empty

Nothing to build either: `--phase idle --scouts-empty`, and note `both scout passes empty` in `handover` with
what both looked at. Never wrap up or wait for it: when the tick says to start the next cycle (once a sync took
in commits, the integration branch moved, or 24 hours passed), scout again from another angle, the brief
naming what the earlier passes looked at.
