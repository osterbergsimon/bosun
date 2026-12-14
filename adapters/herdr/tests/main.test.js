// main.js's own part, with stand-ins for Herdr's modules: what it tells the view before the first
// `bosun status` has returned and after. view.test.js covers what the view does with it.
import { test } from "node:test";
import assert from "node:assert/strict";
import { register } from "node:module";

const data = (src) => `data:text/javascript,${encodeURIComponent(src)}`;
// view.js is replaced by one that returns the ui it was handed.
const stubs = {
  "gpui-kit": `
    export class View {}
    const el = () => new Proxy({ kids: [] }, { get(n, name, self) {
      if (name in n) return n[name];
      return (...args) => { if (name === "child") n.kids.push(args[0]); return self; };
    } });
    export const div = el, svg = el;`,
  "gpui-base": `export const v_flex = () => {}, h_flex = () => {}, TextView = {}, Popover = {};`,
  "./view.js": `export const renderSidebar = (_t, _tree, ui) => ui;`,
  herdr: `
    const g = () => globalThis.fakeHerdr;
    export const exec = (...a) => g().exec(...a), props = () => g().props, readTextFile = (p) => g().read(p);
    export const checking = () => false, agents = () => [], terminals = () => [], panes = () => [], theme = () => ({});
    export const focused = () => g().focused ?? null, home = () => "/home/demo", window = () => null, setAgentOrder = () => {};
    export const watchFolder = async () => [], hc = async () => ({}), run = () => {}, notify = () => {};
    export const openOverlay = () => {}, closeOverlay = () => {};`,
};
register(data(`
const stubs = ${JSON.stringify(Object.fromEntries(Object.entries(stubs).map(([k, v]) => [k, data(v)])))};
export const resolve = (spec, ctx, next) => Object.hasOwn(stubs, spec)
  ? { url: stubs[spec], shortCircuit: true }
  : next(spec, ctx);
`));

globalThis.localStorage = { getItem: () => null, setItem: () => {} };
const { default: BosunSidebar } = await import("../mods/bosun-sidebar/main.js");

// A sidebar whose `bosun status` returns when the test says so.
function start(props = {}, focused = null) {
  let settle;
  const status = new Promise((resolve, reject) => { settle = { resolve, reject }; });
  globalThis.fakeHerdr = {
    props,
    focused,
    exec: (cmd) => (cmd === "bosun" ? status : Promise.resolve({ code: 1, stdout: "", stderr: "" })),
    read: () => status,
  };
  const jobs = [];
  const cx = { spawn: (f) => jobs.push(f(cx)), notify: () => {}, timer: { every: () => {} } };
  const view = new BosunSidebar();
  view.init({}, cx);
  const ui = () => view.render().kids[0];
  const done = async () => { await Promise.all(jobs); return ui(); };
  return { ui, done, ...settle };
}

const answer = (code, stdout, stderr = "") => ({ code, stdout, stderr });

test("until the first status returns the sidebar is loading", async () => {
  const s = start();
  assert.equal(s.ui().loading, true);
  await new Promise((r) => setImmediate(r)); // bosun status is running, not yet back
  assert.equal(s.ui().loading, true);
  s.resolve(answer(0, '{"projects":[]}'));
  const ui = await s.done();
  assert.equal(ui.loading, false);
  assert.equal(ui.hint, null);
});

for (const [name, end, hint] of [
  ["that exits non-zero", (s) => s.resolve(answer(1, "", "locked")), /^bosun status failed \(locked\)/],
  ["that finds no CLI", (s) => s.reject(new Error("ENOENT")), /^bosun CLI not found/],
  ["that prints garbage", (s) => s.resolve(answer(0, "nope")), /unreadable JSON/],
]) {
  test(`a first status ${name} ends the loading and says why`, async () => {
    const s = start();
    end(s);
    const ui = await s.done();
    assert.equal(ui.loading, false);
    assert.match(ui.hint, hint);
  });
}

test("an unreadable fixture ends the loading too", async () => {
  const s = start({ fixture: "/tmp/demo/status.json" });
  assert.equal(s.ui().loading, true);
  s.reject(new Error("not found"));
  const ui = await s.done();
  assert.equal(ui.loading, false);
  assert.match(ui.hint, /^Fixture unreadable/);
});

test("the focused terminal, not focused().agent, is the row address highlighted", async () => {
  const s = start({}, { agent: "t-coord", terminal: "t-lane" });
  s.resolve(answer(0, '{"projects":[]}'));
  const ui = await s.done();
  assert.equal(ui.focusedAddr, "t-lane");
});
