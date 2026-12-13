// Placed by bosun in a lane's .opencode/plugins/: hands the lane's inbox messages to its OpenCode session
// (docs/architecture.md, "Messages to a lane"). When the turn ends it claims each file by renaming it into
// inbox/delivered/, then reads it and admits it as the session's next user turn.
import fs from "node:fs";
import path from "node:path";

const CONFIG = __BOSUN_CONFIG__; // { lane, session, every: ms between looks }
const HERE = import.meta.dirname;
const LANE = path.resolve(HERE, "..", "..", ".bosun", "lanes", CONFIG.lane);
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
const waiting = () => [...messages(DONE).filter((n) => !fs.existsSync(mark(n))), ...messages(INBOX)];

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

export default {
  id: `bosun.inbox.${CONFIG.lane}`,
  async setup(ctx) {
    const sessionID = CONFIG.session;
    // Untracked files would stop the worktree from being removed when the lane closes.
    try {
      fs.writeFileSync(path.join(HERE, ".gitignore"), "bosun-inbox-*.js\n.gitignore\n", { flag: "wx" });
    } catch {
      // there already, and not ours to change
    }

    // Any OpenCode started in this folder loads this file, and sessions are shared between them. Only the
    // one that runs the lane's session reports events for it, so nothing is claimed before one is seen.
    let armed = false;
    let listening = false;
    let stopped = false;
    let busy = false;
    let said = "";

    const listen = async () => {
      listening = true;
      try {
        for await (const event of ctx.event.subscribe()) {
          if (event.data?.sessionID === sessionID) {
            armed = true;
            break;
          }
        }
      } catch {
        // subscribed again at the next look
      }
      listening = false;
    };

    const deliver = async () => {
      if (!waiting().length) return;
      await ctx.session.wait({ sessionID }); // until the current turn ends
      for (const name of waiting()) {
        if (stopped) return;
        if (!claim(name)) continue;
        const text = fs.readFileSync(path.join(DONE, name), "utf8");
        // The id is the file's: OpenCode admits it once, however often this is tried.
        const id = `msg_bosun_${name.slice(0, -3)}_${sessionID.slice(-12)}`;
        await ctx.session.prompt({ sessionID, id, text, delivery: "queue" });
        fs.writeFileSync(mark(name), "");
      }
    };

    const look = async () => {
      if (!armed) {
        if (!listening) listen();
        return;
      }
      if (busy) return;
      busy = true;
      try {
        await deliver();
        said = "";
      } catch (error) {
        const what = String(error?.message ?? error);
        if (what !== said) fs.appendFileSync(path.join(LANE, "inbox-plugin.log"), `${new Date().toISOString()} ${what}\n`);
        said = what;
      }
      busy = false;
    };

    listen();
    const timer = setInterval(look, CONFIG.every);
    return () => {
      stopped = true;
      clearInterval(timer);
    };
  },
};
