// node --test adapters/herdr/tests  (no dependencies)
import { test } from "node:test";
import assert from "node:assert/strict";
import { briefPath, loadLaneDoc, safeUrl } from "../mods/bosun-sidebar/lane.js";
import { buildTree } from "../mods/bosun-sidebar/tree.js";

test("safeUrl: only plain https URLs", () => {
  assert.equal(safeUrl("https://github.com/o/r/pull/9"), "https://github.com/o/r/pull/9");
  for (const bad of ["http://x.test/", "javascript:alert(1)", "file:///etc/passwd", "--help", "https://a b", "https://x.test/\n--flag", "", null, undefined, 5, "ftp://x"]) {
    assert.equal(safeUrl(bad), null, String(bad));
  }
});

test("briefPath sits next to report.md", () => {
  assert.equal(briefPath("/w/.bosun/lanes/a/report.md"), "/w/.bosun/lanes/a/brief.md");
  assert.equal(briefPath("/w/other.txt"), null);
  assert.equal(briefPath(null), null);
});

test("loadLaneDoc: the report, else the brief, else nothing", async () => {
  const files = { "/w/r/report.md": "## Result\nstatus: done", "/w/r/brief.md": "# Brief" };
  const read = async (p) => files[p] ?? null;
  assert.deepEqual(await loadLaneDoc("/w/r/report.md", read), { name: "report", text: "## Result\nstatus: done" });
  delete files["/w/r/report.md"];
  assert.deepEqual(await loadLaneDoc("/w/r/report.md", read), { name: "brief", text: "# Brief" });
  files["/w/r/report.md"] = "  \n";
  assert.equal((await loadLaneDoc("/w/r/report.md", read)).name, "brief"); // an empty report is no report
  delete files["/w/r/brief.md"];
  assert.deepEqual(await loadLaneDoc("/w/r/report.md", read), { name: null, text: null });
  assert.deepEqual(await loadLaneDoc(null, read), { name: null, text: null });
  assert.deepEqual(await loadLaneDoc("/w/r/report.md", async () => { throw new Error("x"); }), { name: null, text: null });
});

test("loadLaneDoc cuts a very long report", async () => {
  const doc = await loadLaneDoc("/w/r/report.md", async () => "x".repeat(300000));
  assert.ok(doc.text.length < 201000 && doc.text.includes("cut at"));
});

test("a lane node keeps report_path and the PR url; a missing path is null", () => {
  const status = { projects: [{ name: "p", lanes: [
    { lane_id: "a", report_path: "/w/.bosun/lanes/a/report.md", pr: { number: 3, state: "open", checks: "none", url: "https://github.com/o/r/pull/3" } },
    { lane_id: "b" }] }] };
  const [a, b] = buildTree(status, [], []).projects[0].lanes;
  assert.equal(a.report_path, "/w/.bosun/lanes/a/report.md");
  assert.equal(a.pr.url, "https://github.com/o/r/pull/3");
  assert.equal(b.report_path, null);
});
