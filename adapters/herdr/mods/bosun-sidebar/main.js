// bosun's sidebar: projects > coordinator > lanes > the reviewers each lane opened.
// Live status from agents()/terminals() (re-rendered by Herdr); PRs, the ready queue and the
// ratchet from `bosun status --json` (docs/status-json.md), refreshed when the state directory
// changes and on a gentle timer while the window is visible.
// props: { fixture: "<path to a status JSON file>" } reads that file instead of running bosun;
//        { stateDir: "<dir>" } watches another state directory.
// The same mod is the issue popup: opened as an overlay with { issue, title, repo } it shows
// `bd show <issue>` (run in repo) instead of the tree.

import { View, div } from "gpui-kit";
import { agents, checking, closeOverlay, exec, focused, hc, home, notify, openOverlay, panes, props, readTextFile, run, setAgentOrder, terminals, theme, watchFolder, window } from "herdr";
import { agesKey, buildTree, isFolded, menuRowKeys, parseStatus, toggleFold, treeOrder } from "./tree.js";
import { renderIssue, renderLane } from "./issue.js";
import { loadLaneDoc, safeUrl } from "./lane.js";
import { openTerminal } from "./open.js";
import { renderSidebar } from "./view.js";
import { refreshTimes } from "./times.js";

const POLL_MS = 45000;
const TICK_MS = 5000; // how late an age on screen may be
const NARROW = 160;

export default class BosunSidebar extends View {
  init(_props, cx) {
    this.status = null;
    this.loaded = false; // true once the first status has come back, failed or not
    this.hint = null;
    this.sample = null;
    this.width = null;
    this.busy = false;
    this.again = false;
    this.cx = cx; // the async context: a click's own work (open) runs on it
    this.clicks = 0;
    this.menuKey = null; // the row whose right-click menu is open, with its frozen entries
    this.menuSnap = null;
    this.times = new Map(); // since when, for lanes agents() does not time (times.js)
    this.timing = false;
    this.shown = null; // the tree last drawn and the ages it had
    try { this.folds = JSON.parse(localStorage.getItem("folds") ?? "{}"); } catch { this.folds = {}; }
    if (!this.folds || typeof this.folds !== "object" || Array.isArray(this.folds)) this.folds = {};
    if (checking()) return;

    const p = props() ?? {};
    if (typeof p.issue === "string" && p.issue) {
      this.issue = { id: p.issue, title: typeof p.title === "string" ? p.title : "", text: null, error: null };
      cx.spawn(async (cx) => { await this.loadIssue(p.repo); cx.notify(); });
      return;
    }
    if (typeof p.lane === "string" && p.lane) {
      this.laneDoc = { id: p.lane, role: typeof p.role === "string" ? p.role : "", title: typeof p.title === "string" ? p.title : "", name: null, text: null, loaded: false, url: safeUrl(p.url) };
      cx.spawn(async (cx) => {
        const doc = await loadLaneDoc(p.doc, (path) => readTextFile(path));
        Object.assign(this.laneDoc, doc, { loaded: true });
        cx.notify();
      });
      return;
    }
    this.fixture = typeof p.fixture === "string" && p.fixture ? expand(p.fixture) : null;
    cx.spawn(async (cx) => {
      this.dir = this.fixture ? parentDir(this.fixture) : (typeof p.stateDir === "string" && p.stateDir ? expand(p.stateDir) : await stateDir());
      await this.refresh(cx);
      await this.retime(cx);
      this.watch(cx);
    });
    cx.timer.every(POLL_MS, (cx) => {
      // Paused while nobody can see the window; the folder watch still catches changes.
      if (window()?.visible === false) return;
      cx.spawn(async (cx) => { await this.refresh(cx); await this.retime(cx, true); });
    });
    // Time passes with no event to redraw on: look now and then, and redraw only when an age reads differently.
    cx.timer.every(TICK_MS, (cx) => {
      if (window()?.visible === false) return;
      cx.spawn(async (cx) => {
        await this.retime(cx);
        if (this.shown && agesKey(this.shown.tree, Date.now()) !== this.shown.ages) cx.notify();
      });
    });
  }

  async retime(cx, all = false) {
    if (this.timing) return;
    this.timing = true;
    try {
      const terms = terminals();
      const list = agents();
      const shown = treeOrder(buildTree(this.status, terms, list));
      if (await refreshTimes(this.times, shown, terms, list, { hc }, all)) cx.notify();
    } finally {
      this.timing = false;
    }
  }

  // Watches the state directory; a refresh per batch of changes. A missing directory or a
  // rejected watch leaves the timer to do the work.
  watch(cx) {
    cx.spawn(async (cx) => {
      for (;;) {
        let changed;
        try { changed = await watchFolder(this.dir); } catch { return; }
        if (!changed.length) return;
        await this.refresh(cx);
      }
    });
  }

  async refresh(cx) {
    if (this.busy) { this.again = true; return; }
    this.busy = true;
    try {
      do {
        this.again = false;
        await this.load();
        this.loaded = true;
        cx.notify();
      } while (this.again);
    } finally {
      this.busy = false;
    }
  }

  async load() {
    if (this.fixture) {
      try {
        const text = await readTextFile(this.fixture);
        if (text == null) throw new Error("not found");
        this.status = parseStatus(text);
        this.sample = this.fixture;
        this.hint = null;
      } catch (e) {
        this.status = null;
        this.sample = null;
        this.hint = `Fixture unreadable: ${firstLine(e?.message)}`;
      }
      return;
    }
    let r;
    try {
      r = await exec("bosun", ["status", "--json"], { timeout: 20000 });
    } catch {
      this.status = null;
      this.hint = "bosun CLI not found · run bosun install";
      return;
    }
    if (r.code !== 0) {
      this.status = null;
      this.hint = `bosun status failed (${firstLine(r.stderr) || `exit ${r.code}`}): showing live terminals only.`;
      return;
    }
    try {
      this.status = parseStatus(r.stdout);
      this.hint = null;
    } catch (e) {
      this.status = null;
      this.hint = `bosun status gave unreadable JSON: showing live terminals only.`;
    }
  }

  async loadIssue(repo) {
    try {
      const r = await exec("bd", ["show", this.issue.id], { cwd: typeof repo === "string" ? repo : undefined, timeout: 20000 });
      if (r.code === 0) this.issue.text = r.stdout.trimEnd() || "(no output)";
      else this.issue.error = `bd show failed: ${firstLine(r.stderr) || `exit ${r.code}`}`;
    } catch {
      this.issue.error = "bd not found on PATH";
    }
  }

  // Focuses a row's terminal, giving it a pane first when it has none (open.js, which also says what
  // to do with a row that has no terminal left: node is the row, narrow a rail dot).
  open(terminal, node, narrow = false) {
    const click = ++this.clicks;
    this.cx.spawn(async (cx) => openTerminal(terminal, {
      terminals, panes, hc, run, notify,
      sleep: (ms) => cx.sleep(ms),
      stale: () => click !== this.clicks,
    }, { node, narrow, sample: this.sample }));
  }

  isFolded(key, dflt) {
    return isFolded(this.folds, key, dflt);
  }

  toggle(key, dflt) {
    toggleFold(this, key, dflt);
    try { localStorage.setItem("folds", JSON.stringify(this.folds)); } catch { /* best effort */ }
  }

  render() {
    const t = theme();
    if (this.laneDoc) {
      return renderLane(t, this.laneDoc, {
        close: () => closeOverlay(props().overlay),
        // Only on the owner's click, only https, and as an argument (no shell): never a flag.
        openUrl: (url) => openPr(url),
      });
    }
    if (this.issue) return renderIssue(t, this.issue, { close: () => closeOverlay(props().overlay) });
    let tree;
    try {
      tree = buildTree(this.status, terminals(), agents(), this.times);
    } catch (e) {
      // Never crash the sidebar over odd data: drop the file and show live terminals.
      tree = buildTree(null, terminals(), agents(), this.times);
      this.hint = `Could not read bosun's status: ${firstLine(e?.message)}`;
    }
    setAgentOrder(treeOrder(tree));
    // A menu whose row is gone (lane closed, PR merged) must not wait to reopen on a later row with its id.
    if (this.menuKey && !menuRowKeys(tree).has(this.menuKey)) { this.menuKey = null; this.menuSnap = null; }
    const f = focused();
    const now = Date.now();
    this.shown = { tree, ages: agesKey(tree, now) };
    const ui = {
      now,
      narrow: this.width != null && this.width < NARROW,
      // `.agent` is what an agent block shows (it can lag or fall back to the first agent); the row is the focused terminal.
      focusedAddr: f?.terminal ?? f?.agent ?? null,
      loading: !this.loaded,
      hint: this.hint,
      sample: this.sample ?? null,
      isFolded: (k, d) => this.isFolded(k, d),
      toggle: (k, d) => this.toggle(k, d),
      menuKey: this.menuKey,
      menuSnap: this.menuSnap,
      setMenu: (key, items = null) => { this.menuKey = key; this.menuSnap = key ? items : null; },
      menuAct: (it, project, l, cx) => {
        if (it.id === "peek") run("terminal.peek", { terminal: it.arg });
        else if (it.id === "open") this.open(it.arg, l);
        else if (it.id === "doc") ui.openLane(project, l);
        else if (it.id === "pr") openPr(it.arg);
        else if (it.id === "copy") { cx.write_to_clipboard(it.arg); notify({ title: "Copied", body: it.arg, level: "info", timeout: 1500 }); }
      },
      focus: (node) => this.open(node.address, node, ui.narrow),
      peek: (terminal) => run("terminal.peek", { terminal }),
      openLane: (project, l) => openOverlay({
        mod: "bosun-sidebar", kind: "dialog", width: 720, height: 520,
        props: { lane: l.lane_id, role: l.role, title: l.issue_title ?? l.issue ?? "", doc: l.doc, url: l.pr?.url ?? null },
      }),
      openIssue: (project, r) => openOverlay({
        mod: "bosun-sidebar", kind: "dialog", width: 720, height: 520,
        props: { issue: r.id, title: r.title, repo: project.repo },
      }),
    };
    return div().id("bosun-sidebar").size_full()
      .on_size_change((size, cx) => {
        if (this.width === size.width) return;
        this.width = size.width;
        cx.notify();
      })
      .child(renderSidebar(t, tree, ui));
  }
}

// Only on the owner's click, only a GitHub pull URL (safeUrl), and as an argument (no shell): never a flag.
function openPr(url) {
  if (safeUrl(url)) exec("xdg-open", [url], { timeout: 10000 }).catch(() => {});
}

function firstLine(s) {
  return String(s ?? "").trim().split("\n")[0].slice(0, 160);
}

function expand(p) {
  return p.startsWith("~/") ? `${home()}/${p.slice(2)}` : p;
}

function parentDir(p) {
  const i = p.lastIndexOf("/");
  return i > 0 ? p.slice(0, i) : "/";
}

// $XDG_STATE_HOME/bosun, else ~/.local/state/bosun (src/bosun/state.py default_root).
async function stateDir() {
  try {
    const r = await exec("printenv", ["XDG_STATE_HOME"], { timeout: 5000 });
    const v = r.code === 0 ? r.stdout.trim() : "";
    if (v.startsWith("/")) return `${v}/bosun`;
  } catch { /* fall through */ }
  return `${home()}/.local/state/bosun`;
}
