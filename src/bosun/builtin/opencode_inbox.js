// Placed by bosun in a lane's .opencode/plugins/: hands the lane's inbox messages to its OpenCode session
// (docs/architecture.md, "Messages to a lane"). It claims each file at once by renaming it into
// inbox/delivered/, then reads it and admits it with delivery "queue": OpenCode shows it to the agent when
// the current turn ends. When OpenCode says it handed the message to the agent (session.inbox.delivered), the
// plugin writes its seen marker, delivered/.<name>.seen: bosun takes no report as the answer before then.
// When the message is taken out of OpenCode's queue first (session.inbox.cancelled), it writes
// delivered/.<name>.cancelled instead: no answer is owed, and later reports are not held back.
import fs from "node:fs";
import path from "node:path";

// { lane, session, every: ms between looks, patience: ms to wait for OpenCode to answer a handover }
const CONFIG = __BOSUN_CONFIG__;
const TRIES = 5; // refusals before the agent is told where a message is, in place of its text
const LANE = path.resolve(import.meta.dirname, "..", "..", ".bosun", "lanes", CONFIG.lane);
const INBOX = path.join(LANE, "inbox");
const DONE = path.join(INBOX, "delivered");

const messages = (dir) => {
  try {
    return fs.readdirSync(dir).filter((n) => n.endsWith(".md") && !n.startsWith(".")).sort();
  } catch {
    return [];
  }
};
// Marks a claimed file as handed over. A claimed file without it is still owed: the handover failed, or
// the program stopped first.
const mark = (name) => path.join(DONE, `.${name}.handed`);
// Marks a claimed file as seen by the agent: its mtime is when the queued message started a turn.
const seen = (name) => path.join(DONE, `.${name}.seen`);
// Marks a claimed file as cancelled in OpenCode before the agent got it.
const cancelled = (name) => path.join(DONE, `.${name}.cancelled`);
const settled = (name) => fs.existsSync(seen(name)) || fs.existsSync(cancelled(name));
const waiting = () => [
  ...messages(DONE).filter((n) => !fs.existsSync(mark(n)) && !settled(n)),
  ...messages(INBOX),
];

// False when the file is gone: bosun took it back to type it.
function claim(name) {
  if (fs.existsSync(path.join(DONE, name))) return true;
  try {
    fs.renameSync(path.join(INBOX, name), path.join(DONE, name));
    return true;
  } catch (error) {
    if (error.code === "ENOENT") return false;
    throw error;
  }
}

class NoAnswer extends Error {}

function within(ms, promise) {
  let timer;
  const late = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new NoAnswer(`no answer in ${ms} ms`)), ms);
  });
  return Promise.race([promise, late]).finally(() => clearTimeout(timer));
}

export default {
  id: `bosun.inbox.${CONFIG.lane}`,
  async setup(ctx) {
    const sessionID = CONFIG.session;
    // The id a message is admitted under is made from its file's name, so a retried handover is admitted
    // once, and the name can be read back from it.
    const PREFIX = "msg_bosun_";
    const TAIL = `_${sessionID.slice(-12)}`;
    const idOf = (name, refused) => `${PREFIX}${name.slice(0, -3)}${TAIL}${refused ? "_ref" : ""}`;
    const nameOf = (id) => {
      if (typeof id !== "string" || !id.startsWith(PREFIX)) return undefined;
      let rest = id.slice(PREFIX.length);
      if (rest.endsWith("_ref")) rest = rest.slice(0, -4);
      return rest.endsWith(TAIL) ? `${rest.slice(0, -TAIL.length)}.md` : undefined;
    };
    // Any OpenCode started in this folder loads this file, and sessions are shared between them. Only the
    // one that runs the lane's session reports events for it, so nothing is claimed before one is seen.
    let armed = false;
    let listening = false;
    let stopped = false;
    let busy = false;
    let events; // the subscription, closed when the plugin is unloaded
    const refusals = new Map(); // message file -> times OpenCode refused it
    const logged = new Set();

    const log = (what) => {
      if (logged.has(what)) return;
      try {
        fs.appendFileSync(path.join(LANE, "inbox-plugin.log"), `${new Date().toISOString()} ${what}\n`);
        logged.add(what);
      } catch {
        // nowhere to say it; said at a later look if the file can be written by then
      }
    };

    // The queued message `id` has reached the agent (or, `how` cancelled, left the queue without reaching
    // it): mark its claimed file, once.
    const settle = (id, how) => {
      const name = nameOf(id);
      if (!name || !fs.existsSync(path.join(DONE, name)) || settled(name)) return;
      try {
        fs.writeFileSync(how(name), "");
      } catch (error) {
        log(`${name}: ${how === seen ? "seen" : "cancelled"} marker: ${error?.message ?? error}`);
      }
    };

    // Listens as long as the plugin is loaded: for the session's first event (until then nothing is
    // claimed), and for each of our messages OpenCode hands to the agent or takes out of its queue.
    const listen = async () => {
      listening = true;
      try {
        events = ctx.event.subscribe();
        for await (const event of events) {
          if (stopped) break;
          if (event.data?.sessionID !== sessionID) continue;
          armed = true;
          if (event.type === "session.inbox.delivered") settle(event.data.inboxID, seen);
          if (event.type === "session.inbox.cancelled") settle(event.data.inboxID, cancelled);
        }
      } catch {
        // subscribed again at the next look
      }
      listening = false;
    };

    const hand = async (name) => {
      if (!claim(name)) return;
      const file = path.join(DONE, name);
      // A message OpenCode will not take must not sit unseen: bosun already counts it as delivered.
      const refused = (refusals.get(name) ?? 0) >= TRIES;
      const text = refused
        ? `bosun: a message to this lane could not be handed over. Read it in ${file}`
        : fs.readFileSync(file, "utf8");
      // The id is the file's: OpenCode admits it once, however often this is tried.
      const id = idOf(name, refused);
      await within(CONFIG.patience, ctx.session.prompt({ sessionID, id, text, delivery: "queue" }));
      fs.writeFileSync(mark(name), "");
    };

    // A message that cannot be handed over is tried again at the next look, and holds back none of the others.
    const deliver = async () => {
      for (const name of waiting()) {
        if (stopped) return;
        try {
          await hand(name);
        } catch (error) {
          // No answer is no refusal: the message may yet be admitted.
          if (!(error instanceof NoAnswer)) refusals.set(name, (refusals.get(name) ?? 0) + 1);
          log(`${name}: ${error?.message ?? error}`);
        }
      }
    };

    const look = async () => {
      if (!listening) listen();
      if (!armed || busy) return;
      busy = true;
      try {
        await deliver();
      } catch (error) {
        log(String(error?.message ?? error));
      } finally {
        busy = false;
      }
    };

    listen();
    const timer = setInterval(look, CONFIG.every);
    return () => {
      stopped = true;
      clearInterval(timer);
      // Unsubscribe now, not at the next event on the bus.
      try {
        Promise.resolve(events?.return?.()).catch(() => {});
      } catch {
        // already closed
      }
    };
  },
};
