// Since when a terminal has had its status. Herdr's agents() says it for a terminal with a pane, but a bosun
// lane starts without one, and terminals() leaves `status_ms` empty, so ask hc for those (`hc get`).
// Pure: the host call comes in as `host`, so `node --test adapters/herdr/tests` can load it.
//   host: { hc(args) }

// A terminal's status word, as tree.js reads it (error counts as blocked).
const word = (t) => (t.status === "error" ? "blocked" : t.status);

async function ask(address, host) {
  try {
    const r = await host.hc(["get", address, "--json"]);
    const ms = r.code === 0 ? JSON.parse(r.stdout).status_ms : null;
    return Number.isFinite(ms) ? ms : null;
  } catch {
    return null; // unknown: the row shows no age
  }
}

// Brings `times` (address -> {status, since}) up to date: asks for each live terminal of `shown` (the tree's
// addresses; a lane needs no bosun label to be in it) with no time from agents() whose status is new, or for all of them (`all`: a state that left and came back between two
// looks keeps its old time until then). True when something changed.
export async function refreshTimes(times, shown, terms, agentList, host, all = false) {
  const timed = new Set(agentList.filter((a) => a.since).map((a) => a.address));
  const wanted = new Set(shown);
  const lanes = terms.filter((t) => wanted.has(t.address) && t.status && !timed.has(t.address)
    && (t.state == null || t.state === "live"));
  let changed = false;
  const keep = new Set(lanes.map((t) => t.address));
  for (const address of times.keys()) if (!keep.has(address)) changed = times.delete(address);
  await Promise.all(lanes.map(async (t) => {
    const status = word(t);
    const old = times.get(t.address);
    if (!all && old?.status === status) return;
    const since = await ask(t.address, host);
    if (old?.status !== status || old.since !== since) changed = true;
    times.set(t.address, { status, since });
  }));
  return changed;
}
