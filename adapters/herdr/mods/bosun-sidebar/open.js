// A left click on a row: focus its terminal. A bosun lane is started without a pane, so there is
// nothing to focus: label it for the project's Herdr space first (the same labels the adapter gives a
// top-level terminal), which Herdr adopts as a new tab, then focus it once the pane is there.
// A row with nothing to focus (sample data, closed lane, ended terminal) gets an info toast instead.
// Imports only pure modules: the host calls come in as `host`, so `node --test adapters/herdr/tests` can load it.
//   host: { terminals(), panes(), hc(args), run(name, args), sleep(ms), notify(n), stale() }

import { menuItems } from "./lane.js";

const STEP = 50;
const TRIES = 60; // adoption takes well under this (3 s)

// row: { node: the tree row clicked, sample: fixture data is shown, narrow: it is a rail dot }
export async function openTerminal(address, host, row = {}) {
  const hasPane = () => host.panes().some((p) => p.terminal === address);
  const term = host.terminals().find((t) => t.address === address);
  const project = term?.labels?.["bosun.project"];
  const live = term && (term.state == null || term.state === "live");
  // Nothing to focus: no terminal, or one that ended and left no pane. Herdr would only say "agent.focus failed".
  if (!term || (!live && !hasPane())) return void host.notify(noTerminal(row, term?.labels?.["bosun.lane"] ?? address));
  // No await on this path: a terminal with a pane is focused within the click.
  if (!project || hasPane()) return void host.run("agent.focus", { terminal: address });

  const tab = term.labels["bosun.lane"] || address;
  const r = await host.hc(["label", address, `herdr.space=bosun-${project}`, `herdr.tab=${project}.${tab}`]); // tab ids are global
  if (r.code !== 0) return fail(host, tab, String(r.stderr ?? "").trim().split("\n")[0] || `hc label: exit ${r.code}`);
  for (let i = 0; i < TRIES && !hasPane(); i++) await host.sleep(STEP);
  if (host.stale()) return; // another row was clicked meanwhile
  if (!hasPane()) return fail(host, tab, "Herdr gave it no pane; right-click the row and choose Peek");
  host.run("agent.focus", { terminal: address });
}

// The toast for a row with nothing to focus: the lane, the cause, and what its menu still offers. Never
// Peek: Herdr refuses it for a terminal that is not running. Herdr's toast cuts the body to one line, so
// it stays one short sentence.
function noTerminal({ node, sample, narrow }, fallback) {
  const closed = node?.phase === "closed" || node?.phase === "merged";
  const [cause, alone] = sample ? ["Sample data", "Sample data, so there is no terminal."]
    : closed ? ["Lane closed", "This lane is closed."]
    : ["Its terminal has ended", "Its terminal has ended."];
  // A rail dot has no menu.
  const ids = narrow || !node ? [] : menuItems(node).map((i) => i.id);
  const things = [ids.includes("doc") && (node.doc.name === "brief" ? "brief" : "report"), ids.includes("pr") && "PR"].filter(Boolean);
  const body = things.length ? `${cause}; right-click for the ${things.join(" or ")}.` : alone;
  return { title: `No terminal for ${node?.lane_id ?? fallback}`, body, level: "info" };
}

function fail(host, tab, body) {
  host.notify({ title: `Could not open ${tab}`, body, level: "error" });
}
