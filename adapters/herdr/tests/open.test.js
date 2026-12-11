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
    notify: (n) => calls.push(["notify", n.body]),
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

test("a row with no live terminal says so and calls no Herdr command (sample data, finished lane)", async () => {
  for (const [addr, terms] of [["t7", []], [null, []], ["t7", [lane({ state: "finished" })]]]) {
    const { host, calls } = fake({ terms });
    await openTerminal(addr, host);
    assert.deepEqual(calls.map((c) => c[0]), ["notify"]);
  }
});

test("a live terminal that is not a bosun lane is only focused", async () => {
  for (const terms of [[lane({ labels: {} })]]) {
    const { host, calls } = fake({ terms });
    await openTerminal("t7", host);
    assert.deepEqual(calls, [["agent.focus", "t7"]]);
  }
});

test("a failed label says why and focuses nothing", async () => {
  const { host, calls } = fake({ code: 3 });
  await openTerminal("t7", host);
  assert.deepEqual(calls, [LABEL, ["notify", "no such terminal"]]);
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
