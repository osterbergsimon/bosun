"""The Claude harness reads its lane's inbox (bosun-ero.22): a stdlib hook script, placed with spec.files and
wired with `--settings` hooks. The script is run here against a temp inbox, as Claude Code would run it;
claude itself never runs."""

import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import unittest.mock
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun import pipeline  # noqa: E402
from bosun.builtin import claude_inbox_hook as hook  # noqa: E402
from bosun.builtin.claude import HOOK_SCRIPT, ClaudeHarness  # noqa: E402
from bosun.builtin.headless import HeadlessOrchestrator  # noqa: E402
from bosun.model import LaneHandle, LaneRequest, Workspace  # noqa: E402
from bosun.pipeline import Ports, inbox_dir, message_header, open_lane, send_message  # noqa: E402
from bosun.state import StateStore  # noqa: E402
from test_pipeline import Log, LoggedOrchestrator, Tracker, Workspaces  # noqa: E402

TIERS = {"standard": "claude:sonnet", "deep": "claude:opus", "top": "opencode:x"}
HEADER = message_header("coordinator orchard-coord", "lane abc-1")
TEST_POLL = 0.1  # the waiter's poll in tests, shorter than the script's 0.5
# The script's main() with the argv a harness gives it, but polling every TEST_POLL and adding a byte to
# <polls>/<pid> before each sleep, so a test can wait for polls instead of for time.
WAITER = f"""import os, sys, time
script, polls = sys.argv.pop(1), sys.argv.pop(1)
sys.path.insert(0, script)
import claude_inbox_hook as hook
hook.POLL, sleep = {TEST_POLL}, time.sleep
def counted(seconds):
    with open(os.path.join(polls, str(os.getpid())), "a") as f:
        f.write(".")
    sleep(seconds)
time.sleep = counted
sys.exit(hook.main(sys.argv[1:]))
"""


def setUpModule():  # never the owner's own Claude Code settings (an enabled plugin changes the prompt)
    home = tempfile.TemporaryDirectory()
    unittest.addModuleCleanup(home.cleanup)
    patcher = unittest.mock.patch.dict(os.environ, {"CLAUDE_CONFIG_DIR": home.name})
    patcher.start()
    unittest.addModuleCleanup(patcher.stop)


def req(role="builder", tier="standard", lane="abc-1"):
    return LaneRequest("orchard", "orchard-abc.1", role, tier, lane)


def settings_of(spec):
    argv = list(spec.argv)
    return json.loads(argv[argv.index("--settings") + 1])


class LaunchTest(unittest.TestCase):
    ws = Workspace(Path("/w/abc-1"), "b", "main")

    def test_a_lane_gets_the_script_and_the_hooks(self):
        h = ClaudeHarness(TIERS)
        self.assertTrue(h.inbox(req(), self.ws))
        spec = h.launch(req(), "be good", "do it", self.ws)
        self.assertEqual(dict(spec.files), {".bosun/lanes/abc-1/claude_inbox_hook.py": HOOK_SCRIPT.read_text()})
        hooks = settings_of(spec)["hooks"]
        script, inbox = "/w/abc-1/.bosun/lanes/abc-1/claude_inbox_hook.py", "/w/abc-1/.bosun/lanes/abc-1/inbox"
        self.assertEqual(hooks["PreToolUse"][0]["matcher"], "*")
        self.assertEqual(hooks["PreToolUse"][0]["hooks"][0]["command"], f"python3 {script} mark {inbox}")
        self.assertEqual(hooks["PostToolUse"][0]["matcher"], "*")
        self.assertEqual(hooks["PostToolUse"][0]["hooks"][0]["command"],
                         f"python3 {script} drain PostToolUse {inbox}")
        self.assertEqual(hooks["UserPromptSubmit"][0]["hooks"][0]["command"],
                         f"python3 {script} drain UserPromptSubmit {inbox}")
        stop = hooks["Stop"][0]["hooks"][0]
        self.assertEqual(stop["command"], f"python3 {script} wait {inbox}")
        self.assertIs(stop["asyncRewake"], True)
        self.assertGreater(stop["timeout"], hook.WAIT_LIMIT)
        self.assertNotIn("\n", " ".join(spec.argv))  # a persona template command must fit on one line
        self.assertEqual(spec.argv[-2:], ("--append-system-prompt", "be good"))

    def test_paths_with_spaces_are_quoted(self):
        ws = Workspace(Path("/w/my lane"), "b", "main")
        cmd = settings_of(ClaudeHarness(TIERS).launch(req(), "", "x", ws))["hooks"]["Stop"][0]["hooks"][0]["command"]
        self.assertIn("'/w/my lane/.bosun/lanes/abc-1/claude_inbox_hook.py'", cmd)

    def test_no_inbox_where_no_files_are_placed(self):
        h = ClaudeHarness(TIERS)
        for request, ws in ((req(), Workspace(Path("/r"), "", "main", mode="none")),  # the main checkout
                            (req(role="coordinator", lane="orchard-coord"), Workspace(Path("/r"), "main", "main"))):
            self.assertFalse(h.inbox(request, ws))
            spec = h.launch(request, "", "x", ws)
            self.assertEqual(dict(spec.files), {})
            self.assertNotIn("--settings", spec.argv)
        self.assertFalse(h.inbox(req(tier="top"), self.ws))  # not a claude tier

    def test_no_inbox_without_python3_here(self):
        h = ClaudeHarness(TIERS)
        with mock.patch("shutil.which", return_value=None):
            self.assertFalse(h.inbox(req(), self.ws))
            self.assertNotIn("--settings", h.launch(req(), "", "x", self.ws).argv)
            # On another machine it is not looked for (docs/architecture.md).
            self.assertTrue(h.inbox(req(), Workspace(Path("/w/abc-1"), "b", "main", machine="box1")))

    def test_the_hook_header_is_bosuns(self):
        self.assertEqual(hook.HEADER_PREFIX, pipeline.HEADER_PREFIX)
        self.assertTrue(HEADER.startswith(hook.HEADER_PREFIX))


class OpenTest(unittest.TestCase):
    def test_open_places_the_script_and_records_an_inbox_lane(self):
        tmp = Path(tempfile.mkdtemp(prefix="bosun-claude-open-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        log, state = Log(), StateStore(tmp / "state")
        ports = Ports(tracker=Tracker(log), workspace=Workspaces(log, path=tmp / "ws"),
                      harness=ClaudeHarness(TIERS), orchestrator=LoggedOrchestrator(log))
        result = open_lane(req(), ports, state, lambda role: "persona")
        self.assertTrue(result.ok, result.reason)
        self.assertEqual(state.read_lane("orchard", "abc-1").delivery, "inbox")
        placed = tmp / "ws" / ".bosun" / "lanes" / "abc-1" / "claude_inbox_hook.py"
        self.assertEqual(placed.read_text(), HOOK_SCRIPT.read_text())
        self.assertTrue((inbox_dir(tmp / "ws", "abc-1") / "delivered").is_dir())


class HookCase(unittest.TestCase):
    """Runs the script as Claude Code does: a separate python3 process, JSON on stdin."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-claude-hook-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.inbox = self.tmp / "inbox"
        (self.inbox / "delivered").mkdir(parents=True)
        self.n = 0
        self.procs = []
        self.addCleanup(self.stop_procs)

    def stop_procs(self):
        for p in self.procs:  # only the waiters this test started, by their own handle
            if p.poll() is None:
                p.kill()
            p.wait()
            for f in (p.stdout, p.stderr):
                if f:
                    f.close()

    def write(self, text, raw=None):
        self.n += 1
        name = f"{1000 + self.n}-1.md"
        tmp = self.inbox / f".{name}.tmp"
        tmp.write_bytes(raw if raw is not None else f"{HEADER}\n\n{text}\n".encode())
        os.rename(tmp, self.inbox / name)  # in place by rename, as bosun writes
        return name

    def drain(self, event="PostToolUse", stdin='{"hook_event_name": "x", "session_id": "s1"}'):
        res = subprocess.run([sys.executable, str(HOOK_SCRIPT), "drain", event, str(self.inbox)],
                             input=stdin, capture_output=True, text=True, timeout=30)
        self.assertEqual(res.returncode, 0, res.stderr)
        if not res.stdout:
            return None
        out = json.loads(res.stdout)["hookSpecificOutput"]
        self.assertEqual(out["hookEventName"], event)
        return out["additionalContext"]

    def mark(self, stdin='{"hook_event_name": "PreToolUse", "session_id": "s1"}'):
        res = subprocess.run([sys.executable, str(HOOK_SCRIPT), "mark", str(self.inbox)],
                             input=stdin, capture_output=True, text=True, timeout=30)
        self.assertEqual((res.returncode, res.stdout), (0, ""), res.stderr)

    def waiter(self, *limit, stdin=None):
        p = subprocess.Popen([sys.executable, "-c", WAITER, str(HOOK_SCRIPT.parent), str(self.tmp),
                              "wait", str(self.inbox), *limit],
                             stdin=subprocess.DEVNULL if stdin is None else subprocess.PIPE,
                             stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(p)
        if stdin is not None:
            p.stdin.write(stdin)
            p.stdin.close()
        return p

    def until(self, cond, timeout=10.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if cond():
                return True
            time.sleep(0.05)
        return False

    def polled(self, p):
        """`p` went round its wait loop again, at least once in full, and so saw all that was there before."""
        count = self.tmp / str(p.pid)
        size = lambda: count.stat().st_size if count.exists() else 0
        end = size() + 2  # one byte per sleep: two more are a full pass in between
        self.assertTrue(self.until(lambda: size() >= end), "the waiter stopped polling")

    def armed(self):
        """Some process holds the waiter lock."""
        import fcntl
        try:
            with open(self.inbox / hook.LOCK, "a") as f:
                fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except FileNotFoundError:
            return False
        except OSError:
            return True
        return False

    def left(self):
        return sorted(p.name for p in self.inbox.iterdir() if p.is_file() and not p.name.startswith("."))

    def delivered(self):
        return sorted(p.name for p in (self.inbox / "delivered").iterdir())


class DrainTest(HookCase):
    def test_each_drain_hands_over_what_waits_once(self):
        a, b = self.write("codeword PELICAN"), self.write("codeword HERON")
        text = self.drain("PostToolUse")
        self.assertIn("PELICAN", text)
        self.assertIn("HERON", text)
        self.assertLess(text.index("PELICAN"), text.index("HERON"))  # sending order
        self.assertTrue(text.startswith(HEADER))
        self.assertIn(str(self.inbox / "delivered" / a), text)
        self.assertEqual((self.left(), self.delivered()), ([], [a, b]))
        self.assertIsNone(self.drain("PostToolUse"))  # nothing twice
        c = self.write("codeword OSPREY")
        self.assertIn("OSPREY", self.drain("UserPromptSubmit"))
        self.assertEqual(self.delivered(), [a, b, c])
        self.assertTrue((self.inbox / hook.BUSY).exists())  # a turn runs

    def test_claim_before_read(self):
        """A message the reader cannot rename into delivered/ is not handed over: bosun may take it back."""
        name = self.write("codeword WREN")
        shutil.rmtree(self.inbox / "delivered")
        self.assertIsNone(self.drain())
        self.assertEqual(self.left(), [name])

    def test_concurrent_drains_hand_each_message_once(self):
        names = [self.write(f"codeword M{i:03d}") for i in range(60)]
        outs, lock = [], threading.Lock()

        def run():
            text = self.drain()
            with lock:
                outs.append(text or "")

        threads = [threading.Thread(target=run) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        joined = "\n".join(outs)
        for i in range(60):
            self.assertEqual(joined.count(f"codeword M{i:03d}\n"), 1, f"M{i:03d}")
        self.assertEqual((self.left(), self.delivered()), ([], names))

    def test_a_malformed_file_is_skipped_and_kept(self):
        bad1 = self.write("", raw=b"not a bosun message\n")
        bad2 = self.write("", raw=b"\xff\xfe" + HEADER.encode())
        good = self.write("codeword KITE")
        text = self.drain()
        self.assertIn("KITE", text)
        self.assertNotIn("not a bosun message", text)
        self.assertEqual((self.left(), self.delivered()), ([bad1, bad2], [good]))
        self.assertIsNone(self.drain())
        self.assertEqual(self.left(), [bad1, bad2])

    def test_a_subagents_tool_call_hands_nothing_over(self):
        """The message is the lane agent's: a subagent's PostToolUse leaves it for the agent's next step."""
        name = self.write("codeword PLOVER")
        sub = '{"hook_event_name": "PostToolUse", "agent_id": "a1", "agent_type": "Explore", "tool_name": "Grep"}'
        self.mark()  # the lane agent's Agent call starts the subagent, inside its turn
        self.assertIsNone(self.drain(stdin=sub))
        self.assertEqual((self.left(), self.delivered()), ([name], []))
        self.assertTrue(hook.busy(self.inbox))  # the turn still runs
        self.assertIn("PLOVER", self.drain())  # the lane agent's own next step
        self.assertEqual(self.delivered(), [name])

    def test_a_handover_that_cannot_be_written_gives_the_messages_back(self):
        a, b = self.write("codeword ONE"), self.write("codeword TWO")

        def broken(text):
            raise BrokenPipeError("session gone")

        self.assertFalse(hook.hand_over(self.inbox, broken))
        self.assertEqual((self.left(), self.delivered()), ([a, b], []))
        got = []
        self.assertTrue(hook.hand_over(self.inbox, got.append))
        self.assertLess(got[0].index("ONE"), got[0].index("TWO"))  # the order held

    def test_hidden_files_are_not_messages(self):
        (self.inbox / ".x.md.tmp").write_text(f"{HEADER}\n\nhalf")
        self.assertIsNone(self.drain())
        self.assertTrue((self.inbox / ".x.md.tmp").exists())

    def test_a_large_inbox_is_handed_over_in_parts(self):
        names = [self.write("x" * 4000) for _ in range(4)]
        first = self.drain()
        self.assertLess(len(first), 10000)
        self.assertEqual(len(self.delivered()), 2)  # a third would pass the budget: it waits for the next hook
        self.assertEqual(len(self.drain()), len(first))
        self.assertEqual(self.delivered(), names)
        big = self.write("y" * 12000)
        self.assertIn("y" * 12000, self.drain())  # one message is always handed over, whatever its size
        self.assertEqual(self.left(), [])
        self.assertIn(big, self.delivered())

    def test_no_inbox_no_output(self):
        shutil.rmtree(self.inbox)
        self.assertIsNone(self.drain())

    def test_a_bad_call_neither_blocks_nor_wakes(self):
        res = subprocess.run([sys.executable, str(HOOK_SCRIPT), "frobnicate"], input="", capture_output=True,
                             text=True, timeout=30)
        self.assertEqual((res.returncode, res.stdout), (0, ""))


class WaitTest(HookCase):
    def one_poll(self, **kw):
        """Run the waiter here for one look at the inbox: at its sleep a newer Stop's waiter takes over."""
        newer = lambda _: (self.inbox / hook.WAITER).write_text("newer")
        with mock.patch.object(hook.time, "sleep", newer):
            return hook.wait(self.inbox, **kw)

    def test_the_waiter_wakes_the_session_with_the_message(self):
        (self.inbox / hook.BUSY).touch()  # the turn that just ended
        w = self.waiter()
        self.assertTrue(self.until(self.armed))
        self.assertFalse((self.inbox / hook.BUSY).exists())  # Stop: idle now
        name = self.write("codeword HERON")
        self.assertEqual(w.wait(timeout=10), 2)
        err = w.stderr.read()
        self.assertTrue(err.startswith(HEADER))
        self.assertIn("codeword HERON", err)
        self.assertEqual((self.left(), self.delivered()), ([], [name]))
        self.assertTrue((self.inbox / hook.BUSY).exists())  # the wake starts a turn

    def test_a_message_already_waiting_wakes_at_once(self):
        name = self.write("codeword OSPREY")
        # the script run as the harness wires it: `wait <inbox>`, nothing else
        w = subprocess.Popen([sys.executable, str(HOOK_SCRIPT), "wait", str(self.inbox)],
                             stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        self.procs.append(w)
        self.assertEqual(w.wait(timeout=10), 2)
        self.assertIn("OSPREY", w.stderr.read())
        self.assertEqual(self.delivered(), [name])

    def test_the_newest_stop_takes_over_and_one_waiter_stays(self):
        first = self.waiter()
        self.assertTrue(self.until(self.armed))
        second = self.waiter()
        self.assertEqual(first.wait(timeout=10), 0)  # the older one leaves for the newer
        self.assertEqual(first.stderr.read(), "")
        self.assertTrue(self.until(self.armed))
        self.assertIsNone(second.poll())
        third, fourth = self.waiter(), self.waiter()  # Stops close together: still one waits
        self.assertEqual(second.wait(timeout=10), 0)
        self.assertTrue(self.until(lambda: third.poll() is not None or fourth.poll() is not None))
        self.polled(fourth if third.poll() is not None else third)
        self.assertEqual(sorted(p.poll() is None for p in (third, fourth)), [False, True])
        name = self.write("codeword WREN")
        woke = [p for p in (third, fourth) if p.poll() is None][0]
        self.assertEqual(woke.wait(timeout=10), 2)
        self.assertIn("WREN", woke.stderr.read())
        self.assertEqual(self.delivered(), [name])

    def test_a_later_stop_re_arms_a_full_wait(self):
        """M1: waiter A is armed; a later turn ends while A still waits; A's own time runs out; a message
        that arrives after that still wakes the session."""
        a = self.waiter("1.5")
        self.assertTrue(self.until(self.armed))
        b = self.waiter()  # the later Stop
        self.assertEqual(a.wait(timeout=10), 0)
        time.sleep(2.5)  # past A's limit
        self.assertIsNone(b.poll())
        name = self.write("codeword AUK")
        self.assertEqual(b.wait(timeout=10), 2)
        self.assertIn("AUK", b.stderr.read())
        self.assertEqual(self.delivered(), [name])

    def test_mid_turn_the_waiter_leaves_the_message_to_the_next_step(self):
        w = self.waiter()
        self.assertTrue(self.until(self.armed))
        self.assertIsNone(self.drain("UserPromptSubmit"))  # the owner starts a turn
        name = self.write("codeword KITE")
        self.polled(w)
        self.assertIsNone(w.poll())
        self.assertEqual(self.left(), [name])  # not claimed while busy
        self.assertIn("KITE", self.drain("PostToolUse"))  # the next tool step takes it
        self.assertEqual(self.delivered(), [name])
        self.assertIsNone(w.poll())

    def test_the_waiter_and_a_drain_race_for_one_message(self):
        for i in range(12):
            (self.inbox / hook.BUSY).unlink(missing_ok=True)  # idle, as after Stop
            w = self.waiter()
            self.assertTrue(self.until(self.armed))
            self.write(f"codeword R{i}")
            time.sleep(TEST_POLL * (i % 4) / 3)  # sometimes the waiter's turn first, sometimes the drain's
            text = self.drain() or ""
            if text:  # the drain won and a turn runs: the waiter stays armed, claiming nothing
                self.polled(w)
                w.kill()
            err = w.communicate(timeout=10)[1]
            self.assertEqual((text + err).count(f"codeword R{i}\n"), 1, (text, err))
        self.assertEqual(self.left(), [])
        self.assertEqual(len(self.delivered()), 12)

    def test_a_turn_that_ended_without_stop_goes_stale(self):
        """M2: Esc or an API error ends a turn without Stop; `.busy` must not hold the waiter off forever."""
        w = self.waiter()
        self.assertTrue(self.until(self.armed))
        self.assertIsNone(self.drain("UserPromptSubmit"))  # a turn starts, then ends with no Stop
        flag = self.inbox / hook.BUSY
        old = time.time() - hook.BUSY_STALE - 1
        os.utime(flag, (old, old))
        name = self.write("codeword SKUA")
        self.assertEqual(w.wait(timeout=10), 2)
        self.assertIn("SKUA", w.stderr.read())
        self.assertEqual(self.delivered(), [name])

    def test_a_running_tool_keeps_the_turn_busy_longer(self):
        flag = self.inbox / hook.BUSY
        hook.mark(self.inbox)
        now = flag.stat().st_mtime
        self.assertTrue(hook.busy(self.inbox, now + hook.BUSY_STALE + 60))  # a long test run
        self.assertFalse(hook.busy(self.inbox, now + hook.TOOL_STALE + 1))
        flag.write_text("PostToolUse")
        now = flag.stat().st_mtime
        self.assertTrue(hook.busy(self.inbox, now + 1))
        self.assertFalse(hook.busy(self.inbox, now + hook.BUSY_STALE + 1))
        hook.set_busy(self.inbox, None)
        self.assertFalse(hook.busy(self.inbox))

    def test_a_wake_that_cannot_be_written_gives_the_message_back(self):
        name = self.write("codeword GANNET")
        tried = []

        class Gone:
            def write(self, text):
                tried.append(text)
                raise BrokenPipeError("session gone")

            def flush(self):
                pass

        self.assertEqual(self.one_poll(err=Gone()), 0)
        self.assertEqual((len(tried), self.left(), self.delivered()), (1, [name], []))

    def test_a_malformed_file_does_not_wake(self):
        bad = self.write("", raw=b"garbage")
        self.assertEqual(self.one_poll(), 0)
        self.assertEqual(self.left(), [bad])

    def test_the_waiter_leaves_when_the_inbox_goes(self):
        w = self.waiter()
        self.assertTrue(self.until(self.armed))
        shutil.rmtree(self.inbox)
        self.assertEqual(w.wait(timeout=10), 0)

    def test_send_message_sees_the_waiter_take_it(self):
        """The core's inbox route against the real reader: taken, so never typed."""
        w = self.waiter()
        self.assertTrue(self.until(self.armed))
        orch = HeadlessOrchestrator()
        handle = LaneHandle("abc-1", "headless:abc-1")
        result = send_message(orch, handle, "codeword EGRET", delivery="inbox", inbox=self.inbox, header=HEADER,
                              timeout=10)
        self.assertEqual(result.route, "inbox")
        self.assertEqual(w.wait(timeout=10), 2)
        self.assertIn("codeword EGRET", w.stderr.read())
        self.assertEqual(len(self.delivered()), 1)



# Hook input as an agent-team lead and its in-process teammates give it (docs/research/agent-teams.md,
# Claude Code 2.1.349): `agent_id` is the only teammate marker on tool events, and `agent_type` is the
# teammate's name; Stop never fires for a teammate; the lead's Stop lists running teammates in
# `background_tasks`; a teammate's report reaches the lead as a UserPromptSubmit with an agent-message.
TEAMMATE = {"session_id": "s1", "transcript_path": "/p/s1.jsonl", "cwd": "/w/abc-1", "permission_mode": "auto",
            "agent_id": "aalpha-0123456789abcdef", "agent_type": "alpha", "model": "claude-sonnet-5-5"}


def teammate(event, **more):
    return json.dumps({**TEAMMATE, "hook_event_name": event, **more})


TEAMMATE_PRE = teammate("PreToolUse", tool_name="Bash", tool_input={"command": "pwd > alpha.txt"})
TEAMMATE_POST = teammate("PostToolUse", tool_name="Bash", tool_input={"command": "pwd > alpha.txt"})
LEAD_STOP = json.dumps({"session_id": "s1", "transcript_path": "/p/s1.jsonl", "cwd": "/w/abc-1",
                        "hook_event_name": "Stop", "stop_hook_active": False,
                        "background_tasks": [{"id": "t1", "type": "teammate", "status": "running",
                                              "description": "alpha writes pwd"}]})
AGENT_MESSAGE = json.dumps({"session_id": "s1", "hook_event_name": "UserPromptSubmit",
                            "prompt": '<agent-message from="alpha">\nwrote alpha.txt\n</agent-message>'})


class TeamTest(HookCase):
    """bosun-qcf.3: with teammates running, a lane send reaches the lead, through the inbox."""

    def test_a_teammates_tool_calls_never_claim_or_mark_the_idle_lead_busy(self):
        name = self.write("codeword TERN")
        self.mark(TEAMMATE_PRE)
        self.assertIsNone(self.drain(stdin=TEAMMATE_POST))
        self.assertEqual((self.left(), self.delivered()), ([name], []))
        self.assertFalse((self.inbox / hook.BUSY).exists())  # the lead stays idle

    def test_after_esc_teammates_keep_the_leads_turn_busy(self):
        """The trade-off, pinned: the lead's turn ended without Stop (Esc) and left `.busy`; teammates at work
        keep it busy (they look like subagents), so the message waits, to be typed by bosun."""
        hook.set_busy(self.inbox, "PostToolUse")
        old = time.time() - hook.BUSY_STALE - 1
        os.utime(self.inbox / hook.BUSY, (old, old))
        name = self.write("codeword EIDER")
        self.mark(TEAMMATE_PRE)
        self.assertIsNone(self.drain(stdin=TEAMMATE_POST))
        self.assertTrue(hook.busy(self.inbox))
        self.assertEqual(self.left(), [name])

    def test_a_subagent_keeps_its_callers_turn_busy(self):
        """An ordinary lane as before: a subagent's calls run inside the lane agent's turn and keep it busy."""
        sub_pre = teammate("PreToolUse", agent_id="a1", agent_type="Explore", tool_name="Grep")
        self.mark()  # the lane agent's Agent call
        flag = self.inbox / hook.BUSY
        old = time.time() - 60
        os.utime(flag, (old, old))
        self.mark(sub_pre)
        self.assertGreater(flag.stat().st_mtime, old + 30)
        self.assertEqual(flag.read_text(), "PreToolUse")
        self.assertIsNone(self.drain(stdin=teammate("PostToolUse", agent_id="a1", agent_type="Explore")))
        self.assertEqual(flag.read_text(), "PostToolUse")
        self.assertTrue(hook.busy(self.inbox))

    def test_a_subagent_revives_its_callers_stale_turn(self):
        """M1: a subagent that thinks past BUSY_STALE between tool calls still keeps the turn busy, so the last
        Stop's waiter, alive through this turn, does not claim and wake mid-turn."""
        w = self.waiter()
        self.assertTrue(self.until(self.armed))
        self.mark()  # the lane agent's Agent call
        self.assertIsNone(self.drain(stdin=teammate("PostToolUse", agent_id="a1", agent_type="Explore")))
        old = time.time() - hook.BUSY_STALE - 1  # a long think before its next call
        os.utime(self.inbox / hook.BUSY, (old, old))
        self.mark(teammate("PreToolUse", agent_id="a1", agent_type="Explore", tool_name="Bash"))
        self.assertTrue(hook.busy(self.inbox))
        name = self.write("codeword SCOTER")
        self.polled(w)
        self.assertIsNone(w.poll())  # no wake mid-turn
        self.assertEqual(self.left(), [name])
        self.assertIn("SCOTER", self.drain())  # the lane agent's next step

    def test_a_teammate_stop_neither_arms_nor_replaces_nor_wakes(self):
        lead = self.waiter(stdin=LEAD_STOP)
        self.assertTrue(self.until(self.armed))
        owner = (self.inbox / hook.WAITER).read_text()
        hook.set_busy(self.inbox, "UserPromptSubmit")  # a lead turn runs
        mate = self.waiter(stdin=teammate("Stop"))
        self.assertEqual(mate.wait(timeout=10), 0)
        self.assertEqual(mate.stderr.read(), "")
        self.assertEqual((self.inbox / hook.WAITER).read_text(), owner)  # the lead's waiter still waits
        self.assertEqual((self.inbox / hook.BUSY).read_text(), "UserPromptSubmit")  # untouched
        hook.set_busy(self.inbox, None)
        name = self.write("codeword PETREL")
        self.assertEqual(lead.wait(timeout=10), 2)
        self.assertIn("PETREL", lead.stderr.read())
        self.assertEqual(self.delivered(), [name])

    def test_the_lead_stop_with_running_teammates_still_wakes_the_lead(self):
        """The lead's turn ended while teammates run: it is idle, so a message wakes it, not a teammate."""
        hook.set_busy(self.inbox, "PostToolUse")  # the lead's turn that spawned the team
        w = self.waiter(stdin=LEAD_STOP)
        self.assertTrue(self.until(self.armed))
        self.assertFalse((self.inbox / hook.BUSY).exists())
        self.mark(TEAMMATE_PRE)  # teammates work on while the lead is idle
        self.assertIsNone(self.drain(stdin=TEAMMATE_POST))
        name = self.write("codeword FULMAR")
        for _ in range(3):
            self.mark(TEAMMATE_PRE)
            self.assertIsNone(self.drain(stdin=TEAMMATE_POST))
        self.assertEqual(w.wait(timeout=10), 2)
        self.assertIn("FULMAR", w.stderr.read())
        self.assertEqual(self.delivered(), [name])

    def test_a_teammates_report_is_a_lead_turn(self):
        """A teammate's message wakes the lead with no agent_id: the lead's turn, so it gets what waits."""
        name = self.write("codeword SHAG")
        self.assertIn("SHAG", self.drain("UserPromptSubmit", stdin=AGENT_MESSAGE))
        self.assertEqual(self.delivered(), [name])
        self.assertEqual((self.inbox / hook.BUSY).read_text(), "UserPromptSubmit")


if __name__ == "__main__":
    unittest.main()
