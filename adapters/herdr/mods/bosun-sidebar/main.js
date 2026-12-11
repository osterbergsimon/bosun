// bosun's sidebar: projects > coordinator > lanes > the reviewers each lane opened.
// Live status from agents()/terminals() (re-rendered by Herdr); PRs, the ready queue and the
// ratchet from `bosun status --json` (docs/status-json.md), refreshed when the state directory
// changes and on a gentle timer while the window is visible.
// props: { fixture: "<path to a status JSON file>" } reads that file instead of running bosun;
//        { stateDir: "<dir>" } watches another state directory.

import { View, div } from "gpui-kit";
import { agents, checking, exec, focused, home, props, readTextFile, run, setAgentOrder, terminals, theme, watchFolder, window } from "herdr";
import { buildTree, parseStatus, treeOrder } from "./tree.js";
import { renderSidebar } from "./view.js";

const POLL_MS = 45000;
const NARROW = 160;

export default class BosunSidebar extends View {
  init(_props, cx) {
    this.status = null;
    this.hint = null;
    this.sample = null;
    this.width = null;
    this.busy = false;
    this.again = false;
    try { this.folds = JSON.parse(localStorage.getItem("folds") ?? "{}"); } catch { this.folds = {}; }
    if (!this.folds || typeof this.folds !== "object" || Array.isArray(this.folds)) this.folds = {};
    if (checking()) return;

    const p = props() ?? {};
    this.fixture = typeof p.fixture === "string" && p.fixture ? expand(p.fixture) : null;
    cx.spawn(async (cx) => {
      this.dir = this.fixture ? parentDir(this.fixture) : (typeof p.stateDir === "string" && p.stateDir ? expand(p.stateDir) : await stateDir());
      await this.refresh(cx);
      this.watch(cx);
    });
    cx.timer.every(POLL_MS, (cx) => {
      // Paused while nobody can see the window; the folder watch still catches changes.
      if (window()?.visible === false) return;
      cx.spawn(async (cx) => this.refresh(cx));
    });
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

  isFolded(key, dflt) {
    return typeof this.folds[key] === "boolean" ? this.folds[key] : dflt;
  }

  toggle(key, dflt) {
    this.folds[key] = !this.isFolded(key, dflt);
    try { localStorage.setItem("folds", JSON.stringify(this.folds)); } catch { /* best effort */ }
  }

  render() {
    const t = theme();
    let tree;
    try {
      tree = buildTree(this.status, terminals(), agents());
    } catch (e) {
      // Never crash the sidebar over odd data: drop the file and show live terminals.
      tree = buildTree(null, terminals(), agents());
      this.hint = `Could not read bosun's status: ${firstLine(e?.message)}`;
    }
    setAgentOrder(treeOrder(tree));
    const f = focused();
    const ui = {
      narrow: this.width != null && this.width < NARROW,
      focusedAddr: f?.agent ?? f?.terminal ?? null,
      hint: this.hint,
      sample: this.sample ?? null,
      isFolded: (k, d) => this.isFolded(k, d),
      toggle: (k, d) => this.toggle(k, d),
      focus: (terminal) => run("agent.focus", { terminal }),
      peek: (terminal) => run("terminal.peek", { terminal }),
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
