// The claim logic of the OpenCode inbox plugin against a temp inbox, with a fake plugin context.
// Run by tests/test_builtin_opencode.py, which places the plugin as a launch does and names it in $PLUGIN.
import assert from "node:assert/strict";
import fs from "node:fs";
import path from "node:path";
import { afterEach, beforeEach, test } from "node:test";
import { pathToFileURL } from "node:url";

const PLUGIN = process.env.PLUGIN;
const plugin = (await import(pathToFileURL(PLUGIN))).default;
const SESSION = process.env.SESSION;
const ROOT = path.resolve(path.dirname(PLUGIN), "..", "..");
const LANE = path.join(ROOT, ".bosun", "lanes", "D-1");
const INBOX = path.join(LANE, "inbox");
const DONE = path.join(INBOX, "delivered");
const IGNORE = path.join(path.dirname(PLUGIN), ".gitignore");

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
async function until(check, what) {
  for (let i = 0; i < 300; i++) {
    if (check()) return;
    await sleep(10);
  }
  assert.fail(`timed out waiting for ${what}`);
}
const settle = () => sleep(150); // many polls: what has not happened by now will not

const put = (name, text = name) => fs.writeFileSync(path.join(INBOX, name), text);
const left = () => fs.readdirSync(INBOX).filter((n) => n.endsWith(".md")).sort();
const taken = () => fs.readdirSync(DONE).filter((n) => n.endsWith(".md") && !n.startsWith(".")).sort();

// A plugin context whose turn is busy until `endTurn()`, and whose session events are `say(sessionID)`.
function fake({ busy = false, fail = 0 } = {}) {
  const f = { prompts: [], tries: [], waits: 0, fail };
  const events = [];
  let wake = () => {};
  let release = () => {};
  let turn = busy ? new Promise((r) => (release = r)) : Promise.resolve();
  f.endTurn = () => release();
  f.say = (sessionID) => {
    events.push({ type: "session.execution.started", data: { sessionID } });
    wake();
  };
  f.ctx = {
    event: {
      async *subscribe() {
        for (;;) {
          while (events.length) yield events.shift();
          await new Promise((r) => (wake = r));
        }
      },
    },
    session: {
      async wait({ sessionID }) {
        assert.equal(sessionID, SESSION);
        f.waits += 1;
        await turn;
      },
      async prompt(input) {
        f.tries.push(input);
        if (f.fail > 0) {
          f.fail -= 1;
          throw new Error("server said no");
        }
        f.prompts.push(input);
      },
    },
  };
  return f;
}

let stops = [];
async function start(options) {
  const f = fake(options);
  const stop = await plugin.setup(f.ctx);
  stops.push(stop);
  f.stop = stop;
  return f;
}

beforeEach(() => {
  fs.rmSync(LANE, { recursive: true, force: true });
  fs.rmSync(IGNORE, { force: true });
  fs.mkdirSync(DONE, { recursive: true });
});
afterEach(() => {
  for (const stop of stops) stop();
  stops = [];
});

test("a message is claimed when the turn ends and handed over as a queued user turn", async () => {
  const f = await start({ busy: true });
  f.say(SESSION);
  put("100-1.md", "bosun: message from the owner to lane D-1\n\nstop there\n");
  await until(() => f.waits > 0, "the wait for the turn");
  await settle();
  assert.deepEqual(left(), ["100-1.md"]); // not claimed mid-turn: bosun may still take it back
  assert.equal(f.tries.length, 0);
  f.endTurn();
  await until(() => f.prompts.length === 1, "the handover");
  await settle();
  assert.equal(f.prompts.length, 1);
  const [sent] = f.prompts;
  assert.equal(sent.sessionID, SESSION);
  assert.equal(sent.delivery, "queue");
  assert.equal(sent.text, "bosun: message from the owner to lane D-1\n\nstop there\n");
  assert.match(sent.id, /^msg_/);
  assert.deepEqual(left(), []);
  assert.deepEqual(taken(), ["100-1.md"]);
});

test("the file is claimed before it is handed over", async () => {
  const f = await start();
  const seen = [];
  f.ctx.session.prompt = async () => seen.push([left(), taken()]);
  f.say(SESSION);
  put("100-1.md");
  await until(() => seen.length, "the handover");
  assert.deepEqual(seen[0], [[], ["100-1.md"]]);
});

test("several waiting messages are handed over oldest first, hidden files left alone", async () => {
  const f = await start({ busy: true });
  f.say(SESSION);
  put("200-1.md", "second");
  put("100-1.md", "first");
  put(".300-1.md.tmp", "half");
  put(".400-1.md", "hidden");
  f.endTurn();
  await until(() => f.prompts.length === 2, "both handovers");
  assert.deepEqual(f.prompts.map((p) => p.text), ["first", "second"]);
  assert.notEqual(f.prompts[0].id, f.prompts[1].id);
  assert.deepEqual(left(), [".400-1.md"]);
});

test("a program that does not run the lane's session takes nothing", async () => {
  const f = await start();
  f.say("ses_someone_else");
  put("100-1.md");
  await settle();
  assert.deepEqual(left(), ["100-1.md"]);
  assert.equal(f.tries.length, 0);
});

test("a message bosun took back while the turn ran is not handed over", async () => {
  const f = await start({ busy: true });
  f.say(SESSION);
  put("100-1.md");
  await until(() => f.waits > 0, "the wait for the turn");
  fs.rmSync(path.join(INBOX, "100-1.md"));
  f.endTurn();
  await settle();
  assert.equal(f.tries.length, 0);
});

test("a claimed message whose handover fails is tried again under the same id, once it succeeds never again", async () => {
  const f = await start({ fail: 3 });
  f.say(SESSION);
  put("100-1.md");
  put("200-1.md");
  await until(() => f.prompts.length === 2, "both handovers");
  await settle();
  assert.deepEqual(f.prompts.map((p) => p.text), ["100-1.md", "200-1.md"]); // order kept
  assert.equal(new Set(f.tries.slice(0, 4).map((p) => p.id)).size, 1);
  assert.equal(f.tries.length, 5);
  assert.match(fs.readFileSync(path.join(LANE, "inbox-plugin.log"), "utf8"), /server said no/);
  f.stop();
  const again = await start();
  again.say(SESSION);
  await settle();
  assert.equal(again.tries.length, 0);
});

test("a message claimed by a run that stopped before handing it over is handed over by the next", async () => {
  fs.writeFileSync(path.join(DONE, "100-1.md"), "left behind");
  const f = await start();
  f.say(SESSION);
  await until(() => f.prompts.length === 1, "the handover");
  assert.equal(f.prompts[0].text, "left behind");
});

test("unloading while a turn runs claims nothing", async () => {
  const f = await start({ busy: true });
  f.say(SESSION);
  put("100-1.md");
  await until(() => f.waits > 0, "the wait for the turn");
  f.stop();
  f.endTurn();
  await settle();
  assert.deepEqual(left(), ["100-1.md"]);
  assert.equal(f.tries.length, 0);
});

test("the plugin ignores itself in git, and leaves a .gitignore that is there", async () => {
  await start();
  assert.deepEqual(fs.readFileSync(IGNORE, "utf8").split("\n").filter(Boolean), ["bosun-inbox-*.js", ".gitignore"]);
  fs.writeFileSync(IGNORE, "theirs\n");
  await start();
  assert.equal(fs.readFileSync(IGNORE, "utf8"), "theirs\n");
});
