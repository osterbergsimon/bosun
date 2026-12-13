import { test } from "node:test";
import assert from "node:assert/strict";
import { ageText, agesKey, buildTree, lineTwo, needsYou, rowTip, coordinatorLine } from "../mods/bosun-sidebar/tree.js";
import { refreshTimes } from "../mods/bosun-sidebar/times.js";

const NOW = 1_800_000_000_000;
const ago = (s) => NOW - s * 1000;
const MIN12 = ago(12 * 60);

const node = (over) => ({
  kind: "lane", project: "demo", lane_id: "x-1", issue: "demo-abc.1", issue_title: "Title", role: "builder",
  tier: "standard", branch: null, pr: null, phase: "started", address: "t1", status: "working", report: null,
  mark: null, since: MIN12, children: [], ...over,
});
const pr = { number: 9, state: "open", checks: "passing" };

test("age units: seconds, minutes, hours, days, each rounded down", () => {
  const cases = [[0, "0s"], [59, "59s"], [60, "1m"], [3599, "59m"], [3600, "1h"], [86399, "23h"], [86400, "1d"], [86400 * 12, "12d"]];
  for (const [s, want] of cases) assert.equal(ageText(ago(s), NOW), want, `${s} s`);
});

test("age is unknown without a time, and a time ahead of the clock reads as just now", () => {
  for (const since of [null, undefined, 0, NaN, "12"]) assert.equal(ageText(since, NOW), null);
  assert.equal(ageText(MIN12, undefined), null);
  assert.equal(ageText(NOW + 5000, NOW), "0s");
});

const file = (lanes, coordinator = null) => ({ projects: [{ name: "demo", coordinator, lanes }] });
const lane = { lane_id: "x-1", issue: "demo-abc.1", role: "builder", address: "t1" };
const term = (over) => ({ address: "t1", state: "live", status: "working", labels: { "bosun.project": "demo", "bosun.lane": "x-1" }, ...over });
const built = (terms, agents, times) => buildTree(file([lane]), terms, agents, times).projects[0].lanes[0];

test("since comes from Herdr's agents() for a lane with a pane", () => {
  assert.equal(built([term()], [{ address: "t1", status: "working", since: MIN12 }]).since, MIN12);
});

test("since of a lane without a pane comes from the fetched time, only while the status still matches", () => {
  const times = new Map([["t1", { status: "working", since: MIN12 }]]);
  assert.equal(built([term()], [], times).since, MIN12);
  assert.equal(built([term({ status: "blocked" })], [], times).since, null);
  assert.equal(built([term({ state: "finished" })], [], times).since, null);
});

test("a lane with no since anywhere has none: no pane, no terminal, or only the file's word", () => {
  assert.equal(built([term()], []).since, null);
  assert.equal(built([], []).since, null);
  assert.equal(built([term()], [{ address: "t1", status: "working", since: null }]).since, null);
});

test("working: the age ends line 2, apart from the meta, and the tier and the project prefix make room for it", () => {
  assert.deepEqual(lineTwo(node(), null, NOW), { mark: null, meta: "abc.1", age: "12m" });
  // An id of another project's naming is left whole.
  assert.deepEqual(lineTwo(node({ issue: "zzz-1" }), null, NOW), { mark: null, meta: "zzz-1", age: "12m" });
});

test("blocked: line 2 starts 'needs you · 12m', or the report's own mark with the age", () => {
  assert.deepEqual(lineTwo(node({ status: "blocked" }), null, NOW), { mark: "needs you · 12m", meta: "abc.1" });
  assert.deepEqual(lineTwo(node({ status: "done", mark: "2 blockers", phase: "reported" }), null, NOW), { mark: "2 blockers · 12m", meta: "abc.1" });
});

test("blocked with a PR and no report mark has room for the age alone", () => {
  assert.deepEqual(lineTwo(node({ status: "blocked", pr }), null, NOW), { mark: "12m", meta: "abc.1" });
});

test("idle, done, exited and unknown time leave line 2 as it was", () => {
  for (const status of ["idle", "done", "exited", "unknown"]) {
    assert.deepEqual(lineTwo(node({ status }), null, NOW), { mark: null, meta: "demo-abc.1 · standard" }, status);
  }
  assert.deepEqual(lineTwo(node({ since: null }), null, NOW), { mark: null, meta: "demo-abc.1 · standard" });
  assert.deepEqual(lineTwo(node({ since: null, status: "blocked" }), null, NOW), { mark: null, meta: "demo-abc.1 · standard" });
});

test("the tooltip says the age in every live state", () => {
  for (const [status, word] of [["working", "Working"], ["blocked", "Needs you"], ["done", "Done"], ["idle", "Idle"]]) {
    assert.match(rowTip(node({ status }), false, NOW), new RegExp(`^builder · ${word} · 12m$`, "m"));
  }
  for (const status of ["exited", "unknown"]) assert.doesNotMatch(rowTip(node({ status }), false, NOW), /12m/);
  assert.doesNotMatch(rowTip(node({ since: null }), false, NOW), /12m/);
});

test("the coordinator says the age on its one line while working or blocked, its tier otherwise", () => {
  const c = (over) => node({ role: "coordinator", tier: "deep", ...over });
  assert.equal(coordinatorLine(c(), NOW), "12m");
  assert.equal(coordinatorLine(c({ status: "blocked" }), NOW), "needs you · 12m");
  assert.equal(coordinatorLine(c({ status: "idle" }), NOW), "deep");
  assert.equal(coordinatorLine(c({ since: null }), NOW), "deep");
});

test("'Needs you' rows carry the age, and none when the time is unknown", () => {
  const tree = buildTree(file([{ ...lane, status: "blocked" }]), [term({ status: "blocked" })], [{ address: "t1", status: "blocked", since: MIN12 }]);
  assert.equal(needsYou(tree, NOW)[0].mark, "needs you · 12m");
  assert.equal(needsYou(buildTree(file([{ ...lane, status: "blocked" }])), NOW)[0].mark, "needs you");
});

test("agesKey changes only when a shown age does", () => {
  const tree = buildTree(file([lane]), [term()], [{ address: "t1", status: "working", since: MIN12 }]);
  assert.equal(agesKey(tree, NOW), agesKey(tree, NOW + 30_000));
  assert.notEqual(agesKey(tree, NOW), agesKey(tree, NOW + 60_000));
});

const answer = (ms) => ({ code: 0, stdout: JSON.stringify({ address: "t1", status_ms: ms }), stderr: "" });
const host = (calls, reply = () => answer(MIN12)) => ({ hc: async (args) => (calls.push(args), reply()) });

test("refreshTimes asks hc only for the tree's live terminals that agents() gives no time for, labelled or not", async () => {
  const calls = [];
  const times = new Map();
  const terms = [term({ labels: {} }), term({ address: "t2" }), term({ address: "t3" }), term({ address: "t4", state: "finished" }), term({ address: "t5", status: undefined })];
  assert.equal(await refreshTimes(times, ["t1", "t2", "t4", "t5"], terms, [{ address: "t2", status: "working", since: MIN12 }], host(calls)), true);
  assert.deepEqual(calls, [["get", "t1", "--json"]]);
  assert.deepEqual(times.get("t1"), { status: "working", since: MIN12 });
});

test("refreshTimes asks again when the status changes or everything is refreshed, not otherwise", async () => {
  const calls = [];
  const times = new Map();
  await refreshTimes(times, ["t1"], [term()], [], host(calls));
  assert.equal(await refreshTimes(times, ["t1"], [term()], [], host(calls)), false);
  assert.equal(calls.length, 1);
  await refreshTimes(times, ["t1"], [term({ status: "blocked" })], [], host(calls));
  assert.equal(calls.length, 2);
  await refreshTimes(times, ["t1"], [term({ status: "blocked" })], [], host(calls), true);
  assert.equal(calls.length, 3);
});

test("refreshTimes keeps 'unknown' for a failed or odd answer and drops gone terminals", async () => {
  for (const reply of [() => ({ code: 1, stdout: "", stderr: "no" }), () => ({ code: 0, stdout: "nope" }), () => answer(null), () => { throw new Error("gone"); }]) {
    const times = new Map([["t9", { status: "idle", since: 1 }]]);
    await refreshTimes(times, ["t1"], [term()], [], host([], reply));
    assert.deepEqual([...times], [["t1", { status: "working", since: null }]]);
  }
});
