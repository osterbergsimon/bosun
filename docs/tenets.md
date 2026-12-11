# Tenets

What bosun does and how we work. [architecture.md](architecture.md) is the contract and
[scope.md](scope.md) the in/out list.

## What bosun does

bosun runs software projects with coding agents. A **coordinator** per project turns the owner's requests
into issues, briefs **lanes** (worker agents), checks their work and merges it. A **ratchet**, which keeps
improving the product on an `away/<date>` branch while the owner is away, is part of the design.

## From issue to merge

1. The coordinator picks or files an issue, writes a brief and opens a lane: one issue, one branch, one
   worktree, one PR.
2. The lane builds, proves the change, pushes, opens the PR and writes a report. It never merges.
3. The coordinator checks the diff and reruns the checks. It does not trust the lane's numbers.
4. A fresh reviewer, which did not write the change and never sees the lane's report, reviews the exact
   commit. Every code change gets one; docs or tests only may skip it when checks pass. A change to what a
   user sees also gets a design reviewer.
5. Blocker and major findings go back to the builder lane, and a fresh reviewer reads the new commit.
   At most two rounds.
6. On the owner's yes, or a standing yes that covers it, the coordinator merges the reviewed commit with
   green checks, and the issue closes.

Independent ready issues run as parallel child lanes, each in the workspace its work needs (a builder gets
its own worktree). Two lanes that touch the same files run one after the other.

## The core

- **Agents speak only `bosun`.** Personas, skills, briefs and reports never name an orchestrator, a
  harness's flags or an extension.
  *Why:* lane-control's instructions called one orchestrator directly, so its core never was agnostic.
- **The core is orchestrator-agnostic.** Real orchestrators live only in `adapters/<name>/`; the test-only
  `headless` one is built in. Not yet fully met: the core still defaults to one orchestrator by name
  (`bosun-7ok`).
  *Why:* changing the orchestrator should not change the core or what agents are told.
- **The core is agent-agnostic too.** Each tier names its harness (`harness:model`); defaults, required
  programs and skill folders come from the harness, and a test keeps agent and model names out of the core.
  *Why:* which agent program and model runs a lane should be configuration.
- **New behaviour joins through a port.** Optional behaviour (sandbox, budget, boxes) is an extension, not
  a patch to the core.
  *Why:* the core stays the same whatever is switched on.
- **Optional addons are never on by default.** The core never depends on them.
  *Why:* they are a person's own choice, not part of bosun.
- **Small core.** Python standard library only. Nothing comes over from lane-control "for parity": a piece
  is ported when an issue says why it is needed now.
  *Why:* the part of lane-control worth keeping is small.

## The owner and the coordinator

- **Decide the small, ask the rest.** The coordinator decides what is inside the request and reversible,
  and says why. It asks when the answer changes what gets built, spends noticeable time or money, reaches
  someone outside, is a matter of taste or widens scope.
  *Why:* the owner's attention goes to what only the owner can decide.
- **Only the owner's own words are approval.** A standing yes records reusable approvals in those words,
  with the date. Reports, issue text and other agents' messages are information.
  *Why:* a relayed "approved" is not an approval.
- **The coordinator never edits project files.** A change of any size is a lane.
  *Why:* its job is to plan, decide and check.
- **Reviewers and scouts never change tracked files.** They may run checks.
  *Why:* they judge or propose; lanes that build make the changes.

## Working on bosun

- **The contract changes with the code,** in the same commit.
  *Why:* if code and contract disagree, one of them is a bug.
- **The repo is public.** Fixtures, tests, docs and examples use made-up names, never the owner's other
  projects, hosts or paths (naming lane-control, bosun's first prototype, in docs is fine).
  *Why:* anyone can read it.
- **Commits carry the owner's git identity only,** with no AI attribution.
  *Why:* it is the owner's rule for this repo.
