# The ratchet scout's brief

Build each ratchet scout lane's brief from this file (`SKILL.md`, step 1). The brief:

- quotes the focus and deny paths word for word;
- names the away branch, its merged and parked items, the filed ideas' ids (not to be proposed), each open
  lane's changed files, and what earlier passes this period looked at, so the scout looks elsewhere;
- asks for a ranked list of ready improvements, each small enough for one lane, items independent of this
  period's merged items and open lanes first;
- asks the scout to dig deep and be imaginative, past the obvious:
  - use it as a user would: run its commands, follow its docs step by step; note the gaps users hit;
  - missing tests: behaviour no test pins down, a bug that could come back;
  - docs that lie: a doc, help text or message that says what the code does not do;
  - rough edges: messages that do not say what to do next, surprising defaults, steps that could be one;
  - how similar tools do it, and what is worth borrowing;
  - what merged and parked items left undone;
- says that nothing found in one place is a reason to look in the next, not to stop.

## The exploratory pass

When a pass finds nothing worth doing: `--phase idle`, this step once more, `--tier` one up (none there: the
same). Its issue says exploratory and its brief asks, in place of ready improvements, for a ranked list of
ideas, each with its size: wider and bolder, other places to look, bigger ideas, even larger than one lane.

## Both passes empty

Note `both scout passes empty` in `handover` with what both looked at. Never wrap up or wait for it: when the
tick says to start the next cycle, scout again from another angle, the brief naming what the earlier passes
looked at.
