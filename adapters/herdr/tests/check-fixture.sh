#!/bin/sh
# `herdr-app check` renders a mod's first frame only, before init's async work (the fixture read)
# lands. This builds a throwaway copy of the mod whose view renders fixture.json at once, wide and as
# the rail, with a few fake live terminals, and checks that. Needs herdr-app; changes nothing outside
# a temp directory: herdr-app runs from an empty environment with a private HOME (it writes app data under
# HOME), so no HC_* or HERDR_* variable from the caller's shell can point it at a running Herdr or core.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
mod="$here/../mods/bosun-sidebar"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
mkdir -p "$tmp/mod"
cp -f "$mod"/*.js "$mod"/*.svg "$mod"/mod.json "$tmp/mod"/
{ printf 'export default '; cat "$mod/fixture.json"; printf ';\n'; } > "$tmp/mod/fixture-data.js"
cat > "$tmp/mod/main.js" <<'EOF'
import { View, div } from "gpui-kit";
import { v_flex } from "gpui-base";
import { theme } from "herdr";
import { buildTree } from "./tree.js";
import { renderSidebar } from "./view.js";
import { renderIssue, renderLane } from "./issue.js";
import status from "./fixture-data.js";

const terms = [
  { address: "t7", labels: { "bosun.project": "bosun", "bosun.lane": "hka-3" }, state: "live", status: "working", parent: "t3" },
  { address: "t30", labels: { "bosun.project": "demo", "bosun.role": "builder", "bosun.lane": "x" }, state: "live", status: "idle", parent: null },
];
const agentList = [{ address: "t7", status: "working" }, { address: "t40", status: "idle", space_name: "home", title: "shell" }];

export default class Harness extends View {
  render() {
    const t = theme();
    const tree = buildTree(status, terms, agentList);
    const ui = (narrow, folds) => ({
      narrow, focusedAddr: "t7", hint: null, sample: "Fixture: made-up data",
      isFolded: (k, d) => (k in folds ? folds[k] : d), toggle: () => {}, focus: () => {}, peek: () => {}, openIssue: () => {}, openLane: () => {},
    });
    return v_flex().size_full()
      .child(div().h(600).child(renderSidebar(t, tree, ui(false, { "bs-others": false, "bs-w-bosun": false }))))
      .child(div().h(600).child(renderSidebar(t, tree, ui(false, { "bs-p-orchard": true, "bs-l-bosun/hka-3": true, "bs-r-bosun": false }))))
      .child(div().h(300).child(renderIssue(t, { id: "orc-20", title: "Faster import", text: "orc-20: Faster import\nStatus: open", error: null }, { close: () => {} })))
      .child(div().h(200).child(renderLane(t, { id: "hka-3", title: "Lane detail popup", role: "builder", name: "report", loaded: true, text: "## Result\nstatus: done\nsummary: <b>not markup</b>", url: "https://github.com/example/bosun/pull/9" }, { close: () => {}, openUrl: () => {} })))
      .child(div().w(44).h(400).child(renderSidebar(t, tree, ui(true, {}))));
  }
}
EOF
mkdir -p "$tmp/home"
out=$(env -i PATH="$PATH" LANG="${LANG:-C.UTF-8}" HOME="$tmp/home" herdr-app check "$tmp/mod" --print-spec 2>&1) || { printf '%s\n' "$out"; exit 1; }
# The fixture's rows must be in the spec, not just a passing empty frame.
for want in 'bosun-hka.3' 'ratchet · build' 'both full' 'Builder lanes 3 of 3, reviewer lanes 2 of 2: full' 'Builder lanes 4 of 4, reviewer lanes 2 of 2: full' '#9 …' 'reviewer' 'Other agents' 'coordinator' '#41 ✓' 'Ready' 'Crash when the state directory is missing' 'P0' 'bosun-aaa.4' 'Status: open' 'Open PRs · 2' 'PR #7 open, checks passing' 'Open PRs · 2: #7 passing, #142 failing' 'lane closed' 'bosun\nOpen PRs · 2: #7 passing, #142 failing' 'Show the PR of a closed lane' '#7 ✓' '#142 ✗' 'Open PR' 'status: done' 'builder hka-3' 'click for details' 'bs-pr-bosun/hka-10-2' 'bs-pr-bosun/a8k-3-2'; do
  printf '%s' "$out" | grep -qF "$want" || { printf 'missing in rendered spec: %s\n%s\n' "$want" "$out"; exit 1; }
done
# A lane row's second line starts with the issue id and has no branch; the tooltip keeps the branch.
for want in 'text "bosun-hka.3 · reported · standard"' '\nphase reported\n' 'text "bosun-eny.6 · deep"' 'text "orc-12 · standard"' 'text "deep"' '\nbranch hka-3-sidebar\n'; do
  printf '%s' "$out" | grep -qF "$want" || { printf 'missing in rendered spec: %s\n%s\n' "$want" "$out"; exit 1; }
done
# A report that needs someone is marked on line 2, in place of the phase; its summary is in the tooltip.
for want in 'text "needs you"' 'text "1 major"' '\nreport: waiting on an answer about the flag name'; do
  printf '%s' "$out" | grep -qF "$want" || { printf 'missing in rendered spec: %s\n%s\n' "$want" "$out"; exit 1; }
done
# The row tooltip says the mark and the tier; a folded lane's also says what its reviewer found.
for want in 'builder · needs you\ntier deep\nreport: ' '\ntier standard\n' '\nreviewer: 1 major\n'; do
  printf '%s' "$out" | grep -qF "$want" || { printf 'missing in rendered spec: %s\n%s\n' "$want" "$out"; exit 1; }
done
# The rail has no line 2, so a marked lane's tooltip says why its dot asks for attention.
for want in 'bosun status --json\nneeds you\nreport: waiting on an answer about the flag name' 'lanes > reviewers\nhka-3-r1\n1 major\nreport: folded rows lose the mark'; do
  printf '%s' "$out" | grep -qF "$want" || { printf 'missing in rendered spec: %s\n%s\n' "$want" "$out"; exit 1; }
done
# The Open PRs group is a PR icon in its worst PR's color, on the rail and in the folded header: never a
# lane's round dot (a pending PR would breathe like a live agent).
rail=$(printf '%s' "$out" | grep -A2 'id\[Str("bs-rw-bosun")\]')
printf '%s' "$rail" | grep -qF 'svg "mods/bosun-sidebar/pr.svg" .size[Number(12.0)] .text_color[Str("#f0705f")]' || { printf 'the rail group cell is not a red PR icon\n%s\n' "$rail"; exit 1; }
if printf '%s' "$rail" | grep -qF 'rounded[Number(8.0)]'; then echo 'the rail group cell draws a lane dot'; exit 1; fi
# The folded header ends with the same icon, not a dot.
head=$(printf '%s' "$out" | grep -A6 'id\[Str("bs-w-bosun")\]')
printf '%s' "$head" | grep -qF 'svg "mods/bosun-sidebar/pr.svg" .size[Number(11.0)] .text_color[Str("#f0705f")]' || { printf 'the folded Open PRs header has no red PR icon\n%s\n' "$head"; exit 1; }
if printf '%s' "$head" | grep -qF 'rounded[Number(8.0)]'; then echo 'the folded header draws a lane dot'; exit 1; fi
# A project header with no cap has nothing under its name: it is centred; one with a cap hangs the word line below.
printf '%s' "$out" | grep -F 'id[Str("bs-ph-demo")]' | grep -qF '.items_center .cursor_pointer' || { echo 'a header with no cap is not centred'; exit 1; }
printf '%s' "$out" | grep -F 'id[Str("bs-ph-orchard")]' | grep -qF '.items_start .cursor_pointer' || { echo 'a header with a cap is not top-aligned'; exit 1; }
if printf '%s' "$out" | grep -E '^ *text ".*(hka-3-sidebar|eny-6-cli|away/)'; then echo 'a branch name is drawn in a row'; exit 1; fi
# The "Needs you" group, in two more renders of their own: with every project folded it still lists the
# blocked lanes and no project's rows are drawn; with nothing blocked there is no trace of it.
group() { # <name> <status expression>
  cp -rf "$tmp/mod" "$tmp/$1"
  cat > "$tmp/$1/main.js" <<EOF
import { View } from "gpui-kit";
import { theme } from "herdr";
import { buildTree } from "./tree.js";
import { renderSidebar } from "./view.js";
import status from "./fixture-data.js";

export default class Harness extends View {
  render() {
    const ui = { narrow: false, focusedAddr: null, hint: null, sample: null, menuKey: null,
      isFolded: (k, d) => (k.startsWith("bs-p-") ? true : d), toggle: () => {}, focus: () => {}, peek: () => {}, setMenu: () => {} };
    return renderSidebar(theme(), buildTree($2, [], []), ui);
  }
}
EOF
  env -i PATH="$PATH" LANG="${LANG:-C.UTF-8}" HOME="$tmp/home" herdr-app check "$tmp/$1" --print-spec 2>&1
}
folded=$(group folded 'status') || { printf '%s\n' "$folded"; exit 1; }
for want in 'id[Str("bs-nh")]' 'id[Str("bs-n-bosun/eny-6")]' 'id[Str("bs-n-bosun/hka-3-r1")]' 'bs-n-bosun/eny-6-menu' 'text "Needs you"' 'text "eny.6"' 'text "hka-3-r1"' 'text "needs you"' 'text "1 major"'; do
  printf '%s' "$folded" | grep -qF "$want" || { printf 'missing with all projects folded: %s\n%s\n' "$want" "$folded"; exit 1; }
done
if printf '%s' "$folded" | grep -qF 'bs-row-bosun/eny-6'; then echo 'a folded project still draws its lane rows'; exit 1; fi
calm=$(group calm '{ projects: status.projects.map((p) => ({ ...p, lanes: p.lanes.map((l) => ({ ...l, report: null, status: "idle" })) })) }') \
  || { printf '%s\n' "$calm"; exit 1; }
printf '%s' "$calm" | grep -qF 'id[Str("bs-ph-bosun")]' || { printf 'the render with nothing blocked drew no projects\n%s\n' "$calm"; exit 1; }
if printf '%s' "$calm" | grep -E 'bs-nh|bs-n-|text "Needs you"'; then echo 'the Needs you group is drawn with nothing blocked'; exit 1; fi
# Time in state, with a fixed clock: on line 2 while working or blocked (and in the "Needs you" group), in the
# tooltip for every state. t9 has no pane, so its time is the fetched one.
cp -rf "$tmp/mod" "$tmp/aged"
cat > "$tmp/aged/main.js" <<'EOF'
import { View } from "gpui-kit";
import { theme } from "herdr";
import { buildTree } from "./tree.js";
import { renderSidebar } from "./view.js";
import status from "./fixture-data.js";

const NOW = 1800000000000;
const live = (address, lane, s) => ({ address, labels: { "bosun.project": "bosun", "bosun.lane": lane }, state: "live", status: s, parent: null });
const terms = [live("t3", "bosun-coord", "working"), live("t7", "hka-3", "working"), live("t8", "eny-6", "blocked"), live("t9", "hka-3-r1", "done")];
const agents = ["t3", "t7", "t8"].map((address) => ({ address, status: terms.find((t) => t.address === address).status, since: NOW - 720000 }));
const times = new Map([["t9", { status: "done", since: NOW - 7200000 }]]);

export default class Harness extends View {
  render() {
    const ui = { now: NOW, narrow: false, focusedAddr: null, hint: null, sample: null, menuKey: null,
      isFolded: (k, d) => d, toggle: () => {}, focus: () => {}, peek: () => {}, setMenu: () => {} };
    return renderSidebar(theme(), buildTree(status, terms, agents, times), ui);
  }
}
EOF
aged=$(env -i PATH="$PATH" LANG="${LANG:-C.UTF-8}" HOME="$tmp/home" herdr-app check "$tmp/aged" --print-spec 2>&1) || { printf '%s\n' "$aged"; exit 1; }
for want in 'text "needs you · 12m"' 'text "eny.6"' 'text "hka.3 · reported"' 'text "· 12m"' 'text "12m"' 'Coordinator · Working · 12m · t3' 'builder · needs you · 12m' 'reviewer · 1 major · 2h' 'text "1 major · 2h"'; do
  printf '%s' "$aged" | grep -qF "$want" || { printf 'missing with ages: %s\n%s\n' "$want" "$aged"; exit 1; }
done
if printf '%s' "$out" | grep -E 'text ".*· [0-9]+[smhd]"'; then echo 'an age is drawn with no time known'; exit 1; fi
# A lane on another machine names it on line 2, in its tooltips and on its "Needs you" row.
cp -rf "$tmp/mod" "$tmp/remote"
cat > "$tmp/remote/main.js" <<'EOF'
import { View } from "gpui-kit";
import { theme } from "herdr";
import { buildTree } from "./tree.js";
import { renderSidebar } from "./view.js";

const lane = (n, machine, status, report = null) => ({ lane_id: `orc-${n}`, issue: `orc-${n}`, issue_title: `Task ${n}`, role: "builder",
  tier: "standard", phase: "started", address: `${machine}/t2`, machine, status, report });
const status = { projects: [{ name: "orchard", lanes: [
  lane(22, "orchard-box", "blocked", { status: "blocked" }), lane(23, "orchard-gpu", "unknown")] }] };

export default class Harness extends View {
  render() {
    const ui = { narrow: false, focusedAddr: null, hint: null, sample: null, menuKey: null,
      isFolded: (k, d) => d, toggle: () => {}, focus: () => {}, peek: () => {}, setMenu: () => {} };
    return renderSidebar(theme(), buildTree(status, [], []), ui);
  }
}
EOF
remote=$(env -i PATH="$PATH" LANG="${LANG:-C.UTF-8}" HOME="$tmp/home" herdr-app check "$tmp/remote" --print-spec 2>&1) || { printf '%s\n' "$remote"; exit 1; }
for want in 'text "orc-22 · on orchard-box · standard"' 'text "orc-23 · on orchard-gpu · standard"' 'orchard-box"' '\nmachine orchard-box\n' '\nmachine orchard-gpu · not connected\n'; do
  printf '%s' "$remote" | grep -qF "$want" || { printf 'missing with remote lanes: %s\n%s\n' "$want" "$remote"; exit 1; }
done
[ "${PRINT:-}" ] && printf "%s\n" "$out"; printf "%s\n" "$out" | tail -n 1
