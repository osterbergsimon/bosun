// The sidebar's model: projects > coordinator > lanes > their reviewers (and any lane they opened).
// Pure: no imports, no host calls, so `node --test adapters/herdr/tests` can load it.
//
// Inputs
//   status    the parsed `bosun status --json` (docs/status-json.md), or null when the CLI is
//             missing or failed
//   terms     Herdr's terminals(): {address, labels, parent, state, status, name, ...}
//   agentList Herdr's agents(): {address, status, since, ...} (terminals with a pane that report a status)
//   times     address -> {status, since} for terminals agents() gives no time for (times.js)
// Live status always beats the status file's; a lane the file doesn't know yet comes from the
// terminal's bosun.* labels, so the tree works without the CLI too.

export const LIVE = ["working", "blocked", "done", "idle"];
export const RANK = { blocked: 4, done: 3, working: 2, idle: 1, exited: 0, unknown: 0 };

const REVIEWERS = ["reviewer", "design-reviewer"];
const REVIEWED = ["builder", "debugger"];

const str = (v) => (typeof v === "string" && v ? v : null);

// The status file, checked just enough that the view can trust its shape. Throws on garbage.
export function parseStatus(text) {
  const d = JSON.parse(text);
  if (!d || typeof d !== "object" || !Array.isArray(d.projects)) throw new Error("no projects[] in status");
  return d;
}

// A terminal's own word, as the shipped sidebars read it: error counts as blocked.
function termStatus(t) {
  const s = t?.status;
  if (s === "error") return "blocked";
  return LIVE.includes(s) ? s : "idle";
}

const isLive = (t) => t && (t.state == null || t.state === "live");

// working | blocked | done | idle | exited | unknown, for one lane.
export function liveStatus(lane, agentMap, termMap) {
  const a = lane.address;
  if (a && agentMap.has(a)) return agentMap.get(a);
  if (a && termMap.has(a)) {
    const t = termMap.get(a);
    return isLive(t) ? termStatus(t) : "exited";
  }
  if (lane.phase === "merged") return "done";
  if (lane.phase === "failed") return "blocked";
  if (lane.phase === "closed") return "exited";
  // The CLI's own view of the orchestrator (a terminal this window can't see, or fixture mode).
  return [...LIVE, "exited"].includes(lane.status) ? lane.status : "unknown";
}

// The few words a row says when its lane's report needs someone, else null.
export function reportMark(report) {
  if (!report) return null;
  const own = { blocked: "needs you", failed: "failed", "needs-tier": "needs tier" }[report.status];
  if (own) return own;
  if (report.verdict !== "block") return null;
  // The worst severity only: a row is narrow, and the tooltip has the summary. The words are about
  // the change under review, not the reviewer, who is not stuck.
  for (const [kind, noun] of [["blocker", "blocker"], ["major", "major"]]) {
    const n = Number(new RegExp(`${kind} (\\d+)`).exec(report.counts ?? "")?.[1]);
    if (n > 0) return `${n} ${noun}${n === 1 ? "" : "s"}`;
  }
  return "blocks merge";
}

// The dot of a marked lane asks for attention, unless its agent is at work again.
export const dotStatus = (n) => (n.mark && n.status !== "working" ? "blocked" : n.status);

export const WORD = { working: "Working", blocked: "Needs you", done: "Done", idle: "Idle", exited: "Exited", unknown: "Not seen" };

const MAIN = ["builder", "debugger", "scout"];
// A reviewer nested under the lane it reviews leads with its lane id (hka-3-r1, hka-3-r2), so two reviewers
// of one builder read apart even when the row truncates: the suffix is the order the reviewers were opened,
// not a fix round. The role follows.
export const rowTitle = (l, parent = null) => (MAIN.includes(l.role) ? (l.issue_title ?? l.issue ?? l.lane_id)
  : parent && REVIEWERS.includes(l.role) ? `${l.lane_id} · ${l.role}` : l.role);

// How long ago `since` (epoch ms) was, in one unit rounded down: "45s", "12m", "3h", "2d". Null when
// either time is unknown. A remote machine's clock may run ahead of ours: that reads as "0s".
export function ageText(since, now) {
  if (!Number.isFinite(since) || since <= 0 || !Number.isFinite(now)) return null;
  const s = Math.floor(Math.max(0, now - since) / 1000);
  if (s < 60) return `${s}s`;
  if (s < 3600) return `${Math.floor(s / 60)}m`;
  return s < 86400 ? `${Math.floor(s / 3600)}h` : `${Math.floor(s / 86400)}d`;
}

// A row's age while its state is a live one; exited and unseen rows are in no state to time.
const age = (n, now) => (LIVE.includes(n.status) ? ageText(n.since, now) : null);
// The age a row draws: only for the states that are waiting on something. Idle and done say it in the tooltip.
const shownAge = (n, now) => (["working", "blocked"].includes(dotStatus(n)) ? age(n, now) : null);

// Where a lane on another machine runs; a local lane has no machine and says nothing.
const machineLine = (l) => l.machine && `machine ${l.machine}${l.offline ? " · not connected" : ""}`;

// The machines seen to answer: those of the live terminals this window lists ("box1/t3" is on box1).
const answering = (terms) => new Set(terms.filter((t) => isLive(t) && t.address?.includes("/"))
  .map((t) => t.address.slice(0, t.address.lastIndexOf("/"))));

// An id without its own project's prefix: the row sits under the project's name already.
const shortId = (project, id) => {
  const prefix = `${project}-`;
  return id.startsWith(prefix) && id.length > prefix.length ? id.slice(prefix.length) : id;
};

// Line 2 of a row. The issue id leads, unless it already is the title or the parent row above shows
// it for this reviewer. Phase before model: when the line truncates, the model goes first. A report
// mark says more than "reported", so it takes that phase's place (ahead of this text). With a mark
// and a PR there is no room for both id and model: the id stays, the tooltip has the tier. A lane the
// status file predates the model label still shows its tier here.
// A lane on another machine says "on <machine>" after the id, so truncation takes the phase and model first.
// With a mark and its own PR badge there is no room for id and machine: the machine stays.
// With an age on the line, the model goes and the id loses the project's prefix, so the line is not cut sooner.
export function rowMeta(l, parent, aged = false) {
  const parentHasId = parent && REVIEWERS.includes(l.role) && parent.issue === l.issue;
  const badged = l.mark && l.pr && !sharesPr(l, parent);
  const id = parentHasId || rowTitle(l, parent) === l.issue || (l.machine && badged) ? null : l.issue;
  const on = l.machine && `on ${l.machine}`;
  const phase = l.phase === "started" || (l.mark && l.phase === "reported") ? null : l.phase;
  const model = badged && (id || l.machine) ? null : (l.model ?? l.tier);
  return (aged ? [id && shortId(l.project, id), on, phase] : [id, on, phase, model]).filter(Boolean).join(" · ");
}

// The words of line 2: the mark (red), the rest, and a working row's age, which ends the line and is never
// cut (its own words: it takes a stronger colour than the rest). A blocked row's age leads the line, after the report's mark or "needs you"; with a PR badge and no mark there is room for the age only.
export function lineTwo(l, parent, now) {
  const a = shownAge(l, now);
  if (!a) return { mark: l.mark, meta: rowMeta(l, parent) };
  const meta = rowMeta(l, parent, true);
  if (dotStatus(l) === "working") return { mark: l.mark, meta, age: a };
  const words = l.mark ?? (l.pr && !sharesPr(l, parent) ? null : "needs you");
  return { mark: words ? `${words} · ${a}` : a, meta };
}

// The end of the coordinator's one line: the age while it works or waits, else its model (its tier for
// a coordinator from before the model label).
export function coordinatorLine(c, now) {
  const a = shownAge(c, now);
  if (!a) return c.model ?? c.tier;
  return dotStatus(c) === "blocked" ? `needs you · ${a}` : a;
}

// The theme's red is just under 4.5:1 as small text on a light sidebar. A little of the text color
// darkens it there and lightens it on a dark theme. Anything but #rrggbb(aa) is left alone.
export function markColor(red, text, share = 0.15) {
  const rgb = (c) => /^#[0-9a-f]{6}([0-9a-f]{2})?$/i.test(c ?? "") && [1, 3, 5].map((i) => parseInt(c.slice(i, i + 2), 16));
  const a = rgb(red);
  const b = rgb(text);
  if (!a || !b) return red;
  return "#" + a.map((v, i) => Math.round(v * (1 - share) + b[i] * share).toString(16).padStart(2, "0")).join("");
}

// A tooltip does not wrap: a long summary would run off the window.
const SUMMARY_MAX = 160;
function reportLine(l) {
  const s = l.mark && l.report?.summary;
  if (!s) return null;
  // By code points: half an emoji is a string Herdr cannot convert, and the whole sidebar goes blank.
  const c = [...s];
  return `report: ${c.length > SUMMARY_MAX ? `${c.slice(0, SUMMARY_MAX - 1).join("").trimEnd()}…` : s}`;
}

// The marks of every lane under this one, for a folded row, which hides their words.
const hiddenMarks = (l) => (l.children ?? []).flatMap((c) =>
  [...(c.mark ? [`${c.role}: ${c.mark}`] : []), ...hiddenMarks(c)]);

// What a parked lane is waiting on, in words: "PR #7 open, checks passing".
const parkedLine = (l) => `PR #${l.pr.number} ${l.pr.state}${l.pr.checks && l.pr.checks !== "none" ? `, checks ${l.pr.checks}` : ""}`;

export function rowTip(l, folded = false, now) {
  if (l.parked) {
    return [l.issue, l.issue_title, `${l.role} · lane closed`, parkedLine(l), l.tier && `tier ${l.tier}`,
      l.branch && `branch ${l.branch}`].filter(Boolean).join("\n");
  }
  const word = WORD[l.status] ?? l.status;
  // A mark stands in for "Done" and "Needs you"; exited or working still has to be said.
  const state = !l.mark ? word : ["done", "blocked"].includes(l.status) ? l.mark : `${l.mark} · ${word}`;
  return [l.issue, l.issue_title, [`${l.role} · ${state}`, age(l, now)].filter(Boolean).join(" · "), machineLine(l),
    l.phase && !(l.mark && l.phase === "reported") && `phase ${l.phase}`, l.tier && `tier ${l.tier}`,
    reportLine(l), ...(folded ? hiddenMarks(l) : []), l.branch && `branch ${l.branch}`, l.address]
    .filter(Boolean).join("\n");
}

// A reviewer under the builder or debugger it reviews, on that lane's very PR (number, state and checks),
// leaves the badge to the parent: its row then has no PR link of its own.
export const sharesPr = (l, parent) => Boolean(parent && REVIEWERS.includes(l.role) && REVIEWED.includes(parent.role)
  && l.pr && parent.pr && ["number", "state", "checks"].every((k) => l.pr[k] === parent.pr[k]));

// Every lane of a rail column in tree order, with the lane it nests under (null at the top).
export function railLanes(lanes, up = null) {
  return lanes.flatMap((l) => [{ lane: l, up }, ...railLanes(l.children ?? [], l)]);
}

export function railTip(l, parent = null) {
  return [[l.issue, l.issue_title ?? l.role].filter(Boolean).join(" "), parent && REVIEWERS.includes(l.role) && l.lane_id, machineLine(l), l.mark, reportLine(l)].filter(Boolean).join("\n");
}

function laneFromFile(project, l) {
  return {
    kind: "lane",
    project,
    lane_id: String(l.lane_id),
    issue: str(l.issue),
    issue_title: str(l.issue_title),
    role: str(l.role) ?? "builder",
    tier: str(l.tier),
    model: str(l.model), // the status file's model; mergeTerminal can still fill it from the label
    branch: str(l.branch),
    pr: l.pr && typeof l.pr.number === "number" ? l.pr : null,
    doc: l.doc && typeof l.doc.path === "string" ? { name: l.doc.name === "brief" ? "brief" : "report", path: l.doc.path } : null,
    phase: str(l.phase),
    address: str(l.address),
    machine: str(l.machine),
    parent: str(l.parent),
    status: str(l.status),
    report: l.report ?? null,
    mark: reportMark(l.report),
    termParent: null,
    since: null,
    children: [],
  };
}

function laneFromLabels(project, t) {
  const lb = t.labels ?? {};
  return {
    kind: "lane",
    project,
    lane_id: lb["bosun.lane"] || t.address,
    issue: str(lb["bosun.issue"]),
    issue_title: null,
    role: str(lb["bosun.role"]) ?? "builder",
    tier: str(lb["bosun.tier"]),
    model: str(lb["bosun.model"]),
    branch: null,
    pr: null,
    doc: null,
    phase: null,
    address: t.address,
    machine: null, // only `bosun status` says which machine
    parent: str(lb["bosun.parent"]),
    status: null,
    report: null,
    mark: null,
    termParent: str(t.parent),
    since: null,
    children: [],
  };
}

// Fills in what the file lacks from the terminal (a lane recorded before its address was).
function mergeTerminal(lane, t) {
  if (!lane.address) lane.address = t.address;
  if (!lane.termParent) lane.termParent = str(t.parent);
  const lb = t.labels ?? {};
  lane.tier ??= str(lb["bosun.tier"]);
  lane.model ??= str(lb["bosun.model"]);
  lane.issue ??= str(lb["bosun.issue"]);
}

// projects[].ready, kept to rows with an id; priority 0..4 (2 when absent), already sorted by the CLI.
function readyList(list) {
  if (!Array.isArray(list)) return [];
  return list.filter((r) => r && str(r.id)).map((r) => ({
    id: String(r.id),
    title: str(r.title) ?? "",
    priority: Number.isInteger(r.priority) && r.priority >= 0 && r.priority <= 4 ? r.priority : 2,
    type: str(r.type),
  }));
}

// Since when a lane has been in its state: Herdr's own word for a lane with a pane, else the time fetched
// for its terminal (times.js), while that still is the terminal's status. Null when neither knows.
function stateSince(address, agentSince, termMap, times) {
  if (!address) return null;
  const own = agentSince.get(address);
  if (own) return own;
  const t = termMap.get(address);
  const known = times?.get(address);
  return t && isLive(t) && known?.status === termStatus(t) ? known.since : null;
}

export function buildTree(status, terms = [], agentList = [], times = null) {
  const agentMap = new Map(agentList.map((a) => [a.address, a.status]));
  const termMap = new Map(terms.map((t) => [t.address, t]));
  const agentSince = new Map(agentList.map((a) => [a.address, a.since]));
  const machinesUp = answering(terms);
  const projects = new Map();

  const project = (name) => {
    if (!projects.has(name)) {
      projects.set(name, { name, repo: null, ready_count: null, ready: [], ratchet: null, capacity: null, coordinator: null, lanes: [], parked: [], all: [] });
    }
    return projects.get(name);
  };

  for (const p of status?.projects ?? []) {
    if (!p || !str(p.name)) continue;
    const P = project(p.name);
    P.repo = str(p.repo);
    P.ready_count = typeof p.ready_count === "number" ? p.ready_count : null;
    P.ready = readyList(p.ready);
    P.ratchet = p.ratchet && typeof p.ratchet === "object" ? p.ratchet : null;
    P.capacity = p.capacity && typeof p.capacity === "object" ? p.capacity : null;
    if (p.coordinator && p.coordinator.lane_id) {
      P.coordinator = { ...laneFromFile(p.name, { ...p.coordinator, role: "coordinator" }) };
    }
    for (const l of p.lanes ?? []) if (l && l.lane_id != null) P.all.push(laneFromFile(p.name, l));
    // Closed lanes whose PR is still open. Their agent is gone: no address (nothing to focus, and a
    // reused terminal id must not borrow its status), no phase (the row says only the issue and tier).
    for (const l of Array.isArray(p.parked) ? p.parked : []) {
      if (l && l.lane_id != null && l.pr && typeof l.pr.number === "number") {
        P.parked.push({ ...laneFromFile(p.name, l), address: null, machine: null, phase: null, status: "exited", parked: true });
      }
    }
  }

  // Live terminals with bosun labels: match them to the file, or add them.
  for (const t of terms) {
    const lb = t.labels ?? {};
    const name = str(lb["bosun.project"]);
    if (!name || !isLive(t)) continue;
    const P = project(name);
    const id = lb["bosun.lane"];
    const role = lb["bosun.role"];
    const same = (l) => l.address === t.address || (id && l.lane_id === id);
    if (role === "coordinator" || (P.coordinator && same(P.coordinator))) {
      if (P.coordinator) mergeTerminal(P.coordinator, t);
      else P.coordinator = { ...laneFromLabels(name, t), role: "coordinator" };
      continue;
    }
    const known = P.all.find(same);
    if (known) mergeTerminal(known, t);
    else P.all.push(laneFromLabels(name, t));
  }

  const claimed = new Set();
  for (const P of projects.values()) {
    const nodes = [...(P.coordinator ? [P.coordinator] : []), ...P.all];
    for (const n of nodes) {
      n.status = liveStatus(n, agentMap, termMap);
      // A state nothing knows may be a lost link. It may also be a terminal that is gone, so a machine
      // that answers for another terminal is not called disconnected. With the lost lane alone on its
      // machine the two cannot be told apart: `bosun status` does not say whether a machine is connected.
      n.offline = n.status === "unknown" && Boolean(n.machine && n.address) && !machinesUp.has(n.machine);
      n.since = stateSince(n.address, agentSince, termMap, times);
      if (n.address) claimed.add(n.address);
    }
    const byId = new Map(P.all.map((l) => [l.lane_id, l]));
    const byAddr = new Map(P.all.filter((l) => l.address).map((l) => [l.address, l]));
    const coordIds = P.coordinator ? new Set([P.coordinator.lane_id, P.coordinator.address].filter(Boolean)) : new Set();
    // `bosun coordinator stop` clears the record but not its lanes' parent: a parent that is no listed lane
    // is still the coordinator's.
    const coordParent = (id) => Boolean(id) && (coordIds.has(id) || (!byId.has(id) && !byAddr.has(id)));
    for (const l of P.all) {
      // The lane that opened it: by lane_id (status file) or address (bosun.parent label), else by
      // the terminal's own parent.
      let up = null;
      if (l.parent && !coordParent(l.parent)) up = byId.get(l.parent) ?? byAddr.get(l.parent) ?? null;
      if (!up && !l.parent && l.termParent && !coordIds.has(l.termParent)) up = byAddr.get(l.termParent) ?? null;
      // The coordinator opens every reviewer: show it under the lane it reviews, the latest on its issue
      // (latest = last in P.all: the order opened from the status file, the terminals' order for label-only lanes).
      if (coordParent(l.parent) && l.issue && REVIEWERS.includes(l.role)) {
        up = P.all.findLast((b) => b.issue === l.issue && REVIEWED.includes(b.role)) ?? null;
      }
      if (up && up !== l && !isAncestor(l, up)) up.children.push(l);
      else P.lanes.push(l);
      l.up = up && up !== l ? up : null;
    }
    for (const l of P.all) delete l.up;
    delete P.all;
  }

  // Everything else that reports a status: not a bosun lane.
  const others = agentList.filter((a) => !claimed.has(a.address));
  const list = [...projects.values()].sort((a, b) => a.name.localeCompare(b.name));
  return { projects: list, others };
}

// Would hanging `l` under `up` close a loop (a parent chain that comes back)?
function isAncestor(l, up) {
  for (let n = up, i = 0; n && i < 64; n = n.up, i++) if (n === l) return true;
  return false;
}

// The most urgent status in a subtree, for a folded row.
export function urgent(nodes) {
  let top = null;
  const walk = (n) => {
    const s = dotStatus(n);
    if (top === null || (RANK[s] ?? 0) > (RANK[top] ?? 0)) top = s;
    n.children?.forEach(walk);
  };
  nodes.forEach(walk);
  return top;
}

// Share of the foreground mixed into `muted` for the group's project names and count: plain `muted` and
// `dim` fall under 4.5:1 on a light sidebar's hover and selected fills (tree.test.js states the colours).
export const QUIET_SHARE = 0.3;

// A quiet lane's or coordinator's title (idle, done, exited, not seen) is `muted`, which alone is under 4.5:1 on a light sidebar's
// hover and selected fills; this share of the foreground is enough to reach it.
export const TITLE_SHARE = 0.1;
export const quietTitle = (n) => ["idle", "done", "exited", "unknown"].includes(dotStatus(n));

// The "Needs you" group: every coordinator and lane, of any project, whose dot is blocked, in tree
// order. Folds don't matter here: that is the point. `node` is the tree's own node, so a click and the
// menu act on the lane itself. Parked lanes carry no report, so they are never blocked.
// The label is the issue id, but a reviewer's is its lane id, as is that of any two rows that would
// read the same. Both drop the project's own prefix: the row names the project already, and the part
// that differs is what has to fit.
export function needsYou(tree, now) {
  const out = [];
  for (const project of tree.projects) {
    const short = (id) => shortId(project.name, id);
    const rows = [];
    const walk = (node) => {
      if (dotStatus(node) === "blocked") {
        const id = node === project.coordinator ? "coordinator" : short(node.lane_id);
        rows.push({
          key: `bs-n-${project.name}/${node.lane_id}`,
          project,
          node,
          id,
          label: node.issue && !REVIEWERS.includes(node.role) ? short(node.issue) : id,
          mark: [node.mark ?? (node.phase === "failed" ? "failed" : "needs you"), age(node, now)].filter(Boolean).join(" · "),
        });
      }
      node.children.forEach(walk);
    };
    if (project.coordinator) walk(project.coordinator);
    project.lanes.forEach(walk);
    const seen = new Map();
    for (const r of rows) seen.set(r.label, (seen.get(r.label) ?? 0) + 1);
    for (const { id, label, ...r } of rows) out.push({ ...r, label: seen.get(label) > 1 ? id : label });
  }
  return out;
}

// A long group would push the tree out of view: folded, it shows its first rows. A row whose menu is
// open stays, or newer blocked lanes could hide it with the menu still open.
export const NEEDS_SHOWN = 5;
export function needsShown(rows, folded, menuKey) {
  const shown = folded ? rows.filter((r, i) => i < NEEDS_SHOWN || r.key === menuKey) : rows;
  return { shown, more: rows.length - shown.length };
}

// Every age the sidebar shows or has in a tooltip, as one string: a redraw is due when it changes.
export function agesKey(tree, now) {
  const out = [];
  const walk = (n) => { out.push(age(n, now)); n.children.forEach(walk); };
  for (const p of tree.projects) {
    if (p.coordinator) walk(p.coordinator);
    p.lanes.forEach(walk);
  }
  return out.join(" ");
}

// Every address in tree order (what the person sees top to bottom), for setAgentOrder.
export function treeOrder(tree) {
  const out = [];
  const walk = (n) => {
    if (n.address) out.push(n.address);
    n.children.forEach(walk);
  };
  for (const p of tree.projects) {
    if (p.coordinator) out.push(...(p.coordinator.address ? [p.coordinator.address] : []));
    p.lanes.forEach(walk);
  }
  for (const a of tree.others) out.push(a.address);
  return [...new Set(out)];
}

// How a PR reads in a row: "#9", plus a mark for checks, and which theme color it takes.
export function prBadge(pr) {
  if (!pr) return null;
  const mark = { passing: "✓", failing: "✗", pending: "…" }[pr.checks] ?? "";
  let tone = "muted";
  if (pr.state === "merged") tone = "done";
  else if (pr.state === "closed") tone = "dim";
  else if (pr.checks === "failing") tone = "blocked";
  else if (pr.state === "draft") tone = "dim";
  else if (pr.checks === "passing") tone = "done";
  else if (pr.checks === "pending") tone = "working";
  const words = [pr.state, pr.checks && pr.checks !== "none" ? `checks ${pr.checks}` : null].filter(Boolean).join(", ");
  return { text: `#${pr.number}${mark ? " " + mark : ""}`, tone, tip: `PR #${pr.number}: ${words} · click for details` };
}

// The group of parked lanes: its header text, the status of its worst PR (a dot while folded, a
// rail cell) and a tooltip naming each PR. A failing PR needs the owner most, then a pending one
// (not yet safe to merge), then a passing one; a draft or unchecked PR adds no dot.
export function parkedSummary(parked) {
  if (!parked?.length) return null;
  const of = (l) => (l.pr.state === "draft" ? null : { failing: "blocked", passing: "done", pending: "working" }[l.pr.checks] ?? null);
  const order = ["blocked", "working", "done"];
  const status = parked.map(of).filter(Boolean).sort((a, b) => order.indexOf(a) - order.indexOf(b))[0] ?? null;
  const tip = `Open PRs · ${parked.length}: ` + parked.map((l) => `#${l.pr.number}${l.pr.checks && l.pr.checks !== "none" ? ` ${l.pr.checks}` : ""}`).join(", ");
  return { text: `Open PRs · ${parked.length}`, status, tip };
}

// The ratchet badge: shown only while it is on.
export function ratchetBadge(r) {
  if (!r || !r.on) return null;
  const tip = ["Ratchet on", r.phase ? `phase ${r.phase}` : null, r.until ? `until ${r.until}` : null].filter(Boolean).join(", ");
  return { text: r.phase ? `ratchet · ${r.phase}` : "ratchet", tip };
}

// Share of the foreground mixed into the theme's `working` colour for the capacity word; with it the
// word reads at 4.5:1 on the real themes' sidebar and hover fill (tree.test.js states the colours). A
// brighter amber than the real ones (e.g. #f0c040) would not hold on a light hover fill at this share.
export const CAPACITY_SHARE = 0.5;

// The lane capacity. `text` is set only when a cap is reached ("builders full", "reviews full", "both full"):
// the next open of that kind waits. `tip` has the full counts; null when no cap applies.
export function capacityBadge(c) {
  const count = (u) => (u && Number.isInteger(u.cap) && Number.isInteger(u.used) ? u : null);
  const b = count(c?.builders);
  const r = count(c?.reviewers);
  if (!b && !r) return null;
  const full = [b && b.used >= b.cap ? "builders" : null, r && r.used >= r.cap ? "reviews" : null].filter(Boolean);
  const tip = [b ? `Builder lanes ${b.used} of ${b.cap}` : null, r ? `reviewer lanes ${r.used} of ${r.cap}` : null]
    .filter(Boolean).join(", ") + (full.length ? ": full, the next open of that kind waits" : "");
  return { text: full.length === 2 ? "both full" : full.length ? `${full[0]} full` : null, tip };
}

// The priority chip of a ready row: "P1", tinted with a theme color name (P0 blocked, P1 working).
export function priorityChip(priority) {
  return { text: `P${priority}`, tone: priority === 0 ? "blocked" : priority === 1 ? "working" : "dim" };
}

// The ids view.js gives the rows that have a menu: lanes (and their reviewers), parked lanes, coordinators
// and the "Needs you" rows.
export function menuRowKeys(tree) {
  const keys = new Set();
  const walk = (p, l) => { keys.add(`bs-row-${p.name}/${l.lane_id}`); (l.children ?? []).forEach((k) => walk(p, k)); };
  for (const p of tree.projects) {
    if (p.coordinator) keys.add(`bs-c-${p.name}`);
    p.lanes.forEach((l) => walk(p, l));
    for (const l of p.parked) keys.add(`bs-pk-${p.name}/${l.lane_id}`);
  }
  for (const r of needsYou(tree)) keys.add(r.key);
  return keys;
}

// Fold or unfold `key` on the sidebar state ({ folds, menuKey, menuSnap }). A fold hides rows without
// removing them from the tree, so an open right-click menu is closed here: the popover of a hidden row
// sends no close event, and the menu would reopen with frozen entries when the row is shown again.
export function isFolded(folds, key, dflt) {
  return typeof folds[key] === "boolean" ? folds[key] : dflt;
}

export function toggleFold(state, key, dflt) {
  state.folds[key] = !isFolded(state.folds, key, dflt);
  state.menuKey = null;
  state.menuSnap = null;
}
