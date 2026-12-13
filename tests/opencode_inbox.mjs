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
const LOG = path.join(LANE, "inbox-plugin.log");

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
const marker = (name) => path.join(DONE, `.${name}.seen`);

// A plugin context whose session events are `say(sessionID)`, and `reach(id)` when OpenCode hands the queued
// input `id` to the agent (a turn starts with it). Its turn never ends: there is no
// `session.wait`, since a message is admitted at once and OpenCode queues it until the turn is over.
// `fail` handovers are rejected first; one whose text is `refuse` always is, and `hang` never answers.
function fake({ fail = 0, refuse, hang } = {}) {
  const f = { prompts: [], tries: [], fail };
  const events = [];
  let wake = () => {};
  f.say = (sessionID) => {
    events.push({ type: "session.execution.started", data: { sessionID } });
    wake();
  };
  f.reach = (inboxID, sessionID = SESSION) => {
    events.push({ type: "session.inbox.delivered", data: { sessionID, inboxID } });
    wake();
  };
  f.cancel = (inboxID, sessionID = SESSION) => {
    events.push({ type: "session.inbox.cancelled", data: { sessionID, inboxID } });
    wake();
  };
  f.closed = 0; // subscriptions closed by return()
  f.ctx = {
    event: {
      subscribe() {
        let done = false;
        return {
          [Symbol.asyncIterator]() {
            return this;
          },
          async next() {
            while (!done && !events.length) await new Promise((r) => (wake = r));
            return done ? { done: true, value: undefined } : { done: false, value: events.shift() };
          },
          async return() {
            if (!done) f.closed += 1;
            done = true;
            wake();
            return { done: true, value: undefined };
          },
        };
      },
    },
    session: {
      async prompt(input) {
        f.tries.push(input);
        if (input.text === hang) await new Promise(() => {});
        if (input.text === refuse) throw new Error("server said no");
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
  fs.mkdirSync(DONE, { recursive: true });
});
afterEach(() => {
  for (const stop of stops) stop();
  stops = [];
});

test("a message is claimed at once, during a turn too, and admitted as a queued user turn", async () => {
  const f = await start();
  f.say(SESSION); // a turn is running
  put("100-1.md", "bosun: message from the owner to lane D-1\n\nstop there\n");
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
  const f = await start();
  put("200-1.md", "second");
  put("100-1.md", "first");
  put(".300-1.md.tmp", "half");
  put(".400-1.md", "hidden");
  f.say(SESSION);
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

test("a message bosun takes back before it is claimed is not handed over", async () => {
  const f = await start();
  const admit = f.ctx.session.prompt;
  f.ctx.session.prompt = async (input) => {
    fs.rmSync(path.join(INBOX, "200-1.md"), { force: true }); // gone after it was listed
    await admit(input);
  };
  put("100-1.md");
  put("200-1.md");
  f.say(SESSION);
  await until(() => f.prompts.length === 1, "the handover");
  await settle();
  assert.deepEqual(f.tries.map((p) => p.text), ["100-1.md"]);
  assert.ok(!fs.existsSync(path.join(LANE, "inbox-plugin.log")));
});

test("a claimed message whose handover fails is tried again under the same id, once it succeeds never again", async () => {
  const f = await start({ fail: 3 });
  f.say(SESSION);
  put("100-1.md");
  put("200-1.md");
  await until(() => f.prompts.length === 2, "both handovers");
  await settle();
  assert.deepEqual(f.prompts.map((p) => p.text).sort(), ["100-1.md", "200-1.md"]);
  assert.equal(new Set(f.tries.map((p) => `${p.text} ${p.id}`)).size, 2); // one id per file
  assert.match(fs.readFileSync(LOG, "utf8"), /server said no/);
  f.stop();
  const again = await start();
  again.say(SESSION);
  await settle();
  assert.equal(again.tries.length, 0);
});

test("a message that is always refused does not hold back later ones, and the agent is told where it is", async () => {
  const f = await start({ refuse: "bad" });
  f.say(SESSION);
  put("100-1.md", "bad");
  put("200-1.md", "good");
  await until(() => f.prompts.length === 2, "the later message and the pointer");
  await settle();
  assert.equal(f.prompts[0].text, "good");
  const [, pointer] = f.prompts;
  assert.match(pointer.text, /^bosun: /);
  assert.ok(pointer.text.includes(path.join(DONE, "100-1.md")));
  assert.equal(f.tries.filter((p) => p.text === "bad").length, 5);
  assert.equal(f.tries.length, 7); // nothing after the pointer
  assert.match(fs.readFileSync(LOG, "utf8"), /100-1\.md.*server said no/);
});

test("a handover that never answers is given up on and tried again, later ones still handed over", async () => {
  const f = await start({ hang: "stuck" });
  f.say(SESSION);
  put("100-1.md", "stuck");
  put("200-1.md", "good");
  await until(() => f.tries.filter((p) => p.text === "stuck").length >= 7, "retries");
  assert.deepEqual(f.prompts.map((p) => p.text), ["good"]); // no pointer: it may yet be admitted
  assert.equal(new Set(f.tries.filter((p) => p.text !== "good").map((p) => `${p.text} ${p.id}`)).size, 1);
});

test("a log that cannot be written does not stop the reader", async () => {
  fs.mkdirSync(LOG);
  const f = await start({ fail: 2 });
  f.say(SESSION);
  put("100-1.md");
  await until(() => f.prompts.length === 1, "the handover");
  put("200-1.md");
  await until(() => f.prompts.length === 2, "the next one");
});

test("a message claimed by a run that stopped before handing it over is handed over by the next", async () => {
  fs.writeFileSync(path.join(DONE, "100-1.md"), "left behind");
  const f = await start();
  f.say(SESSION);
  await until(() => f.prompts.length === 1, "the handover");
  assert.equal(f.prompts[0].text, "left behind");
});

test("an unloaded plugin claims nothing more, the rest of a batch included", async () => {
  const f = await start();
  const admit = f.ctx.session.prompt;
  f.ctx.session.prompt = async (input) => {
    f.stop();
    await admit(input);
  };
  put("100-1.md");
  put("200-1.md");
  f.say(SESSION);
  await until(() => f.prompts.length === 1, "the handover");
  await settle();
  assert.equal(f.tries.length, 1);
  assert.deepEqual(left(), ["200-1.md"]);
});

test("a queued message is marked seen when OpenCode hands it to the agent, not before", async () => {
  const f = await start();
  f.say(SESSION); // a turn is running: the message waits behind it
  put("100-1.md");
  await until(() => f.prompts.length === 1, "the handover");
  await settle();
  assert.ok(!fs.existsSync(marker("100-1.md")));
  const before = Date.now();
  f.reach(f.prompts[0].id); // the turn ended and the queued message starts the next
  await until(() => fs.existsSync(marker("100-1.md")), "the seen marker");
  assert.ok(fs.statSync(marker("100-1.md")).mtimeMs >= before - 1000);
  assert.deepEqual(taken(), ["100-1.md"]); // a marker is no message
});

test("the seen marker is written once, and only for this session's own messages", async () => {
  const f = await start();
  f.say(SESSION);
  put("100-1.md");
  await until(() => f.prompts.length === 1, "the handover");
  const { id } = f.prompts[0];
  f.reach(id, "ses_someone_else");
  f.reach("msg_typed_by_the_owner");
  f.reach(id.replace(/_[^_]{12}$/, "_aaaaaaaaaaaa")); // the same file in another session
  await settle();
  assert.ok(!fs.existsSync(marker("100-1.md")));
  f.reach(id);
  await until(() => fs.existsSync(marker("100-1.md")), "the seen marker");
  const first = fs.statSync(marker("100-1.md")).mtimeMs;
  await sleep(30);
  f.reach(id);
  await settle();
  assert.equal(fs.statSync(marker("100-1.md")).mtimeMs, first);
  assert.deepEqual(fs.readdirSync(DONE).filter((n) => n.endsWith(".seen")), [".100-1.md.seen"]);
});

test("a message OpenCode hands over after a reload is marked by the plugin loaded then", async () => {
  const f = await start();
  f.say(SESSION);
  put("100-1.md");
  await until(() => f.prompts.length === 1, "the handover");
  const { id } = f.prompts[0];
  f.stop();
  const again = await start();
  again.reach(id); // its first event: the queued message starts a turn
  await until(() => fs.existsSync(marker("100-1.md")), "the seen marker");
  assert.equal(again.tries.length, 0);
});

test("the pointer to a refused message marks that message seen", async () => {
  const f = await start({ refuse: "bad" });
  f.say(SESSION);
  put("100-1.md", "bad");
  await until(() => f.prompts.length === 1, "the pointer");
  f.reach(f.prompts[0].id);
  await until(() => fs.existsSync(marker("100-1.md")), "the seen marker");
});

test("an unloaded plugin marks nothing", async () => {
  const f = await start();
  f.say(SESSION);
  put("100-1.md");
  await until(() => f.prompts.length === 1, "the handover");
  f.stop();
  f.reach(f.prompts[0].id);
  await settle();
  assert.ok(!fs.existsSync(marker("100-1.md")));
});

test("a queued message taken out of OpenCode's queue is marked cancelled, not seen, and not handed over again", async () => {
  const f = await start();
  f.say(SESSION);
  put("100-1.md");
  await until(() => f.prompts.length === 1, "the handover");
  const { id } = f.prompts[0];
  f.cancel(id, "ses_someone_else");
  await settle();
  assert.ok(!fs.existsSync(path.join(DONE, ".100-1.md.cancelled")));
  f.cancel(id); // the owner removed it from the queue
  await until(() => fs.existsSync(path.join(DONE, ".100-1.md.cancelled")), "the cancelled marker");
  assert.ok(!fs.existsSync(marker("100-1.md")));
  f.reach(id); // never for a cancelled one, and too late to say it was seen
  await settle();
  assert.ok(!fs.existsSync(marker("100-1.md")));
  assert.equal(f.tries.length, 1);
});

test("a claimed message marked cancelled or seen is not handed over again, even with no handover recorded", async () => {
  for (const name of ["100-1.md", "200-1.md"]) fs.writeFileSync(path.join(DONE, name), name);
  fs.writeFileSync(path.join(DONE, ".100-1.md.cancelled"), ""); // the program stopped before it wrote .handed
  fs.writeFileSync(marker("200-1.md"), "");
  put("300-1.md");
  const f = await start();
  f.say(SESSION);
  await until(() => f.prompts.length === 1, "the handover");
  await settle();
  assert.deepEqual(f.tries.map((t) => t.text), ["300-1.md"]);
});

test("an unloaded plugin closes its subscription at once, with no event to wake it", async () => {
  const f = await start();
  f.say(SESSION);
  await settle();
  assert.equal(f.closed, 0);
  f.stop();
  await settle();
  assert.equal(f.closed, 1);
});
