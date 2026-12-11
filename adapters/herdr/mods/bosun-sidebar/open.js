// A left click on a row: focus its terminal. A bosun lane is started without a pane, so there is
// nothing to focus: label it for the project's Herdr space first (the same labels the adapter gives a
// top-level terminal), which Herdr adopts as a new tab, then focus it once the pane is there.
// No imports: the host calls come in as `host`, so `node --test adapters/herdr/tests` can load it.
//   host: { terminals(), panes(), hc(args), run(name, args), sleep(ms), notify(n), stale() }

const STEP = 50;
const TRIES = 60; // adoption takes well under this (3 s)

export async function openTerminal(address, host) {
  const hasPane = () => host.panes().some((p) => p.terminal === address);
  const term = host.terminals().find((t) => t.address === address);
  const project = term?.labels?.["bosun.project"];
  const live = term && (term.state == null || term.state === "live");
  // Nothing to focus: a sample-data row, or a lane whose terminal is gone. Herdr would only say "agent.focus failed".
  if (!term || !live) return void host.notify({ title: "Nothing to open", body: address ? `${address} is not a live terminal${term ? ` (${term.state})` : ""}` : "this row has no terminal", level: "error" });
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

function fail(host, tab, body) {
  host.notify({ title: `Could not open ${tab}`, body, level: "error" });
}
