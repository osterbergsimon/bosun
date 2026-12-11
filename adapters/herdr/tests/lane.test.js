// node --test adapters/herdr/tests  (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { docLines, loadLaneDoc, safeUrl } from "../mods/bosun-sidebar/lane.js";
import { buildTree, prBadge } from "../mods/bosun-sidebar/tree.js";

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
