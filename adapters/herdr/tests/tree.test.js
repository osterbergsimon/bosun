// node --test adapters/herdr/tests  (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { fileURLToPath } from "node:url";
import { buildTree, parseStatus, treeOrder, prBadge, priorityChip, ratchetBadge, capacityBadge, CAPACITY_SHARE, urgent, liveStatus, reportMark, dotStatus, rowMeta, rowTitle, sharesPr, railLanes, rowTip, railTip, markColor, parkedSummary, needsYou, menuRowKeys, toggleFold, isFolded, QUIET_SHARE, needsShown, NEEDS_SHOWN, TITLE_SHARE, coordinatorLine } from "../mods/bosun-sidebar/tree.js";

const fixturePath = fileURLToPath(new URL("../mods/bosun-sidebar/fixture.json", import.meta.url));
const fixture = () => parseStatus(readFileSync(fixturePath, "utf8"));

const term = (address, labels = {}, extra = {}) => ({ address, labels, parent: null, state: "live", status: "idle", ...extra });

test("fixture: projects sorted, coordinator, lanes nested by parent", () => {
  const tree = buildTree(fixture(), [], []);
  assert.deepEqual(tree.projects.map((p) => p.name), ["bosun", "orchard"]);
  const [bosun, orchard] = tree.projects;
  assert.equal(bosun.coordinator.lane_id, "bosun-coord");
  assert.equal(bosun.ready_count, 4);
  assert.deepEqual(bosun.lanes.map((l) => l.lane_id), ["hka-3", "eny-6"]);
  assert.deepEqual(bosun.lanes[0].children.map((l) => l.lane_id), ["hka-3-r1"]);
  assert.equal(orchard.coordinator, null);
  assert.equal(orchard.ratchet.on, true);
  assert.deepEqual(orchard.lanes.map((l) => l.lane_id), ["away-12"]);
});

test("without a terminal in sight, the file's status is used", () => {
  const tree = buildTree(fixture(), [], []);
  assert.equal(tree.projects[0].lanes[1].status, "blocked");
  assert.equal(buildTree({ projects: [{ name: "x", lanes: [{ lane_id: "a", status: "bogus" }] }] }).projects[0].lanes[0].status, "unknown");
});

test("live status: agents() beats terminals() beats the file", () => {
  const terms = [term("t7", {}, { status: "working" }), term("t8", {}, { status: "error" }), term("t9", {}, { state: "exited" })];
  const tree = buildTree(fixture(), terms, [{ address: "t3", status: "blocked" }]);
  const b = tree.projects[0];
  assert.equal(b.coordinator.status, "blocked");
  assert.equal(b.lanes[0].status, "working");
  assert.equal(b.lanes[1].status, "blocked");
  assert.equal(b.lanes[0].children[0].status, "exited");
});

test("no CLI: the tree comes from bosun.* labels and terminal parents", () => {
  const terms = [
    term("t3", { "bosun.project": "demo", "bosun.role": "coordinator", "bosun.lane": "c" }),
    term("t4", { "bosun.project": "demo", "bosun.role": "builder", "bosun.lane": "b1", "bosun.issue": "d-1", "bosun.tier": "standard" }, { parent: "t3", status: "working" }),
    term("t5", { "bosun.project": "demo", "bosun.role": "reviewer", "bosun.lane": "b1-r" }, { parent: "t4" }),
    term("t6", {}, {}),
  ];
  const agents = [{ address: "t4", status: "working" }, { address: "t6", status: "idle" }];
  const tree = buildTree(null, terms, agents);
  assert.equal(tree.projects.length, 1);
  const p = tree.projects[0];
  assert.equal(p.coordinator.address, "t3");
  assert.deepEqual(p.lanes.map((l) => l.lane_id), ["b1"]);
  assert.equal(p.lanes[0].issue, "d-1");
  assert.deepEqual(p.lanes[0].children.map((l) => l.lane_id), ["b1-r"]);
  assert.deepEqual(tree.others.map((a) => a.address), ["t6"]);
});

test("a live terminal fills what the file lacks and is not listed twice", () => {
  const status = fixture();
  status.projects[0].lanes[2].address = null;
  const terms = [term("t20", { "bosun.project": "bosun", "bosun.lane": "eny-6", "bosun.role": "builder" }, { status: "working" })];
  const tree = buildTree(status, terms, [{ address: "t20", status: "working" }]);
  const lanes = tree.projects[0].lanes;
  assert.equal(lanes.length, 2);
  assert.equal(lanes[1].address, "t20");
  assert.equal(lanes[1].status, "working");
  assert.equal(tree.others.length, 0);
});

test("a parent loop does not lose lanes", () => {
  const status = { projects: [{ name: "x", lanes: [
    { lane_id: "a", parent: "b", role: "builder" },
    { lane_id: "b", parent: "a", role: "reviewer" },
  ] }] };
  const tree = buildTree(status, [], []);
  const p = tree.projects[0];
  const count = (ns) => ns.reduce((n, l) => n + 1 + count(l.children), 0);
  assert.equal(count(p.lanes), 2);
});

test("treeOrder follows the tree, others last", () => {
  const tree = buildTree(fixture(), [], [{ address: "t99", status: "idle" }]);
  assert.deepEqual(treeOrder(tree), ["t3", "t7", "t9", "t8", "t12", "t99"]);
});

test("badges and urgency", () => {
  assert.equal(prBadge(null), null);
  assert.deepEqual(prBadge({ number: 9, state: "open", checks: "failing" }).tone, "blocked");
  assert.equal(prBadge({ number: 9, state: "open", checks: "passing" }).text, "#9 ✓");
  assert.equal(prBadge({ number: 3, state: "merged", checks: "none" }).tone, "done");
  assert.equal(ratchetBadge(null), null);
  assert.equal(ratchetBadge({ on: false }), null);
  assert.equal(ratchetBadge({ on: true, phase: "build", until: null }).text, "ratchet · build");
  assert.equal(urgent([{ status: "idle", children: [{ status: "blocked", children: [] }] }]), "blocked");
  assert.equal(liveStatus({ phase: "merged" }, new Map(), new Map()), "done");
});

test("parseStatus refuses garbage", () => {
  assert.throws(() => parseStatus("{}"));
  assert.throws(() => parseStatus("not json"));
});

test("bosun.parent as the pipeline writes it (the parent's address) nests too", () => {
  const terms = [
    term("t3", { "bosun.project": "d", "bosun.role": "coordinator", "bosun.lane": "c" }),
    term("t4", { "bosun.project": "d", "bosun.role": "builder", "bosun.lane": "b", "bosun.parent": "t3" }),
    term("t5", { "bosun.project": "d", "bosun.role": "reviewer", "bosun.lane": "r", "bosun.parent": "t4" }),
  ];
  const p = buildTree(null, terms, []).projects[0];
  assert.deepEqual(p.lanes.map((l) => l.lane_id), ["b"]);
  assert.deepEqual(p.lanes[0].children.map((l) => l.lane_id), ["r"]);
});

test("ready: kept per project, bad rows dropped, priority clamped", () => {
  const [bosun, orchard] = buildTree(fixture(), [], []).projects;
  assert.deepEqual(bosun.ready.map((r) => r.id), ["bosun-aaa.1", "bosun-aaa.2", "bosun-aaa.3", "bosun-aaa.4"]);
  assert.equal(bosun.ready[0].priority, 0);
  assert.equal(orchard.ready.length, 2);
  const odd = buildTree({ projects: [{ name: "x", ready: [null, { title: "no id" }, { id: "x-1", priority: 9 }] }] }).projects[0];
  assert.deepEqual(odd.ready, [{ id: "x-1", title: "", priority: 2, type: null }]);
  assert.deepEqual(buildTree({ projects: [{ name: "x" }] }).projects[0].ready, []);
});

test("priorityChip: P0 blocked, P1 working, the rest dim", () => {
  assert.deepEqual(priorityChip(0), { text: "P0", tone: "blocked" });
  assert.deepEqual(priorityChip(1), { text: "P1", tone: "working" });
  assert.deepEqual(priorityChip(3), { text: "P3", tone: "dim" });
});

const lane = (lane_id, role, extra = {}) => ({ lane_id, role, issue: "orc-1", parent: "coord", ...extra });
const orchard = (lanes) => buildTree({ projects: [{ name: "orchard", coordinator: { lane_id: "coord", address: "t1" }, lanes }] }).projects[0];
const shape = (ns) => ns.map((n) => (n.children.length ? [n.lane_id, shape(n.children)] : n.lane_id));

test("a reviewer the coordinator opened nests under the builder or debugger of its issue", () => {
  const p = orchard([
    lane("rev", "reviewer"), // listed before its builder: order must not matter
    lane("b", "builder"),
    lane("design", "design-reviewer"),
    lane("d", "debugger", { issue: "orc-2" }),
    lane("rev2", "reviewer", { issue: "orc-2" }),
  ]);
  assert.deepEqual(shape(p.lanes), [["b", ["rev", "design"]], ["d", ["rev2"]]]);
  assert.equal(p.lanes[0].children[0].parent, "coord"); // the recorded parent is untouched
});

test("other lanes stay where they are", () => {
  const p = orchard([
    lane("b", "builder"),
    lane("scout", "scout"), // not a reviewer
    lane("other", "reviewer", { issue: "orc-9" }), // no builder on its issue
    lane("owner", "reviewer", { parent: null }), // not opened by the coordinator
    lane("none", "reviewer", { issue: null }),
    lane("bn", "builder", { issue: null }),
  ]);
  assert.deepEqual(shape(p.lanes), ["b", "scout", "other", "owner", "none", "bn"]);
});

test("two builders on one issue: the reviewer goes under the one opened last", () => {
  const p = orchard([lane("old", "builder"), lane("new", "builder"), lane("rev", "reviewer")]);
  assert.deepEqual(shape(p.lanes), ["old", ["new", ["rev"]]]);
});

test("no CLI: a reviewer whose bosun.parent is the coordinator's address nests by issue", () => {
  const lb = (role, id, extra = {}) => ({ "bosun.project": "d", "bosun.role": role, "bosun.lane": id, ...extra });
  const terms = [
    term("t3", lb("coordinator", "c")),
    term("t4", lb("builder", "b", { "bosun.issue": "d-1", "bosun.parent": "t3" })),
    term("t5", lb("reviewer", "r", { "bosun.issue": "d-1", "bosun.parent": "t3" })),
  ];
  assert.deepEqual(shape(buildTree(null, terms, []).projects[0].lanes), [["b", ["r"]]]);
});

test("a report that needs someone marks its lane", () => {
  const [bosun] = buildTree(fixture(), [], []).projects;
  const [hka, eny] = bosun.lanes;
  assert.equal(eny.mark, "needs you");
  assert.equal(hka.children[0].mark, "1 major");
  assert.equal(hka.mark, null);
});

test("the mark goes when the status file drops the report", () => {
  const status = fixture();
  status.projects[0].lanes[2].report = null; // what `lane send` leaves
  assert.equal(buildTree(status, [], []).projects[0].lanes[1].mark, null);
});

test("reportMark words", () => {
  const mark = (r) => reportMark({ status: "done", verdict: null, counts: null, summary: null, ...r });
  assert.equal(mark({ status: "blocked" }), "needs you");
  assert.equal(mark({ status: "failed" }), "failed");
  assert.equal(mark({ status: "needs-tier" }), "needs tier");
  assert.equal(mark({ verdict: "block", counts: "blocker 2 · major 1 · minor 0 · nit 0" }), "2 blockers");
  assert.equal(mark({ verdict: "block", counts: "blocker 0 · major 3" }), "3 majors");
  assert.equal(mark({ verdict: "block" }), "blocks merge");
  assert.equal(mark({ status: "blocked", verdict: "block" }), "needs you");
  assert.equal(mark({ verdict: "approve" }), null);
  assert.equal(mark({}), null);
  assert.equal(reportMark(null), null);
});

test("a marked lane's dot asks for attention unless it is working again; folded rows see it", () => {
  assert.equal(dotStatus({ mark: "needs you", status: "done" }), "blocked");
  assert.equal(dotStatus({ mark: "needs you", status: "working" }), "working");
  assert.equal(dotStatus({ mark: null, status: "done" }), "done");
  assert.equal(urgent([{ status: "idle", children: [{ status: "done", mark: "failed", children: [] }] }]), "blocked");
});

const lane1 = (extra = {}) => ({
  lane_id: "demo-1", issue: "demo-1", issue_title: "Faster import", role: "builder", tier: "standard",
  branch: "demo-1-import", phase: "reported", address: "t9", status: "done", report: null, mark: null, children: [], ...extra,
});
const needs = { mark: "needs you", report: { status: "blocked", summary: "which flag name?" } };

test("a review's mark counts the findings of the worst severity, as nouns", () => {
  const block = (counts) => reportMark({ status: "done", verdict: "block", counts });
  assert.equal(block("blocker 2 · major 5"), "2 blockers");
  assert.equal(block("blocker 1 · major 0"), "1 blocker");
  assert.equal(block("blocker 0 · major 12"), "12 majors");
  assert.equal(block("blocker 0 · major 1"), "1 major");
  assert.equal(block(null), "blocks merge");
});

test("row tooltip: the tier, and the mark in place of the status and the phase reported", () => {
  const plain = rowTip(lane1());
  assert.match(plain, /^builder · Done$/m);
  assert.match(plain, /^phase reported$/m);
  assert.match(plain, /^tier standard$/m);
  const marked = rowTip(lane1(needs));
  assert.match(marked, /^builder · needs you$/m);
  assert.doesNotMatch(marked, /Done|phase reported/);
  assert.match(marked, /^report: which flag name\?$/m);
});

test("a folded row's tooltip says the marks of the lanes it hides", () => {
  const rev = lane1({ lane_id: "demo-1-r", role: "reviewer", mark: "2 blockers", report: { summary: "x" } });
  const l = lane1({ children: [lane1({ role: "scout", children: [rev] })] });
  assert.match(rowTip(l, true), /^reviewer: 2 blockers$/m);
  assert.doesNotMatch(rowTip(l, false), /blockers/);
});

test("a long report summary is cut in both tooltips", () => {
  const l = lane1({ mark: "failed", report: { summary: "word ".repeat(60) } });
  for (const tip of [rowTip(l), railTip(l)]) {
    const line = tip.split("\n").find((s) => s.startsWith("report: "));
    assert.ok(line.length <= "report: ".length + 160, `${line.length}`);
    assert.ok(line.endsWith("…"));
  }
});

test("line 2 leaves the issue id off a nested reviewer row", () => {
  const parent = lane1();
  const rev = lane1({ role: "reviewer", tier: "deep", phase: "started" });
  assert.equal(rowMeta(rev, parent), "deep");
  assert.equal(rowMeta({ ...rev, role: "design-reviewer" }, parent), "deep");
  assert.equal(rowMeta(rev, null), "demo-1 · deep");
  assert.equal(rowMeta({ ...rev, issue: "demo-2" }, parent), "demo-2 · deep");
  assert.equal(rowMeta({ ...rev, role: "scout" }, parent), "demo-1 · deep");
  assert.equal(rowMeta(lane1(needs), null), "demo-1 · standard");
  assert.equal(rowMeta(lane1({ issue_title: null, tier: null }), null), "reported");
});

test("a lane's row shows its model label in place of the tier; the tier stays in the tooltip, and a lane from before the label still shows its tier", () => {
  const terms = [
    term("t3", { "bosun.project": "demo", "bosun.role": "coordinator", "bosun.lane": "c" }),
    term("t4", { "bosun.project": "demo", "bosun.role": "builder", "bosun.lane": "b", "bosun.issue": "d-1",
      "bosun.tier": "standard", "bosun.model": "deepseek-v4-pro" }),
    term("t5", { "bosun.project": "demo", "bosun.role": "builder", "bosun.lane": "old", "bosun.issue": "d-2",
      "bosun.tier": "standard" }),
  ];
  const [l, old] = buildTree(null, terms, []).projects[0].lanes;
  assert.equal(l.model, "deepseek-v4-pro");
  assert.equal(rowMeta(l, null), "deepseek-v4-pro");
  assert.match(rowTip(l), /^tier standard$/m);
  assert.doesNotMatch(rowTip(l), /^model /m);
  assert.equal(old.model, null);
  assert.equal(rowMeta(old, null), "standard");
});

test("a live terminal's model label fills a lane from the status file", () => {
  const status = { projects: [{ name: "demo", lanes: [
    { lane_id: "b", issue: "d-1", role: "builder", tier: "standard", phase: "started", address: "t4" },
  ] }] };
  const terms = [term("t4", { "bosun.project": "demo", "bosun.lane": "b", "bosun.role": "builder",
    "bosun.model": "claude:opus" })];
  const l = buildTree(status, terms, []).projects[0].lanes[0];
  assert.equal(l.model, "claude:opus");
  assert.equal(rowMeta(l, null), "claude:opus");
  assert.match(rowTip(l), /^tier standard$/m);
});

test("status-only and parked lanes show the model from the status file; a pre-change parked lane falls back to its tier", () => {
  const status = { projects: [{ name: "x", lanes: [
    { lane_id: "a", issue: "x-1", issue_title: "Status lane", role: "builder", tier: "standard",
      model: "deepseek-v4-flash", phase: "started" },
  ], parked: [
    { lane_id: "p", issue: "x-2", issue_title: "Parked lane", role: "builder", tier: "standard",
      model: "deepseek-v4-flash", pr: { number: 7, state: "open", checks: "passing" } },
    { lane_id: "old", issue: "x-3", issue_title: "Old parked lane", role: "builder", tier: "deep",
      pr: { number: 8, state: "open", checks: "passing" } },
  ] }] };
  const p = buildTree(status, [], []).projects[0];
  assert.equal(p.lanes[0].model, "deepseek-v4-flash");
  assert.equal(rowMeta(p.lanes[0], null), "x-1 · deepseek-v4-flash");
  assert.equal(p.parked[0].model, "deepseek-v4-flash");
  assert.equal(rowMeta(p.parked[0], null), "x-2 · deepseek-v4-flash");
  assert.match(rowTip(p.parked[0]), /^tier standard$/m);
  assert.equal(p.parked[1].model, null);
  assert.equal(rowMeta(p.parked[1], null), "x-3 · deep");
  assert.match(rowTip(p.parked[1]), /^tier deep$/m);
});

test("a coordinator's row shows its model label in place of the tier, falling back to the tier", () => {
  const terms = [
    term("t3", { "bosun.project": "demo", "bosun.role": "coordinator", "bosun.lane": "c",
      "bosun.tier": "deep", "bosun.model": "claude:opus" }),
  ];
  const c = buildTree(null, terms, []).projects[0].coordinator;
  assert.equal(c.model, "claude:opus");
  assert.equal(coordinatorLine(c, 0), "claude:opus");
  assert.equal(coordinatorLine({ status: "idle", tier: "deep" }, 0), "deep");
});

// WCAG 2 contrast of two #rrggbb colors.
function contrast(a, b) {
  const lum = (hex) => [1, 3, 5].map((i) => parseInt(hex.slice(i, i + 2), 16) / 255)
    .map((c) => (c <= 0.04045 ? c / 12.92 : ((c + 0.055) / 1.055) ** 2.4))
    .reduce((sum, c, i) => sum + c * [0.2126, 0.7152, 0.0722][i], 0);
  const [hi, lo] = [lum(a), lum(b)].sort((x, y) => y - x);
  return (hi + 0.05) / (lo + 0.05);
}

test("the mark's text color reads at 4.5:1 on the light sidebar and its hover fill", () => {
  const red = markColor("#c93c2c", "#1f1f1f");
  for (const bg of ["#f1f1ee", "#e6e6e3"]) assert.ok(contrast(red, bg) >= 4.5, `${red} on ${bg}`);
  assert.equal(markColor("#c93c2cff", "#1f1f1fff"), red);
  assert.equal(markColor("#c93c2c", undefined), "#c93c2c");
});

test("the capacity word reads at 4.5:1 on each real theme's sidebar and hover fill", () => {
  // `working`, `foreground`, `chrome` (the sidebar) and `hover` (over chrome), read from herdr-app's own
  // themes() (herdr-app check on a mod that prints them): paper, win98 (light), graphite (dark).
  const themes = {
    paper: { working: "#9a6700", foreground: "#1b1b1e", bgs: ["#f1f1ee", "#e5e5e2"] },
    win98: { working: "#808000", foreground: "#000000", bgs: ["#f1f1ee", "#dfdfdf"] },
    graphite: { working: "#e5c07b", foreground: "#eeeeef", bgs: ["#101114", "#1c1d21"] },
  };
  for (const [name, th] of Object.entries(themes)) {
    const word = markColor(th.working, th.foreground, CAPACITY_SHARE);
    for (const bg of th.bgs) assert.ok(contrast(word, bg) >= 4.5, `${name}: ${word} on ${bg}`);
  }
});

test("a summary cut through an emoji leaves no half character", () => {
  const l = lane1({ mark: "failed", report: { summary: `${"x".repeat(158)}\u{1F600}${"y".repeat(20)}` } });
  for (const tip of [rowTip(l), railTip(l)]) {
    assert.ok(tip.isWellFormed(), "lone surrogate in the tooltip");
    assert.ok(tip.includes(`report: ${"x".repeat(158)}\u{1F600}…`));
  }
});

test("a marked row's tooltip still says exited, not seen, working or idle", () => {
  for (const [status, word] of [["exited", "Exited"], ["unknown", "Not seen"], ["working", "Working"], ["idle", "Idle"]]) {
    assert.match(rowTip(lane1({ ...needs, status })), new RegExp(`^builder · needs you · ${word}$`, "m"));
  }
  for (const status of ["done", "blocked"]) assert.match(rowTip(lane1({ ...needs, status })), /^builder · needs you$/m);
});

test("a marked row with a PR gives the tier's room to the id", () => {
  const pr = { number: 128, state: "open", checks: "failing" };
  assert.equal(rowMeta(lane1({ ...needs, role: "design-reviewer", pr }), null), "demo-1");
  assert.equal(rowMeta(lane1({ pr }), null), "demo-1 · reported · standard");
  assert.equal(rowMeta(lane1(needs), null), "demo-1 · standard");
  assert.equal(rowMeta(lane1({ ...needs, role: "reviewer", pr }), lane1()), "standard");
});

test("capacity badge: a word only when a cap is reached, counts in the tip, nothing without a cap", () => {
  const b = (u, c) => ({ used: u, cap: c });
  assert.equal(capacityBadge(null), null);
  assert.equal(capacityBadge({ builders: b(2, null), reviewers: b(0, null) }), null);
  const ok = capacityBadge({ builders: b(3, 4), reviewers: b(1, 2) });
  assert.equal(ok.text, null);
  assert.equal(ok.tip, "Builder lanes 3 of 4, reviewer lanes 1 of 2");
  assert.equal(capacityBadge({ builders: b(4, 4), reviewers: b(0, 2) }).text, "builders full");
  assert.equal(capacityBadge({ builders: b(1, 4), reviewers: b(2, 2) }).text, "reviews full");
  assert.equal(capacityBadge({ builders: b(4, 4), reviewers: b(2, 2) }).text, "both full");
  assert.equal(capacityBadge({ builders: b(1, 4), reviewers: b(0, null) }).tip, "Builder lanes 1 of 4");
  assert.equal(buildTree(fixture(), [], []).projects[0].capacity.builders.cap, 3);
});

test("markColor takes the share of text color to mix in", () => {
  assert.equal(markColor("#ff0000", "#000000", 0.5), "#800000");
  assert.equal(markColor("#ff0000", "#000000"), markColor("#ff0000", "#000000", 0.15));
});

test("parked: closed lanes with an open PR, no address, no phase, never focusable", () => {
  const status = { projects: [{ name: "x", lanes: [], parked: [
    { lane_id: "a-1", issue: "x-1", role: "builder", tier: "standard", address: "t9", phase: "closed", status: "working", pr: { number: 7, state: "open", checks: "passing" } },
    { lane_id: "a-2", issue: "x-2", role: "builder", pr: null },
    null,
  ] }] };
  const live = [{ address: "t9", status: "working" }];
  const tree = buildTree(status, [], live);
  const [l] = tree.projects[0].parked;
  assert.equal(tree.projects[0].parked.length, 1);
  assert.deepEqual([l.lane_id, l.address, l.phase, l.status, l.pr.number], ["a-1", null, null, "exited", 7]);
  assert.deepEqual(tree.projects[0].lanes, []);
  assert.deepEqual(tree.others.map((a) => a.address), ["t9"]); // a reused terminal id stays its own agent
  assert.deepEqual(buildTree({ projects: [{ name: "y" }] }).projects[0].parked, []);
});

test("parked: the row says what it waits on, the group says its worst PR", () => {
  const mk = (n, checks, state = "open") => ({ lane_id: `l${n}`, issue: `x-${n}`, role: "builder", tier: "standard", branch: `b${n}`, pr: { number: n, state, checks } });
  const [a] = buildTree({ projects: [{ name: "x", parked: [mk(7, "passing")] }] }).projects[0].parked;
  const tip = rowTip(a);
  assert.match(tip, /builder · lane closed\nPR #7 open, checks passing/);
  assert.doesNotMatch(tip, /Exited/);
  assert.equal(parkedSummary([]), null);
  assert.deepEqual(parkedSummary([mk(7, "passing"), mk(9, "failing"), mk(8, "pending")]),
    { text: "Open PRs · 3", status: "blocked", tip: "Open PRs · 3: #7 passing, #9 failing, #8 pending" });
  assert.equal(parkedSummary([mk(1, "pending"), mk(2, "passing")]).status, "working");
  assert.equal(parkedSummary([mk(1, "none"), mk(2, "passing", "draft")]).status, null);
});

test("two reviewers nested under one builder read apart; a top-level one keeps its role", () => {
  const parent = lane1();
  const r1 = lane1({ lane_id: "demo-1-r1", role: "reviewer" });
  const r2 = lane1({ lane_id: "demo-1-r2", role: "design-reviewer" });
  assert.equal(rowTitle(r1, parent), "demo-1-r1 · reviewer");
  assert.equal(rowTitle(r2, parent), "demo-1-r2 · design-reviewer");
  assert.equal(rowTitle(r1, null), "reviewer");
  assert.equal(rowTitle(parent, null), parent.issue_title);
  assert.match(railTip(r1, parent), /^demo-1-r1$/m);
  assert.doesNotMatch(railTip(r1, null), /demo-1-r1/);
});

test("a reviewer on its parent's PR leaves the badge to the parent", () => {
  const pr = { number: 9, state: "open", checks: "pending" };
  const parent = lane1({ pr });
  assert.equal(sharesPr(lane1({ role: "reviewer", pr: { ...pr } }), parent), true);
  assert.equal(sharesPr(lane1({ role: "reviewer", pr: { ...pr, number: 10 } }), parent), false);
  assert.equal(sharesPr(lane1({ role: "reviewer", pr }), null), false);
  assert.equal(sharesPr(lane1({ role: "scout", pr }), parent), false);
});

test("reviewers still nest when the coordinator record is gone", () => {
  const lane = (o) => ({ issue: "demo-1", tier: "standard", parent: "coord", phase: "started", ...o });
  const status = { projects: [{ name: "orchard", coordinator: null, lanes: [
    lane({ lane_id: "b", role: "builder", address: "orc-1" }),
    lane({ lane_id: "r", role: "reviewer", address: "orc-2" })] }] };
  const [p] = buildTree(status).projects;
  assert.deepEqual(p.lanes.map((l) => [l.lane_id, l.children.map((c) => c.lane_id)]), [["b", ["r"]]]);
});

test("a reviewer shares the PR only when parent and PR match fully, and keeps its tier beside a mark", () => {
  const pr = { number: 9, state: "open", checks: "pending" };
  const parent = lane1({ pr });
  const rev = lane1({ role: "reviewer", pr: { ...pr } });
  assert.equal(sharesPr({ ...rev, pr: { ...pr, checks: "passing" } }, parent), false);
  assert.equal(sharesPr({ ...rev, pr: { ...pr, state: "merged" } }, parent), false);
  assert.equal(sharesPr(rev, lane1({ role: "scout", pr })), false);
  assert.equal(rowMeta({ ...rev, ...needs }, parent), "standard");
});

test("the rail marks only lanes with a parent as nested, however many top-level lanes there are", () => {
  const rev = lane1({ lane_id: "b1-r1", role: "reviewer", children: [] });
  const b1 = lane1({ lane_id: "b1", children: [rev] });
  const b2 = lane1({ lane_id: "b2", children: [] });
  const b3 = lane1({ lane_id: "b3", children: [] });
  assert.deepEqual(railLanes([b1, b2, b3]).map((x) => [x.lane.lane_id, x.up?.lane_id ?? null]),
    [["b1", null], ["b1-r1", "b1"], ["b2", null], ["b3", null]]);
});

const blockedStatus = () => ({ projects: [
  { name: "orchard", coordinator: { lane_id: "orchard-coord", address: "t1", status: "idle" }, lanes: [
    { lane_id: "orc-12", issue: "orchard-12", role: "builder", address: "t2", status: "done", report: { status: "blocked" } },
    { lane_id: "orc-13", issue: "orchard-13", role: "builder", address: "t3", status: "working", report: { status: "blocked" } },
  ] },
  { name: "demo", coordinator: { lane_id: "demo-coord", address: "t4", status: "blocked" }, lanes: [
    { lane_id: "dm-1", issue: "demo-1", role: "builder", address: "t5", status: "idle", parent: "demo-coord" },
    { lane_id: "dm-1-r1", issue: "demo-1", role: "reviewer", address: "t6", status: "done", parent: "demo-coord",
      report: { status: "done", verdict: "block", counts: "blocker 0 · major 2" } },
    { lane_id: "dm-2", role: "scout", phase: "failed", parent: "demo-coord" },
    { lane_id: "dm-3", issue: "demo-3", role: "builder", address: "t7", status: "blocked", parent: "demo-coord" },
  ], parked: [{ lane_id: "dm-0", issue: "demo-0", role: "builder", pr: { number: 1, state: "open", checks: "failing" } }] },
] });

test("needs you: blocked coordinators and lanes of every project, nested and folded ones too", () => {
  const tree = buildTree(blockedStatus(), [], []);
  const state = { folds: {} };
  toggleFold(state, "bs-p-orchard", false);
  assert.equal(isFolded(state.folds, "bs-p-orchard", false), true);
  // In the tree's own order: projects by name, coordinator, then lanes with what nests under them.
  assert.deepEqual(needsYou(tree).map((r) => [r.project.name, r.label, r.mark]), [
    ["demo", "coordinator", "needs you"],
    ["demo", "dm-1-r1", "2 majors"], // a reviewer says which lane it is
    ["demo", "dm-2", "failed"],
    ["demo", "3", "needs you"],
    ["orchard", "12", "needs you"], // orc-13 is at work again
  ]);
  const [coord, rev] = needsYou(tree);
  assert.equal(coord.node, tree.projects[0].coordinator); // click and menu act on the tree's own node
  assert.equal(rev.node.lane_id, "dm-1-r1");
});

test("needs you: live status decides, and nothing blocked means no rows", () => {
  const live = (status) => ["t1", "t2", "t3", "t4", "t5", "t6", "t7"].map((address) => ({ address, status }));
  const calm = blockedStatus();
  calm.projects[1].lanes = calm.projects[1].lanes.filter((l) => l.lane_id !== "dm-2");
  assert.deepEqual(needsYou(buildTree(calm, [], live("working"))), []);
  assert.deepEqual(needsYou(buildTree(null, [], [])), []);
});

test("a group row's menu stays open: menuRowKeys knows it", () => {
  const keys = menuRowKeys(buildTree(blockedStatus(), [], []));
  for (const r of needsYou(buildTree(blockedStatus(), [], []))) assert.ok(keys.has(r.key), r.key);
  assert.ok(keys.has("bs-n-demo/demo-coord"));
  assert.ok(keys.has("bs-n-orchard/orc-12"));
  assert.ok(!keys.has("bs-n-orchard/orc-13"));
});

test("the group's quiet text reads at 4.5:1 on each real theme's sidebar, hover and selected fills", () => {
  // `muted`, `foreground`, `chrome`, then `hover` and `selected` over chrome, from herdr-app's themes().
  const themes = {
    paper: { muted: "#69696b", foreground: "#1b1b1e", bgs: ["#f1f1ee", "#e6e6e3", "#e0e0dd"] },
    graphite: { muted: "#98999b", foreground: "#eeeeef", bgs: ["#101114", "#1d1e21", "#252629"] },
  };
  for (const [name, th] of Object.entries(themes)) {
    const quiet = markColor(th.muted, th.foreground, QUIET_SHARE);
    for (const bg of th.bgs) assert.ok(contrast(quiet, bg) >= 4.5, `${name}: ${quiet} on ${bg}`);
  }
});

const marked = (lane_id, issue, role = "builder", extra = {}) =>
  ({ lane_id, issue, role, status: "done", report: { status: "blocked" }, ...extra });
const labels = (name, lanes) => needsYou(buildTree({ projects: [{ name, lanes }] }, [], [])).map((r) => r.label);

test("needs you labels: without the project's own prefix, so the part that differs is what shows", () => {
  assert.deepEqual(labels("demo-tools", [marked("a", "demo-tools-4f2.13"), marked("b", "demo-tools-4f2.14")]), ["4f2.13", "4f2.14"]);
  // Another prefix, or nothing left after it, stays whole.
  assert.deepEqual(labels("demo", [marked("a", "orc-1"), marked("b", "demo-"), marked("c", "demonstration-2")]), ["orc-1", "demo-", "demonstration-2"]);
});

test("needs you labels: no two rows of a project read the same", () => {
  assert.deepEqual(labels("demo", [
    marked("dm-1", "demo-1"), marked("dm-1-r1", "demo-1", "reviewer"), marked("dm-1-r2", "demo-1", "design-reviewer"),
  ]).sort(), ["1", "dm-1-r1", "dm-1-r2"]);
  // Two lanes of one issue that are not reviewers (a builder and its debugger) go by lane id too.
  assert.deepEqual(labels("demo", [marked("dm-1", "demo-1"), marked("demo-dbg", "demo-1", "debugger"), marked("dm-2", "demo-2")]), ["dm-1", "dbg", "2"]);
});

test("needs you cap: the first rows, then the count of the rest; open shows all", () => {
  const rows = (n) => Array.from({ length: n }, (_, i) => ({ key: `k${i}` }));
  const keys = (r) => r.shown.map((x) => x.key);
  assert.equal(NEEDS_SHOWN, 5);
  assert.deepEqual([keys(needsShown(rows(5), true, null)).length, needsShown(rows(5), true, null).more], [5, 0]);
  assert.deepEqual([keys(needsShown(rows(30), true, null)), needsShown(rows(30), true, null).more], [["k0", "k1", "k2", "k3", "k4"], 25]);
  assert.deepEqual([needsShown(rows(30), false, null).shown.length, needsShown(rows(30), false, null).more], [30, 0]);
  // A row whose menu is open stays when newer blocked lanes push it past the cap.
  const held = needsShown(rows(8), true, "k6");
  assert.deepEqual([keys(held), held.more], [["k0", "k1", "k2", "k3", "k4", "k6"], 2]);
});

const remoteTree = (extra = {}) => buildTree({ projects: [{ name: "demo", lanes: [
  { lane_id: "demo-1", issue: "demo-1", issue_title: "Faster import", role: "builder", tier: "standard", phase: "started", address: "box1/t2", machine: "box1", status: "working", ...extra },
  { lane_id: "demo-2", issue: "demo-2", issue_title: "Rename a flag", role: "builder", tier: "standard", phase: "started", address: "t3", machine: null, status: "working" },
] }] }, [], []).projects[0].lanes;

test("a remote lane carries its machine, on line 2 and in its tooltips", () => {
  const [remote] = remoteTree();
  assert.equal(remote.machine, "box1");
  assert.equal(rowMeta(remote, null), "demo-1 · on box1 · standard");
  assert.match(rowTip(remote), /^machine box1$/m);
  assert.match(railTip(remote), /^machine box1$/m);
});

test("a local lane carries no machine and says nothing of one", () => {
  const [, local] = remoteTree();
  assert.equal(local.machine, null);
  assert.equal(rowMeta(local, null), "demo-2 · standard");
  assert.doesNotMatch(rowTip(local), /machine/);
  assert.doesNotMatch(railTip(local), /machine/);
});

test("a remote lane in an unknown state says its machine is not connected", () => {
  const [remote] = remoteTree({ status: "unknown" });
  assert.match(rowTip(remote), /^machine box1 · not connected$/m);
  assert.match(railTip(remote), /^machine box1 · not connected$/m);
  // Not started yet: there is no terminal to be out of touch with.
  const [requested] = remoteTree({ status: "unknown", phase: "requested", address: null });
  assert.match(rowTip(requested), /^machine box1$/m);
  const [, local] = remoteTree();
  assert.doesNotMatch(rowTip({ ...local, status: "unknown" }), /not connected/);
});

test("a machine that answers for another terminal is not called disconnected", () => {
  const status = { projects: [{ name: "demo", lanes: [
    { lane_id: "demo-1", issue: "demo-1", role: "builder", address: "box1/t2", machine: "box1", status: "unknown" },
    { lane_id: "demo-2", issue: "demo-2", role: "builder", address: "box2/t2", machine: "box2", status: "unknown" },
  ] }] };
  const term = (address, state = "live") => ({ address, labels: {}, state, status: "working" });
  const [one, two] = buildTree(status, [term("box1/t3"), term("box2/t3", "finished")], []).projects[0].lanes;
  assert.match(rowTip(one), /^machine box1$/m);
  assert.match(railTip(one), /^machine box1$/m);
  assert.match(rowTip(two), /^machine box2 · not connected$/m);
});

test("a marked remote row with its own PR badge leaves the id off for the machine", () => {
  const lane = { lane_id: "demo-1", issue: "demo-1", issue_title: "Faster import", role: "builder", tier: "standard",
    phase: "reported", machine: "box1", mark: "2 blockers", pr: { number: 5, state: "open", checks: "failing" } };
  assert.equal(rowMeta(lane, null), "on box1");
  assert.equal(rowMeta(lane, null, true), "on box1");
  assert.equal(rowMeta({ ...lane, machine: null }, null), "demo-1");
  assert.equal(rowMeta({ ...lane, pr: null }, null), "demo-1 · on box1 · standard");
});

test("a quiet lane's title reads at 4.5:1 on each real theme's sidebar, hover and selected fills", () => {
  // `muted`, `foreground`, `chrome`, then `hover` and `selected` over chrome, from herdr-app's themes().
  const themes = {
    paper: { muted: "#69696b", foreground: "#1b1b1e", bgs: ["#f1f1ee", "#e6e6e3", "#e0e0dd"] },
    graphite: { muted: "#98999b", foreground: "#eeeeef", bgs: ["#101114", "#1d1e21", "#262629"] },
    ink: { muted: "#96989c", foreground: "#eeeeef", bgs: ["#0c1016", "#191d23", "#22262b"] },
    moss: { muted: "#979a99", foreground: "#eeeeef", bgs: ["#0e1311", "#1b201e", "#242826"] },
  };
  for (const [name, th] of Object.entries(themes)) {
    const title = markColor(th.muted, th.foreground, TITLE_SHARE);
    for (const bg of th.bgs) assert.ok(contrast(title, bg) >= 4.5, `${name}: ${title} on ${bg}`);
  }
});
