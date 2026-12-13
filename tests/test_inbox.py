"""Lane messages without typing (bosun-ero.20): a lane whose harness reads its inbox gets `lane send` as one
file in `.bosun/lanes/<lane>/inbox/`, typed through `Orchestrator.send` only when it is not taken in time.
The reader is played by the test: it claims a file by renaming it into `inbox/delivered/`."""

import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
sys.path.insert(0, str(TESTS.parent / "src"))
sys.path.insert(0, str(TESTS))

from bosun.builtin.headless import HeadlessOrchestrator  # noqa: E402
from bosun.config import SEND_TIMEOUT, ConfigError, load_config  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import CommandResult, LaneHandle, LaneRequest  # noqa: E402
from bosun import pipeline  # noqa: E402
from bosun.pipeline import Ports, inbox_dir, message_header, open_lane, send_message  # noqa: E402
from bosun.state import LaneRecord, StateStore, record_from_dict, record_to_dict  # noqa: E402
from test_cli import CliCase, git  # noqa: E402  (first: it puts tests/clifake on sys.path)
import bosun_clifake  # noqa: E402
from test_pipeline import Harness, Log, LoggedOrchestrator, Tracker, Workspaces  # noqa: E402
from test_remote_lane import FakeMachine  # noqa: E402

HEADER = "bosun: message from coordinator orchard-coord to lane abc-1"


def take(inbox: Path) -> list[Path]:
    """The reader: claim every message by rename into delivered/, as a harness's reader does."""
    out = []
    for f in sorted(inbox.glob("*.md")):
        (inbox / "delivered").mkdir(parents=True, exist_ok=True)
        dest = inbox / "delivered" / f.name
        os.rename(f, dest)
        out.append(dest)
    return out


class Clock:
    """A fake monotonic clock whose sleep advances it and may run the reader."""

    def __init__(self, on_sleep=None):
        self.now, self.slept, self.on_sleep = 0.0, [], on_sleep

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds
        if self.on_sleep:
            self.on_sleep()


class InboxHarness(Harness):
    def inbox(self, request, workspace):
        return True


class SendMessageTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-inbox-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.inbox = inbox_dir(self.tmp / "ws", "abc-1")
        self.orch = HeadlessOrchestrator()
        self.handle = self.orch.spawn(pipeline.LaunchSpec(("agent",), self.tmp, "abc-1"))

    def send(self, text="use the fast parser", delivery="inbox", timeout=5.0, clock=None, **kw):
        clock = clock or Clock()
        return send_message(self.orch, self.handle, text, delivery=delivery, inbox=self.inbox, header=HEADER,
                            timeout=timeout, clock=clock, sleep=clock.sleep, **kw)

    def test_a_message_taken_in_time_is_never_typed(self):
        delivered = []
        clock = Clock(on_sleep=lambda: delivered.extend(take(self.inbox)))
        result = self.send(clock=clock)
        self.assertEqual(result.route, "inbox")
        self.assertEqual(self.orch.sent(self.handle), [])
        (msg,) = delivered
        self.assertEqual(msg.read_text(), f"{HEADER}\n\nuse the fast parser\n")
        self.assertEqual(result.path, str(self.inbox / msg.name))
        self.assertEqual(list(self.inbox.glob("*.md")), [])
        self.assertLess(clock.now, 5.0)  # it returned as soon as the file was taken

    def test_a_message_not_taken_is_typed_exactly_once_and_taken_back(self):
        clock = Clock()
        lines = []
        result = self.send(clock=clock, notify=lines.append)
        self.assertEqual(result.route, "typed")
        self.assertIn("not taken from the inbox within 5s", result.reason)
        self.assertEqual(self.orch.sent(self.handle), ["use the fast parser"])
        self.assertEqual(take(self.inbox), [])  # taken back: a late reader can never give it twice
        self.assertGreaterEqual(clock.now, 5.0)
        self.assertEqual(len(lines), 1)
        self.assertIn("waiting up to 5s for abc-1", lines[0])

    def test_a_reader_that_takes_it_as_time_runs_out_wins(self):
        def unlink_lost(path, *a, **kw):
            take(self.inbox)  # the reader's rename lands just before bosun's unlink
            raise FileNotFoundError(path)

        with mock.patch.object(Path, "unlink", unlink_lost):
            result = self.send(timeout=0)
        self.assertEqual(result.route, "inbox")
        self.assertEqual(self.orch.sent(self.handle), [])

    def test_a_terminal_lane_is_typed_as_before(self):
        result = self.send(delivery="terminal")
        self.assertEqual(result.route, "terminal")
        self.assertEqual(self.orch.sent(self.handle), ["use the fast parser"])
        self.assertFalse(self.inbox.exists())

    def test_the_file_appears_whole_by_rename(self):
        seen = []
        real = os.replace

        def replace(src, dst):
            seen.append((Path(src).name, sorted(p.name for p in self.inbox.glob("*.md"))))
            return real(src, dst)

        with mock.patch("os.replace", replace):
            self.send(timeout=0)
        ((tmp, visible),) = seen
        self.assertTrue(tmp.startswith(".") and tmp.endswith(".tmp"), tmp)  # hidden while being written
        self.assertEqual(visible, [])  # no message file until the rename

    def test_an_inbox_that_cannot_be_written_is_typed(self):
        self.inbox.parent.mkdir(parents=True)
        self.inbox.write_text("a file where the folder should be")
        result = self.send()
        self.assertEqual((result.route, result.path), ("typed", None))
        self.assertIn("inbox could not be written", result.reason)
        self.assertEqual(self.orch.sent(self.handle), ["use the fast parser"])


class RemoteSendTest(unittest.TestCase):
    """A lane on another machine: the message goes there through write_file and run_command (mv)."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-inbox-remote-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.box1 = FakeMachine(self.tmp / "box1" / "home")
        self.writes = []
        self.orch = HeadlessOrchestrator()
        self.orch.machine_runner = self.box1.run_command
        self.orch.read_file = self.box1.read_file
        self.orch.write_file = lambda m, p, t: (self.writes.append((m, p, t)), self.box1.write_file(m, p, t))
        self.handle = self.orch.spawn(pipeline.LaunchSpec(("agent",), self.tmp, "abc-1", machine="box1"))
        self.inbox = inbox_dir(self.box1.home / "wt", "abc-1")

    def send(self, clock):
        return send_message(self.orch, self.handle, "fix round", delivery="inbox", inbox=self.inbox,
                            machine="box1", header=HEADER, timeout=10, clock=clock, sleep=clock.sleep)

    def test_written_there_through_write_file_and_taken_there(self):
        clock = Clock(on_sleep=lambda: take(self.inbox))
        result = self.send(clock)
        self.assertEqual(result.route, "inbox")
        self.assertTrue(result.path.startswith("box1:"))
        ((machine, path, text),) = self.writes
        self.assertEqual(machine, "box1")
        self.assertTrue(Path(path).name.startswith(".") and path.endswith(".tmp"), path)  # then mv into place
        self.assertEqual(text, f"{HEADER}\n\nfix round\n")
        self.assertIn("mv", [c[0] for c in self.box1.commands])
        self.assertEqual(self.orch.sent(self.handle), [])
        (msg,) = (self.inbox / "delivered").glob("*.md")
        self.assertEqual(msg.read_text(), text)

    def test_not_taken_there_is_taken_back_and_typed_once(self):
        result = self.send(Clock())
        self.assertEqual(result.route, "typed")
        self.assertEqual(self.orch.sent(self.handle), ["fix round"])
        self.assertEqual(list(self.inbox.glob("*")), [])  # neither the message nor its temp file is left


class OpenRecordsDeliveryTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="bosun-inbox-open-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.state = StateStore(self.tmp / "state")

    def open(self, harness):
        log = Log()
        ports = Ports(tracker=Tracker(log), workspace=Workspaces(log, path=self.tmp / "ws"), harness=harness,
                      orchestrator=LoggedOrchestrator(log))
        request = LaneRequest("orchard", "orchard-abc.1", "builder", "standard", "abc-1")
        result = open_lane(request, ports, self.state, lambda role: "persona")
        self.assertTrue(result.ok, result.reason)
        return self.state.read_lane("orchard", "abc-1")

    def test_a_harness_that_reads_the_inbox_makes_an_inbox_lane(self):
        self.assertEqual(self.open(InboxHarness()).delivery, "inbox")
        self.assertTrue((inbox_dir(self.tmp / "ws", "abc-1") / "delivered").is_dir())

    def test_a_harness_without_it_makes_a_terminal_lane(self):
        self.assertEqual(self.open(Harness()).delivery, "terminal")
        self.assertFalse(inbox_dir(self.tmp / "ws", "abc-1").exists())

    def test_a_record_from_before_the_field_is_terminal(self):
        rec = self.open(InboxHarness())
        data = record_to_dict(rec)
        self.assertEqual(data["delivery"], "inbox")
        del data["delivery"]
        self.assertEqual(record_from_dict(data).delivery, "terminal")
        with self.assertRaises(ValueError):
            LaneRecord(rec.request, delivery="carrier-pigeon")


class InboxCli(CliCase):
    """`bosun lane send` and `bosun coordinator send` to lanes whose harness reads the inbox."""

    def setUp(self):
        super().setUp()
        self.ok("project", "init", "--key", "ORC", "--tiers", "deep=inboxagent:big")
        git("add", ".", cwd=self.repo)
        git("commit", "-q", "-m", "bosun", cwd=self.repo)
        self.ws = self.tmp / "data/bosun/worktrees/orchard/abc-1"

    def reader(self, inbox: Path):
        """A reader in the background that takes messages until the test ends."""
        stop, got = threading.Event(), []

        def loop():
            while not stop.is_set():
                if inbox.is_dir():
                    got.extend(p.read_text() for p in take(inbox))
                time.sleep(0.02)

        t = threading.Thread(target=loop, daemon=True)
        t.start()
        self.addCleanup(t.join)
        self.addCleanup(stop.set)
        return got

    def test_lane_send_to_an_inbox_lane_writes_the_message_and_does_not_type(self):
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep")
        self.assertTrue((self.ws / ".bosun/lanes/abc-1/inbox/delivered").is_dir())
        got = self.reader(self.ws / ".bosun/lanes/abc-1/inbox")
        rc, out, err = self.run_cli("lane", "send", "abc-1", "use the fast parser", "--timeout", "10")
        self.assertEqual(rc, 0, err)
        self.assertTrue(out.startswith("sent to abc-1 through its inbox"), out)
        self.assertIn("waiting up to 10s for abc-1", err)
        self.assertEqual(got, ["bosun: message from the owner to lane abc-1\n\nuse the fast parser\n"])
        handle = bosun_clifake.ORCH.list()[0].handle
        self.assertEqual(bosun_clifake.ORCH.sent(handle), [])
        self.assertIn("sent", StateStore().read_lane("orchard", "abc-1").times)

    def test_the_header_names_the_coordinator_when_it_sends(self):
        self.ok("coordinator", "start", "orchard", "--tier", "deep")
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep")
        got = self.reader(self.ws / ".bosun/lanes/abc-1/inbox")
        with mock.patch.dict(os.environ, {"BOSUN_LANE": "orchard-coord"}):
            self.ok("lane", "send", "abc-1", "fix round", "--timeout", "10")
        self.assertEqual(got[0].splitlines()[0], "bosun: message from coordinator orchard-coord to lane abc-1")

    def test_not_taken_in_time_it_is_typed_and_says_so(self):
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep")
        rc, out, err = self.run_cli("lane", "send", "abc-1", "carry on", "--timeout", "0")
        self.assertEqual(rc, 0, err)
        self.assertEqual(out.strip(), "sent to abc-1 by typing: it was not taken from the inbox within 0s")
        handle = bosun_clifake.ORCH.list()[0].handle
        self.assertEqual(bosun_clifake.ORCH.sent(handle), ["carry on"])
        self.assertEqual(list((self.ws / ".bosun/lanes/abc-1/inbox").glob("*.md")), [])

    def test_the_machine_config_sets_the_timeout(self):
        cfg = self.tmp / "config" / "bosun" / "config.toml"
        cfg.write_text("send_timeout = 0\n" + cfg.read_text())
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder", "--tier", "deep")
        rc, out, err = self.run_cli("lane", "send", "abc-1", "carry on")
        self.assertIn("within 0s", out)
        self.assertIn("waiting up to 0s", err)

    def test_a_terminal_lane_is_typed_as_before(self):
        self.ok("lane", "open", "orchard-abc.1", "--role", "builder")  # standard: claude, no inbox here
        self.assertEqual(StateStore().read_lane("orchard", "abc-1").delivery, "terminal")
        rc, out, err = self.run_cli("lane", "send", "abc-1", "carry on")
        self.assertEqual((rc, out, err), (0, "sent to abc-1\n", ""))
        handle = bosun_clifake.ORCH.list()[0].handle
        self.assertEqual(bosun_clifake.ORCH.sent(handle), ["carry on"])
        self.assertFalse((self.ws / ".bosun/lanes/abc-1/inbox").exists())

    def test_coordinator_send_to_an_inbox_coordinator(self):
        self.ok("coordinator", "start", "orchard", "--tier", "deep")
        inbox = self.repo / ".bosun/lanes/orchard-coord/inbox"
        self.assertTrue((inbox / "delivered").is_dir())
        self.assertEqual(StateStore().get_coordinator("orchard")["delivery"], "inbox")
        got = self.reader(inbox)
        out = self.ok("coordinator", "send", "orchard", "hello", "--timeout", "10")
        self.assertTrue(out.startswith("sent to orchard-coord through its inbox"), out)
        self.assertEqual(got, ["bosun: message from the owner to coordinator orchard-coord\n\nhello\n"])
        handle = bosun_clifake.ORCH.list()[0].handle
        self.assertEqual(bosun_clifake.ORCH.sent(handle), [])


class SendTimeoutConfigTest(unittest.TestCase):
    def test_default_and_bounds(self):
        tmp = Path(tempfile.mkdtemp(prefix="bosun-inbox-cfg-"))
        self.addCleanup(shutil.rmtree, tmp, True)
        path = tmp / "config.toml"
        path.write_text("")
        self.assertEqual(load_config(machine_path=path).send_timeout, SEND_TIMEOUT)
        path.write_text("send_timeout = 5\n")
        self.assertEqual(load_config(machine_path=path).send_timeout, 5.0)
        for bad in ("-1", "true", '"30"', "99999"):
            path.write_text(f"send_timeout = {bad}\n")
            with self.assertRaises(ConfigError):
                load_config(machine_path=path)


if __name__ == "__main__":
    unittest.main()
