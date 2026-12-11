#!/bin/sh
# `herdr-app check` renders a mod's first frame only, before init's async work (the fixture read)
# lands. This builds a throwaway copy of the mod whose view renders fixture.json at once, wide and as
# the rail, with a few fake live terminals, and checks that. Needs herdr-app; changes nothing outside
# a temp directory.
set -eu
here=$(cd "$(dirname "$0")" && pwd)
mod="$here/../mods/bosun-sidebar"
tmp=$(mktemp -d)
trap 'rm -rf "$tmp"' EXIT
cp -f "$mod"/*.js "$mod"/*.svg "$mod"/mod.json "$tmp"/
{ printf 'export default '; cat "$mod/fixture.json"; printf ';\n'; } > "$tmp/fixture-data.js"
cat > "$tmp/main.js" <<'EOF'
import { View, div } from "gpui-kit";
import { v_flex } from "gpui-base";
import { theme } from "herdr";
import { buildTree } from "./tree.js";
import { renderSidebar } from "./view.js";
import { renderIssue } from "./issue.js";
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
      isFolded: (k, d) => (k in folds ? folds[k] : d), toggle: () => {}, focus: () => {}, peek: () => {}, openIssue: () => {},
    });
    return v_flex().size_full()
      .child(div().h(600).child(renderSidebar(t, tree, ui(false, { "bs-others": false }))))
      .child(div().h(600).child(renderSidebar(t, tree, ui(false, { "bs-p-orchard": true, "bs-l-bosun/hka-3": true, "bs-r-bosun": false }))))
      .child(div().h(300).child(renderIssue(t, { id: "orc-20", title: "Faster import", text: "orc-20: Faster import\nStatus: open", error: null }, { close: () => {} })))
      .child(div().w(44).h(400).child(renderSidebar(t, tree, ui(true, {}))));
  }
}
EOF
out=$(herdr-app check "$tmp" --print-spec 2>&1) || { printf '%s\n' "$out"; exit 1; }
# The fixture's rows must be in the spec, not just a passing empty frame.
for want in 'bosun-hka.3' 'ratchet · build' '#9 …' 'reviewer' 'Other agents' 'coordinator' '#41 ✓' 'Ready' 'Crash when the state directory is missing' 'P0' 'bosun-aaa.4' 'Status: open'; do
  printf '%s' "$out" | grep -qF "$want" || { printf 'missing in rendered spec: %s\n%s\n' "$want" "$out"; exit 1; }
done
[ "${PRINT:-}" ] && printf "%s\n" "$out"; printf "%s\n" "$out" | tail -n 1
