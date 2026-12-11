// node --test adapters/herdr/tests  (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { SCROLLS_AFTER, docLines, loadLaneDoc, menuItems, safeUrl } from "../mods/bosun-sidebar/lane.js";
import { buildTree, menuRowKeys, prBadge, toggleFold } from "../mods/bosun-sidebar/tree.js";

test("safeUrl: only a GitHub pull request URL", () => {
  assert.equal(safeUrl("https://github.com/o/r/pull/9"), "https://github.com/o/r/pull/9");
  for (const bad of ["http://github.com/o/r/pull/9", "javascript:alert(1)", "https://evil.example/x", "https://user:pw@github.com/o/r/pull/9",
    "https://github.com:8443/o/r/pull/9", "https://github.com/o/r/pull/9?x=1", "https://github.com/o/r/issues/9", "https://github.com/o/r/pull/9\u202e",
    "https://github.com/o/r/pull/9 ", "--help", "", null, undefined, 5]) {
    assert.equal(safeUrl(bad), null, String(bad));
  }
});

test("loadLaneDoc reads the doc status names, and nothing else", async () => {
  const read = async (p) => ({ "/w/report.md": "## Result\nstatus: done\n", "/w/brief.md": "# Brief", "/w/empty.md": " \n" })[p] ?? null;
  assert.deepEqual(await loadLaneDoc({ name: "report", path: "/w/report.md" }, read), { name: "report", text: "## Result\nstatus: done" });
  assert.deepEqual(await loadLaneDoc({ name: "brief", path: "/w/brief.md" }, read), { name: "brief", text: "# Brief" });
  for (const doc of [null, undefined, {}, { name: "report", path: "/w/gone.md" }, { name: "report", path: "/w/empty.md" }]) {
    assert.deepEqual(await loadLaneDoc(doc, read), { name: null, text: null });
  }
  assert.deepEqual(await loadLaneDoc({ name: "report", path: "/w/x" }, async () => { throw new Error("x"); }), { name: null, text: null });
});

test("loadLaneDoc cuts a very long report", async () => {
  const doc = await loadLaneDoc({ name: "report", path: "/w/r" }, async () => "x".repeat(300000));
  assert.ok(doc.text.length < 201000 && doc.text.includes("cut at"));
});

test("docLines: headings, bullets with a marker, plain text; markup stays text", () => {
  const l = docLines("## Result\nstatus: <b>x</b>\n\n- one\n  * two\n1. three");
  assert.deepEqual(l.map((x) => x.kind), ["heading", "text", "blank", "bullet", "bullet", "bullet"]);
  assert.equal(l[1].text, "status: <b>x</b>");
  assert.deepEqual([l[3].marker, l[4].marker, l[4].indent, l[5].marker, l[5].text], ["-", "-", 2, "1.", "three"]);
});

test("a lane node keeps doc and the PR url; a missing doc is null", () => {
  const status = { projects: [{ name: "p", lanes: [
    { lane_id: "a", doc: { name: "brief", path: "/w/.bosun/lanes/a/brief.md" }, pr: { number: 3, state: "open", checks: "none", url: "https://github.com/o/r/pull/3" } },
    { lane_id: "b" }] }] };
  const [a, b] = buildTree(status, [], []).projects[0].lanes;
  assert.deepEqual(a.doc, { name: "brief", path: "/w/.bosun/lanes/a/brief.md" });
  assert.equal(a.pr.url, "https://github.com/o/r/pull/3");
  assert.equal(b.doc, null);
  assert.match(prBadge(a.pr).tip, /click for details$/);
});

test("menuItems: what a lane row's right-click menu offers, and nothing that changes the lane", () => {
  const lane = { lane_id: "hka-3", branch: "hka-3-x", address: "t7", doc: { name: "report", path: "/w/report.md" },
    pr: { number: 9, url: "https://github.com/o/r/pull/9" } };
  assert.deepEqual(menuItems(lane).map((i) => [i.id, i.label, i.arg]), [
    ["peek", "Peek", "t7"], ["open", "Open in a tab", "t7"], ["doc", "Show report", null],
    ["pr", "Open PR", "https://github.com/o/r/pull/9"], ["copy", "Copy branch", "hka-3-x"], ["copy", "Copy lane id", "hka-3"]]);
  // A PR-less lane with no terminal and a brief: no peek, open or PR; the document is still there.
  assert.deepEqual(menuItems({ lane_id: "a", branch: null, address: null, doc: { name: "brief", path: "/b" }, pr: null }).map((i) => i.label),
    ["Show brief", "Copy lane id"]);
  // Only an https GitHub pull URL becomes "Open PR".
  for (const url of ["http://github.com/o/r/pull/9", "https://evil.example/o/r/pull/9", "--help", null]) {
    assert.ok(!menuItems({ lane_id: "a", pr: { url } }).some((i) => i.id === "pr"), String(url));
  }
});

test("menuRowKeys: a lane that moves to Open PRs has another row id, so a stale open menu is dropped", () => {
  const lane = { lane_id: "x", issue: "i", role: "builder", tier: "standard", branch: "b", pr: { number: 1, state: "open", checks: "none", url: null }, phase: "started", address: null, status: "idle" };
  const base = { version: 1, generated_at: 0, projects: [{ name: "demo", repo: "/r", ready_count: 0, ready: [], ratchet: null, capacity: null, coordinator: null, lanes: [], parked: [] }] };
  const open = structuredClone(base); open.projects[0].lanes = [lane];
  const parked = structuredClone(base); parked.projects[0].parked = [{ ...lane, phase: "closed", status: "exited" }];
  const k1 = menuRowKeys(buildTree(open)), k2 = menuRowKeys(buildTree(parked));
  assert.ok(k1.has("bs-row-demo/x") && !k1.has("bs-pk-demo/x"));
  assert.ok(k2.has("bs-pk-demo/x") && !k2.has("bs-row-demo/x"));
});

test("toggleFold: a fold closes an open menu, so it does not reopen on unfold (bosun-hka.42)", () => {
  const st = { folds: {}, menuKey: "bs-row-demo/x", menuSnap: [{ id: "peek" }] };
  toggleFold(st, "bs-w-demo", true); // unfolded: folds[key] false
  assert.equal(st.folds["bs-w-demo"], false);
  assert.equal(st.menuKey, null);
  assert.equal(st.menuSnap, null);
  st.menuKey = "bs-row-demo/x";
  toggleFold(st, "bs-w-demo", true); // folded again
  assert.equal(st.folds["bs-w-demo"], true);
  assert.equal(st.menuKey, null);
});

test("docLines: a heading drops its # marks and keeps its text", () => {
  assert.deepEqual(docLines("# h\n### m1 [minor] a finding").map((l) => l.text), ["h", "m1 [minor] a finding"]);
  assert.equal(docLines("#nospace")[0].kind, "text");
  assert.equal(docLines("#  ")[0].kind, "text");
  assert.equal(docLines("# ")[0].text, "#");
  assert.ok(SCROLLS_AFTER > 10);
});
