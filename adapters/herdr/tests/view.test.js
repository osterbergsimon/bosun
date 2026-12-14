// view.js drawn with stand-ins for Herdr's UI modules: every element is a plain record of what was
// called on it, so what a row does on click and in its menu can be tried without Herdr.
import { test } from "node:test";
import assert from "node:assert/strict";
import { register } from "node:module";
import { readFileSync } from "node:fs";

const STUB = `
const el = (tag) => {
  const node = { tag, calls: [], kids: [] };
  const self = new Proxy(node, { get(n, name) {
    if (name in n) return n[name];
    if (typeof name !== "string" || name === "then") return undefined;
    return (...args) => {
      if (name === "child") n.kids.push(args[0]);
      else if (name === "children") n.kids.push(...args[0]);
      else if (name === "when") { if (args[0]) args[1](self); }
      else n.calls.push([name, ...args]);
      return self;
    };
  } });
  return self;
};
export const div = () => el("div"), svg = (path) => el("svg").path(path), v_flex = () => el("v_flex"), h_flex = () => el("h_flex");
export const Popover = { new: (id) => el("popover").id(id) };
`;
register(`data:text/javascript,${encodeURIComponent(`
export const resolve = (spec, ctx, next) => spec.startsWith("gpui-")
  ? { url: ${JSON.stringify(`data:text/javascript,${encodeURIComponent(STUB)}`)}, shortCircuit: true }
  : next(spec, ctx);
`)}`);

const { dot, renderSidebar } = await import("../mods/bosun-sidebar/view.js");
const { buildTree, markColor, QUIET_SHARE, TITLE_SHARE } = await import("../mods/bosun-sidebar/tree.js");

const theme = { blocked: "#c93c2c", foreground: "#1b1b1e", muted: "#69696b", selected: "#e8e8ee" };
const cx = { notify: () => {}, stop_propagation: () => {} };

// An element's parts are its children and whatever it was handed (a popover's trigger and content).
const isEl = (x) => Boolean(x && typeof x === "object" && x.calls);
const all = (n, out = []) => {
  if (isEl(n)) { out.push(n); [...n.kids, ...n.calls.flatMap((c) => c.slice(1))].forEach((k) => all(k, out)); }
  return out;
};
const call = (n, name) => n.calls.find((c) => c[0] === name);
const byId = (root, id) => all(root).find((n) => call(n, "id")?.[1] === id);
const texts = (n) => n.kids.flatMap((k) => (typeof k === "string" ? [k] : isEl(k) ? texts(k) : []));

const blocked = (lane_id, issue, extra = {}) =>
  ({ lane_id, issue, role: "builder", status: "done", address: `t-${lane_id}`, branch: `b-${lane_id}`, report: { status: "blocked" }, ...extra });
const treeOf = (lanes, name = "demo") => buildTree({ projects: [{ name, lanes }] }, [], []);

function draw(tree, more = {}) {
  const log = [];
  const ui = {
    narrow: false, focusedAddr: null, hint: null, sample: null, menuKey: null, menuSnap: null,
    isFolded: (_k, dflt) => dflt, toggle: (k, d) => log.push(["toggle", k, d]),
    focus: (node) => log.push(["focus", node]), peek: () => {}, openLane: () => {}, openIssue: () => {},
    setMenu: (key, items = null) => log.push(["setMenu", key, items]),
    menuAct: (item, project, lane) => log.push(["menuAct", item, project, lane]),
    ...more,
  };
  return { root: renderSidebar(theme, tree, ui), log };
}

test("a group row focuses its lane on click, with the tree's own node", () => {
  const tree = treeOf([blocked("dm-1", "demo-1")]);
  const { root, log } = draw(tree);
  call(byId(root, "bs-n-demo/dm-1"), "on_click")[1]({}, cx);
  assert.equal(log.length, 1);
  assert.equal(log[0][0], "focus");
  assert.equal(log[0][1], tree.projects[0].lanes[0]);
});

test("a group row has the lane's own menu, and its entries act on that lane and project", () => {
  const tree = treeOf([blocked("dm-1", "demo-1")]);
  const [project] = tree.projects;
  const node = project.lanes[0];
  const id = "bs-n-demo/dm-1";

  const closed = draw(tree);
  const popover = byId(closed.root, `${id}-menu`);
  assert.ok(byId(call(popover, "trigger")[1], id), "the row is what the menu hangs from");
  call(popover, "on_open_change")[1](true, cx);
  const [, key, items] = closed.log[0];
  assert.equal(key, id);
  assert.deepEqual(items.map((i) => i.label), ["Peek", "Open in a tab", "Copy branch", "Copy lane id"]);

  const open = draw(tree, { menuKey: id, menuSnap: items });
  const content = call(byId(open.root, `${id}-menu`), "content")[1];
  items.forEach((item, i) => {
    open.log.length = 0;
    call(byId(content, `${id}-i${i}`), "on_click")[1]({}, cx);
    const act = open.log.find((e) => e[0] === "menuAct");
    assert.equal(act[1], item);
    assert.equal(act[2], project);
    assert.equal(act[3], node);
  });
});

test("the project name gives way before the label, which drops the project's own prefix", () => {
  const { root } = draw(treeOf([blocked("a", "demo-tools-4f2.13")], "demo-tools"));
  const row = byId(root, "bs-n-demo-tools/a");
  assert.deepEqual(texts(row), ["demo-tools", "4f2.13", "needs you"]);
  const part = (text) => all(row).find((n) => n.kids.includes(text));
  assert.ok(call(part("demo-tools"), "flex_shrink")[1] >= 100);
  assert.ok(!call(part("demo-tools"), "flex_shrink_0") && !call(part("demo-tools"), "flex_none"));
  assert.ok(!call(part("4f2.13"), "flex_shrink"));
  assert.match(call(row, "tooltip")[1], /^demo-tools\ndemo-tools-4f2\.13$/m); // the full id is still there
});

test("a long group shows its first rows and opens the rest on request", () => {
  const tree = treeOf(Array.from({ length: 12 }, (_, i) => blocked(`dm-${i}`, `demo-${i}`)));
  const rows = (root) => all(root).filter((n) => /^bs-n-demo\/dm-\d+$/.test(call(n, "id")?.[1] ?? "")).length;

  const short = draw(tree);
  assert.equal(rows(short.root), 5);
  const more = byId(short.root, "bs-need-more");
  assert.deepEqual(texts(more), ["7 more"]);
  call(more, "on_click")[1]({}, cx);
  assert.deepEqual(short.log, [["toggle", "bs-need-more", true]]);
  assert.ok(texts(byId(short.root, "bs-nh")).includes("12"), "the header counts them all");

  const full = draw(tree, { isFolded: (k, d) => (k === "bs-need-more" ? false : d) });
  assert.equal(rows(full.root), 12);
  assert.deepEqual(texts(byId(full.root, "bs-need-more")), ["Show fewer"]);
  assert.equal(byId(draw(treeOf([blocked("dm-1", "demo-1")])).root, "bs-need-more"), undefined);
});

test("the header's count ends where the marks under it end", () => {
  const { root } = draw(treeOf([blocked("dm-1", "demo-1")]));
  const right = (id) => call(byId(root, id), "pr")?.[1] ?? call(byId(root, id), "px")?.[1];
  assert.equal(right("bs-nh"), right("bs-n-demo/dm-1"));
});

test("a group row names the machine of a remote lane, and nothing for a local one", () => {
  const tree = treeOf([blocked("dm-1", "demo-1", { machine: "box1" }), blocked("dm-2", "demo-2")]);
  const { root } = draw(tree);
  const words = (id) => texts(byId(root, id)).map((w) => w.trim());
  assert.ok(words("bs-n-demo/dm-1").includes("box1"));
  assert.ok(!words("bs-n-demo/dm-2").includes("box1"));
});

test("on a group row the machine gives way before the project name", () => {
  const { root } = draw(treeOf([blocked("dm-1", "demo-1", { machine: "box1" })]));
  const shrink = (word) => call(all(byId(root, "bs-n-demo/dm-1")).find((n) => n.kids.some((k) => String(k).trim() === word)), "flex_shrink")[1];
  assert.ok(shrink("box1") >= 100 * shrink("demo"));
});

// The colour of a lane row's title, found by its words.
const titleColor = (root, lane_id, issue) => {
  const row = byId(root, `bs-row-demo/${lane_id}`);
  return call(all(row).find((n) => n.kids.includes(issue)), "text_color")[1];
};
const lane = (status, extra = {}) =>
  ({ lane_id: "a", issue: "demo-1", role: "builder", status, address: "t-a", branch: "b", ...extra });

for (const status of ["idle", "done", "exited", "unknown"]) {
  test(`the title of a lane that is ${status} is muted`, () => {
    const { root } = draw(treeOf([lane(status)]));
    assert.equal(titleColor(root, "a", "demo-1"), markColor(theme.muted, theme.foreground, TITLE_SHARE));
  });
}

for (const [name, node] of [
  ["working", lane("working")],
  ["blocked", lane("blocked")],
  ["marked and done", lane("done", { report: { status: "blocked" } })],
  ["marked and exited", lane("exited", { report: { status: "failed" } })],
]) {
  test(`the title of a lane that is ${name} is in the foreground colour`, () => {
    const { root } = draw(treeOf([node]));
    assert.equal(titleColor(root, "a", "demo-1"), theme.foreground);
  });
}

for (const [status, quiet] of [["idle", true], ["done", true], ["exited", true], ["working", false], ["blocked", false], ["unknown", true]]) {
  test(`the title of a coordinator that is ${status} is ${quiet ? "muted" : "in the foreground colour"}`, () => {
    const tree = buildTree({ projects: [{ name: "demo", coordinator: { lane_id: "demo-coord", address: "t-c", status }, lanes: [] }] }, [], []);
    const { root } = draw(tree);
    const title = all(byId(root, "bs-c-demo")).find((n) => n.kids.includes("coordinator"));
    assert.equal(call(title, "text_color")[1], quiet ? markColor(theme.muted, theme.foreground, TITLE_SHARE) : theme.foreground);
  });
}

// The separators between projects: a 1 px line in the theme's border colour with space above it.
const lineTheme = { ...theme, border: "#dddddd", dim: "#999999" };
const twoProjects = (names = ["demo", "meadow", "orchard"], others = []) =>
  buildTree({ projects: names.map((name) => ({ name, lanes: [] })) }, [], others);
const agent = { address: "t40", status: "idle", space_name: "home", title: "shell" };
const drawLines = (tree, narrow = false, listId = narrow ? "bs-rail" : "bs-list") => {
  const ui = { narrow, focusedAddr: null, hint: null, sample: null, menuKey: null, isFolded: (_k, d) => d, toggle: () => {}, focus: () => {}, peek: () => {}, setMenu: () => {} };
  return byId(renderSidebar(lineTheme, tree, ui), listId).kids;
};
const idOf = (n) => call(n, "id")?.[1];
// What stands right before the element with this id.
const before = (kids, id) => {
  const i = kids.findIndex((n) => idOf(n) === id);
  assert.ok(i >= 0, `${id} is drawn`);
  return kids[i - 1];
};
const isLine = (n) => Boolean(n) && call(n, "h")?.[1] === 1 && call(n, "bg")?.[1] === lineTheme.border && call(n, "mt")?.[1] === 4;

for (const [where, narrow, head] of [["sidebar", false, "bs-ph-"], ["rail", true, "bs-rp-"]]) {
  test(`the ${where} draws a line before every project after the first, and none before the first`, () => {
    const kids = drawLines(twoProjects(), narrow);
    assert.equal(idOf(kids[0]), `${head}demo`);
    assert.ok(isLine(before(kids, `${head}meadow`)));
    assert.ok(isLine(before(kids, `${head}orchard`)));
    assert.equal(kids.filter(isLine).length, 2);
  });
}

test("a line stands before Other agents, only when there are projects above it", () => {
  const kids = drawLines(twoProjects(["demo"], [agent]));
  assert.ok(isLine(before(kids, "bs-oh")));
  assert.equal(kids.filter(isLine).length, 1);
  assert.equal(drawLines(twoProjects([], [agent])).filter(isLine).length, 0);
});

// Before the first status, and the empty hint.
const hintWords = "No bosun projects yet · run bosun project init in a repo";
const empty = () => buildTree(null, [], []);
const holding = (root, words) => all(root).find((n) => n.kids.includes(words));

test("before the first status an empty sidebar says Loading, not that there are no projects", () => {
  const { root } = draw(empty(), { loading: true });
  assert.ok(holding(root, "Loading…"));
  assert.equal(holding(root, hintWords), undefined);
});

test("after an empty status the sidebar shows the hint and no Loading", () => {
  const { root } = draw(buildTree({ projects: [] }, [], []), { loading: false });
  assert.ok(holding(root, hintWords));
  assert.equal(holding(root, "Loading…"), undefined);
});

test("the empty hint wraps: nothing cuts it to one line", () => {
  const hint = holding(draw(empty()).root, hintWords);
  for (const cut of ["truncate", "text_ellipsis", "line_clamp", "whitespace_nowrap", "overflow_hidden", "h"]) {
    assert.equal(call(hint, cut), undefined, cut);
  }
});

test("Loading and the empty hint are in the colour that reads at 4.5:1", () => {
  const quiet = markColor(theme.muted, theme.foreground, QUIET_SHARE);
  assert.equal(call(holding(draw(empty()).root, hintWords), "text_color")[1], quiet);
  assert.equal(call(holding(draw(empty(), { loading: true }).root, "Loading…"), "text_color")[1], quiet);
});

// Indent, row heights and the guide line beside nested reviewers. The tree is project > coordinator >
// lane > reviewer: four levels, 10 px apart.
const nested = () => buildTree({ projects: [{ name: "demo", coordinator: { lane_id: "demo-coord", address: "t-c", status: "idle" }, lanes: [
  lane("working"),
  { lane_id: "a-r1", issue: "demo-1", role: "reviewer", status: "done", address: "t-r", parent: "demo-coord" },
] }] }, [], []);
const drawNested = (more) => {
  const ui = { narrow: false, focusedAddr: null, hint: null, sample: null, menuKey: null, menuSnap: null,
    isFolded: (_k, d) => d, toggle: () => {}, focus: () => {}, peek: () => {}, setMenu: () => {}, ...more };
  return renderSidebar(lineTheme, nested(), ui);
};
const isGuide = (n) => Boolean(call(n, "absolute")) && call(n, "w")?.[1] === 1;

test("each level is indented 10 px past the one above", () => {
  const root = drawNested();
  const pl = (id) => call(byId(root, id), "pl")[1];
  assert.deepEqual([pl("bs-c-demo"), pl("bs-row-demo/a"), pl("bs-row-demo/a-r1")], [16, 26, 36]);
});

for (const [id, pl] of [["bs-c-demo", 16], ["bs-row-demo/a", 26], ["bs-row-demo/a-r1", 36]]) {
  test(`the menu of ${id} starts at that row's text edge`, () => {
    const content = call(byId(drawNested(), `${id}-menu`), "content")[1];
    assert.equal(call(content, "ml")[1], pl + 16);
  });
}

test("the focused terminal highlights its lane row and not the coordinator's", () => {
  const tree = buildTree({ projects: [{
    name: "demo",
    coordinator: { lane_id: "demo-coord", address: "t-c", status: "idle" },
    lanes: [lane("working")],
  }] }, [], []);
  const { root } = draw(tree, { focusedAddr: "t-a" });
  assert.equal(call(byId(root, "bs-row-demo/a"), "bg")?.[1], theme.selected);
  assert.equal(call(byId(root, "bs-c-demo"), "bg"), undefined);
});

test("a 1 px guide line runs beside a nested reviewer, under its lane's chevron, and beside no other row", () => {
  const root = drawNested();
  const guides = (id) => all(byId(root, id)).filter(isGuide);
  const [guide, ...rest] = guides("bs-row-demo/a-r1");
  assert.equal(rest.length, 0);
  // The lane's chevron is 16 px wide from its row's indent of 26.
  assert.equal(call(guide, "left")[1], 26 + 8);
  assert.equal(call(guide, "top")[1], 0);
  assert.equal(call(guide, "bottom")[1], 0);
  assert.equal(call(guide, "bg")[1], lineTheme.border);
  assert.ok(call(byId(root, "bs-row-demo/a-r1"), "relative"), "the line is placed against its own row");
  assert.equal(guides("bs-row-demo/a").length, 0);
  assert.equal(guides("bs-c-demo").length, 0);
});

test("a lane's two lines are 16 and 14 px high, and its PR badge fits the second", () => {
  const tree = treeOf([lane("done", { pr: { number: 7, state: "open", checks: "passing" } })]);
  const { root } = draw(tree);
  const row = byId(root, "bs-row-demo/a");
  const [first, second] = row.kids;
  assert.equal(call(first, "line_height")?.[1], "16px") // a bare number would be a multiplier;
  assert.equal(call(second, "line_height")?.[1], "14px");
  assert.equal(call(byId(row, "bs-pr-demo/a"), "h")[1], 14);
});

const dotTheme = { ...theme, working: "#a06800", done: "#2c6fd6", idle: "#888888", dim: "#999999" };
// What the mark in dot()'s box was told, in order.
const mark = (status, size) => {
  const [m, ...rest] = dot(dotTheme, status, size).kids;
  assert.equal(rest.length, 0);
  return { tag: m.tag, calls: m.calls };
};

for (const size of [8, 6]) {
  test(`a working mark at ${size} px is the mod's own arc, spinning once in 900 ms`, () => {
    assert.deepEqual(mark("working", size), { tag: "svg", calls: [
      ["path", "mods/bosun-sidebar/spinner.svg"], ["size", size], ["flex_none"], ["text_color", dotTheme.working], ["spin", 900],
    ] });
  });

  test(`at ${size} px blocked and done stay dots, idle, exited and unseen stay rings, and none moves`, () => {
    const shape = [["size", size], ["flex_none"], ["rounded", size]];
    const div = (...more) => ({ tag: "div", calls: [...shape, ...more] });
    assert.deepEqual(mark("blocked", size), div(["bg", dotTheme.blocked]));
    assert.deepEqual(mark("done", size), div(["bg", dotTheme.done]));
    assert.deepEqual(mark("idle", size), div(["border", 1.5], ["border_color", dotTheme.idle]));
    const faint = div(["border", 1.5], ["border_color", dotTheme.dim], ["opacity", 0.6]);
    assert.deepEqual(mark("exited", size), faint);
    assert.deepEqual(mark("unknown", size), faint);
  });
}

test("a lane row shows the model on line 2 and the tier in its tooltip", () => {
  const term = (address, labels) => ({ address, labels, parent: null, state: "live", status: "idle" });
  const tree = buildTree(null, [
    term("t3", { "bosun.project": "demo", "bosun.role": "coordinator", "bosun.lane": "demo-coord", "bosun.tier": "deep" }),
    term("t4", { "bosun.project": "demo", "bosun.role": "builder", "bosun.lane": "a", "bosun.issue": "demo-1",
      "bosun.tier": "standard", "bosun.model": "deepseek-v4-pro" }),
  ], []);
  const { root } = draw(tree);
  const row = byId(root, "bs-row-demo/a");
  assert.ok(texts(row).includes("deepseek-v4-pro"));
  assert.ok(!texts(row).includes("standard"));
  assert.match(call(row, "tooltip")[1], /^tier standard$/m);
});

test("a coordinator row shows the model and keeps the tier in its tooltip", () => {
  const tree = buildTree(null, [{
    address: "t3", parent: null, state: "live", status: "idle",
    labels: { "bosun.project": "demo", "bosun.role": "coordinator", "bosun.lane": "demo-coord",
      "bosun.tier": "deep", "bosun.model": "claude:opus" },
  }], []);
  const { root } = draw(tree);
  const row = byId(root, "bs-c-demo");
  assert.ok(texts(row).includes("claude:opus"));
  assert.ok(!texts(row).includes("deep"));
  assert.match(call(row, "tooltip")[1], /^tier deep$/m);
});

test("a long coordinator model label truncates instead of overflowing the row", () => {
  const model = "opencode:opencode-go/deepseek-v4.1-flash";
  const tree = buildTree(null, [{
    address: "t3", parent: null, state: "live", status: "idle",
    labels: { "bosun.project": "demo", "bosun.role": "coordinator", "bosun.lane": "demo-coord",
      "bosun.tier": "deep", "bosun.model": model },
  }], []);
  const { root } = draw(tree);
  const row = byId(root, "bs-c-demo");
  const end = all(row).find((n) => n.kids.includes(model));
  assert.ok(end, "the coordinator's end text is drawn");
  assert.equal(call(end, "min_w")?.[1], 0);
  assert.ok(call(end, "truncate"), "the end text can ellipsize");
  assert.equal(call(end, "flex_none"), undefined);
});

test("the arc is in the mod, drawn in the current color", () => {
  const arc = readFileSync(new URL("../mods/bosun-sidebar/spinner.svg", import.meta.url), "utf8");
  assert.match(arc, /stroke="currentColor"/);
});

test("rows and rail spin a working lane's mark, 6 px for a nested reviewer on the rail, and no other", () => {
  const live = (lane_id, status, extra = {}) =>
    ({ lane_id, issue: `demo-${lane_id}`, role: "builder", status, address: `t-${lane_id}`, ...extra });
  const tree = treeOf([live("a", "working"), live("r", "working", { role: "reviewer", issue: "demo-a", parent: "demo-coord" }), live("b", "done"), live("c", "idle")]);
  const spinning = (n) => all(n).filter((e) => call(e, "spin"));
  const sizes = (n) => spinning(n).map((e) => call(e, "size")[1]);

  const rows = draw(tree).root;
  assert.deepEqual(sizes(byId(rows, "bs-row-demo/a")), [8]);
  assert.deepEqual(sizes(byId(rows, "bs-row-demo/r")), [8]);
  assert.deepEqual(sizes(byId(rows, "bs-row-demo/b")), []);
  assert.deepEqual(sizes(byId(rows, "bs-row-demo/c")), []);

  const rail = draw(tree, { narrow: true }).root;
  assert.deepEqual(sizes(byId(rail, "bs-rl-demo/a")), [8]);
  assert.deepEqual(sizes(byId(rail, "bs-rl-demo/r")), [6]);
  assert.deepEqual(sizes(byId(rail, "bs-rl-demo/b")), []);
  assert.deepEqual(sizes(byId(rail, "bs-rl-demo/c")), []);
});
