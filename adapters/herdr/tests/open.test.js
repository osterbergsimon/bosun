import assert from "node:assert/strict";
import { test } from "node:test";
import { openTerminal } from "../mods/bosun-sidebar/open.js";

const lane = (over = {}) => ({
  address: "t7", state: "live",
  labels: { "bosun.project": "orchard", "bosun.lane": "orc-1", "bosun.role": "builder" },
  ...over,
});

// A fake Herdr: a labelled terminal gets its pane after `adoptAfter` sleeps.
function fake({ terms = [lane()], panes = [], adoptAfter = 1, code = 0, stale = () => false } = {}) {
  const calls = [];
  let labelled = null;
  let slept = 0;
  const host = {
    terminals: () => terms,
    panes: () => panes,
    hc: async (args) => {
      calls.push(["hc", ...args]);
      if (code === 0) labelled = args[1];
      return { code, stdout: "", stderr: code ? "no such terminal\nmore" : "" };
    },
    run: (name, args) => calls.push([name, args.terminal]),
    sleep: async () => {
      calls.push(["sleep"]);
      if (labelled && ++slept === adoptAfter) panes.push({ terminal: labelled });
    },
    notify: (n) => calls.push(["notify", n.body, n.title, n.level]),
    stale,
  };
  return { host, calls };
}

const LABEL = ["hc", "label", "t7", "herdr.space=bosun-orchard", "herdr.tab=orchard.orc-1"];

test("a lane without a pane gets one in its project's space, then is focused", async () => {
  const { host, calls } = fake({ adoptAfter: 2 });
  await openTerminal("t7", host);
  assert.deepEqual(calls, [LABEL, ["sleep"], ["sleep"], ["agent.focus", "t7"]]);
});

test("a terminal that has a pane is focused at once", async () => {
  const { host, calls } = fake({ panes: [{ terminal: "t7" }] });
  const done = openTerminal("t7", host);
  assert.deepEqual(calls, [["agent.focus", "t7"]]); // before any await
  await done;
});

test("a coordinator without a pane gets one too", async () => {
  const coord = lane({ labels: { "bosun.project": "orchard", "bosun.lane": "orchard-coord", "bosun.role": "coordinator" } });
  const { host, calls } = fake({ terms: [coord] });
  await openTerminal("t7", host);
  assert.deepEqual(calls[0], ["hc", "label", "t7", "herdr.space=bosun-orchard", "herdr.tab=orchard.orchard-coord"]);
  assert.deepEqual(calls.at(-1), ["agent.focus", "t7"]);
});

test("without a bosun.lane label the tab is the address", async () => {
  const { host, calls } = fake({ terms: [lane({ labels: { "bosun.project": "orchard" } })] });
  await openTerminal("t7", host);
  assert.equal(calls[0][4], "herdr.tab=orchard.t7");
});

// A tree row, as tree.js builds it: only what the toast reads.
const PR = "https://github.com/example/orchard/pull/7";
const row = (over = {}) => ({ address: "t7", lane_id: "orc-1", phase: "reported", doc: null, pr: null, ...over });
const report = { name: "report", path: "/tmp/report.md" };

async function toast(ctx, { terms = [], address = "t7" } = {}) {
  const { host, calls } = fake({ terms });
  await openTerminal(address, host, ctx);
  assert.equal(calls.length, 1, "only the notification: no Herdr command");
  const [kind, body, title, level] = calls[0];
  assert.equal(kind, "notify");
  return { title, body, level };
}

test("a sample-data row: an info toast that names the lane and says so", async () => {
  assert.deepEqual(await toast({ node: row({ doc: report, pr: { url: PR } }), sample: "/x/fixture.json" }),
    { title: "No terminal for orc-1", body: "Sample data; right-click for report or PR.", level: "info" });
});

// Merged and not yet closed: the only done phase a clickable row can have (closed lanes have no address).
test("a merged lane says it is merged, not closed", async () => {
  assert.equal((await toast({ node: row({ phase: "merged", pr: { url: PR } }) })).body, "Lane merged; right-click for PR.");
  assert.equal((await toast({ node: row({ phase: "merged", doc: { name: "brief", path: "/tmp/b.md" } }) })).body,
    "Lane merged; right-click for brief.");
  assert.equal((await toast({ node: row({ phase: "merged" }) })).body, "This lane is merged.");
});

// Herdr refuses to peek at a terminal that is not running ("no running terminal"), so no toast offers it.
test("an ended terminal, gone or finished, never offers Peek and shows no raw state or address", async () => {
  for (const terms of [[], [lane({ state: "finished" })]]) {
    assert.deepEqual(await toast({ node: row({ doc: report, pr: { url: PR } }) }, { terms }),
      { title: "No terminal for orc-1", body: "Terminal ended; right-click for report or PR.", level: "info" });
  }
});

test("with nothing on the menu, the body only gives the cause", async () => {
  assert.equal((await toast({ node: row() })).body, "Its terminal has ended.");
  assert.equal((await toast({ node: row(), sample: "/x/f.json" })).body, "Sample data, so there is no terminal.");
});

test("the narrow rail has no menu, so its toast only gives the cause", async () => {
  const node = row({ doc: report, pr: { url: PR } });
  assert.equal((await toast({ node, narrow: true })).body, "Its terminal has ended.");
});

test("without a row the toast is named by the lane label, else the address", async () => {
  assert.equal((await toast(undefined, { terms: [lane({ state: "finished" })] })).title, "No terminal for orc-1");
  assert.equal((await toast(undefined)).title, "No terminal for t7");
});

test("a finished terminal that still has a pane is focused", async () => {
  const { host, calls } = fake({ terms: [lane({ state: "finished" })], panes: [{ terminal: "t7" }] });
  await openTerminal("t7", host, { node: row() });
  assert.deepEqual(calls, [["agent.focus", "t7"]]);
});

test("a live terminal that is not a bosun lane is only focused", async () => {
  const { host, calls } = fake({ terms: [lane({ labels: {} })] });
  await openTerminal("t7", host);
  assert.deepEqual(calls, [["agent.focus", "t7"]]);
});

test("a failed label says why and focuses nothing", async () => {
  const { host, calls } = fake({ code: 3 });
  await openTerminal("t7", host);
  assert.deepEqual(calls, [LABEL, ["notify", "no such terminal", "Could not open orc-1", "error"]]);
});

test("a pane that never comes says so", async () => {
  const { host, calls } = fake({ adoptAfter: 0 });
  await openTerminal("t7", host);
  assert.equal(calls.filter((c) => c[0] === "agent.focus").length, 0);
  assert.equal(calls.at(-1)[0], "notify");
});

test("a later click wins: an overtaken one does not take the focus", async () => {
  const { host, calls } = fake({ stale: () => true });
  await openTerminal("t7", host);
  assert.equal(calls.filter((c) => c[0] === "agent.focus").length, 0);
});

test("one lane id in two projects gets two tabs", async () => {
  const tabs = [];
  for (const project of ["orchard", "demo"]) {
    const { host, calls } = fake({ terms: [lane({ labels: { "bosun.project": project, "bosun.lane": "fix" } })] });
    await openTerminal("t7", host);
    tabs.push(calls[0][4]);
  }
  assert.deepEqual(tabs, ["herdr.tab=orchard.fix", "herdr.tab=demo.fix"]);
});
