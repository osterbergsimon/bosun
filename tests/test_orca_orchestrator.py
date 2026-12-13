"""The Orca adapter. No test here runs the real `orca-ide`: a fake runner, or a stub in a temp dir on PATH."""

import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT / "src"), str(ROOT / "adapters" / "orca")]

from bosun import cli
from bosun.errors import PortError
from bosun.model import AgentStatus, LaneHandle, LaunchSpec
from bosun.ports import Orchestrator
from bosun.registry import Registry
from bosun_orca import OrcaOrchestrator, OrcaResult, register, subprocess_runner
from bosun_orca import orchestrator as module

REAL_RUN = subprocess.run
LOCAL = ["--environment", "local", "--json"]  # ends every call: this machine's own Orca


def guarded_run(argv, *args, **kwargs):
    """subprocess.run for the adapter in tests: an `orca-ide` outside the temp dir is never started."""
    found = shutil.which(argv[0])
    if found is not None and not Path(found).resolve().is_relative_to(Path(tempfile.gettempdir()).resolve()):
        raise AssertionError(f"a test would run the real {argv[0]}: {found}")
    return REAL_RUN(argv, *args, **kwargs)


def terminal(n, connected=True, **extra):
    """A `terminal list` row, shaped as Orca 1.4.308 gives it."""
    return {"handle": f"term_{n}", "ptyId": f"pty-{n}", "orphaned": False, "worktreeId": "repo::/w/orchard",
            "worktreePath": "/w/orchard", "branch": "main", "tabId": f"tab-{n}", "leafId": f"leaf-{n}",
            "title": "demo", "connected": connected, "writable": connected, "lastOutputAt": 1,
            "preview": "", **extra}


def agent(n, state):
    """An `agent list` row, shaped as Orca 1.4.308 gives it."""
    return {"orcaSessionId": f"session-{n}", "kind": "terminal", "agent": "claude", "state": state,
            "worktreeId": "repo::/w/orchard", "workspace": "orchard", "paneKey": f"tab-{n}:leaf-{n}",
            "title": "demo", "lastAssistantMessage": None, "updatedAt": 1}


def ok(result):
    return OrcaResult(0, json.dumps({"id": "1", "ok": True, "result": result, "_meta": {"runtimeId": "r"}}))


def failed(code, message="no"):
    return OrcaResult(1, json.dumps({"id": "1", "ok": False, "error": {"code": code, "message": message}}))


def answered(result, code=0):
    """ok:true with an exit status: `wait` and `send` exit 1 when the answer is no."""
    return OrcaResult(code, ok(result).stdout)


def created(handle="term_9"):
    return ok({"terminal": {"handle": handle, "worktreeId": "repo::/w/orchard", "title": "a"}})


def waited(satisfied=True, **extra):
    wait = {"handle": "term_9", "condition": "tui-idle", "satisfied": satisfied, "status": "running",
            "exitCode": None, **extra}
    return answered({"wait": wait}, 0 if satisfied else 1)


def sent(accepted=True, observation="supported", **extra):
    send = {"handle": "term_9", "accepted": accepted, "bytesWritten": 1 if accepted else 0, **extra}
    if accepted:
        send["prompt"] = {"requestId": "q1", "stages": ["input_accepted"], "observation": observation}
    return answered({"send": send}, 0 if accepted else 1)


class Fake:
    def __init__(self, terminals=(), agents=(), close=None, truncated=(False, False), create=None,
                 wait=None, send=None):
        self.calls = []
        self.timeouts = []
        self.answers = {
            ("terminal", "create"): create or created(),
            ("terminal", "wait"): wait or waited(),
            ("terminal", "send"): send or sent(),
            ("terminal", "list"): ok({"terminals": list(terminals), "totalCount": len(terminals),
                                      "truncated": truncated[0]}),
            ("agent", "list"): ok({"agents": list(agents), "truncated": truncated[1]}),
            ("terminal", "close"): close or ok({"close": {"handle": "term_1", "ptyKilled": True}}),
        }

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        self.timeouts.append(timeout)
        verb = (argv[1], argv[2])
        answer = self.answers[verb]
        if isinstance(answer, list):  # one per call, the last one from then on
            answer = answer.pop(0) if len(answer) > 1 else answer[0]
        if isinstance(answer, Exception):
            raise answer
        return answer

    def made(self, verb):
        """The calls of `terminal <verb>`, or of `agent list` for "agents"."""
        want = ["agent", "list"] if verb == "agents" else ["terminal", verb]
        return [c for c in self.calls if c[1:3] == want]


def statuses(fake):
    return {s.handle.address: s.status for s in OrcaOrchestrator(fake).list()}


class Guarded(unittest.TestCase):
    def setUp(self):
        patch = mock.patch.object(module.subprocess, "run", guarded_run)
        patch.start()
        self.addCleanup(patch.stop)


class PortTest(Guarded):
    def test_port_capabilities_and_registration(self):
        reg = Registry()
        register(reg)
        self.assertIs(reg.factory("Orchestrator", "orca"), OrcaOrchestrator)
        self.assertIn("orca", cli.adapter_registry().names("Orchestrator"))
        o = OrcaOrchestrator(Fake())
        self.assertIsInstance(o, Orchestrator)
        self.assertEqual(o.capabilities(), frozenset())
        self.assertIsNone(o.install_persona("builder", "standard", "text", ["claude"]))

    def test_requires_orca_ide_never_the_screen_reader(self):
        self.assertEqual(OrcaOrchestrator.requires(), ["orca-ide"])
        reg = Registry()
        register(reg)

    def test_never_the_default_until_it_can_run_a_lane(self):
        reg = Registry()
        register(reg)
        with mock.patch.object(cli.shutil, "which", return_value="/bin/x"):
            self.assertEqual(cli.default_orchestrator(reg), "")
        with mock.patch.object(cli.shutil, "which", side_effect=lambda p: "/bin/x" if p == "orca-ide" else None):
            self.assertEqual(cli.default_orchestrator(cli.adapter_registry()), "")

    def test_herdr_stays_the_default_where_both_are_installed(self):
        with mock.patch.object(cli.shutil, "which", return_value="/bin/x"):
            self.assertEqual(cli.default_orchestrator(cli.adapter_registry()), "herdr")

    def test_what_is_not_built_raises(self):
        fake = Fake()
        with self.assertRaisesRegex(PortError, "not built yet.*ero.14"):
            OrcaOrchestrator(fake).next_event(1)
        self.assertEqual(fake.calls, [])


PERSONA = 'You are a "builder".\nDon\'t stop; say $HOME `x`.\n'
TASK = "--- Read the brief's \"Goal\"\nthen do it."
LANE = {"bosun.lane": "hka-3", "bosun.project": "orchard"}


def spec(**extra):
    base = dict(argv=("claude", "--append-system-prompt", PERSONA), cwd=Path("/w/my orchard"), name="hka-3",
                labels=LANE, task=TASK)
    return LaunchSpec(**{**base, **extra})


def create_call(command, name="hka-3", cwd="/w/my orchard"):
    return ["orca-ide", "terminal", "create", "--worktree", f"path:{cwd}", "--title", name,
            "--command", command, "--keep-open", *LOCAL]


WAIT = ["orca-ide", "terminal", "wait", "--terminal", "term_9", "--for", "tui-idle", "--timeout-ms", "60000", *LOCAL]
TITLED = ["orca-ide", "terminal", "list", "--worktree", "path:/w/my orchard", "--limit", "10000", *LOCAL]
TERMINALS = ["orca-ide", "terminal", "list", "--limit", "10000", *LOCAL]
AGENTS = ["orca-ide", "agent", "list", *LOCAL]


def send_call(text, handle="term_9"):
    return ["orca-ide", "terminal", "send", "--terminal", handle, f"--text={text}", "--enter",
            "--wait-submit", "10", *LOCAL]


def listing(*terminals):
    return ok({"terminals": list(terminals), "truncated": False})


def agents(*rows):
    return ok({"agents": list(rows), "truncated": False})


def running(**kw):
    """A Fake in which the new terminal, term_9, has an agent."""
    fake = Fake([terminal(9)], [agent(9, "done")], **{k: v for k, v in kw.items() if k in ("create", "wait", "send")})
    return fake


def orchestrator(fake):
    fake.slept = []
    return OrcaOrchestrator(fake, sleep=fake.slept.append)


def command_of(fake):
    (call,) = fake.made("create")
    return call[call.index("--command") + 1]


class SpawnTest(Guarded):
    def test_create_wait_confirm_send(self):
        fake = running()
        o = orchestrator(fake)
        handle = o.spawn(spec())
        self.assertEqual(handle, LaneHandle("hka-3", "term_9"))
        command = command_of(fake)
        self.assertEqual(fake.calls, [TITLED, create_call(command), WAIT, TERMINALS, AGENTS, send_call(TASK)])
        self.assertIsNone(o.undelivered(handle))
        self.assertEqual(fake.slept, [])
        self.assertGreater(fake.timeouts[2], 60)  # outlives Orca's own wait

    def test_the_command_is_run_by_sh(self):
        fake = running()
        orchestrator(fake).spawn(spec(argv=("claude", "--model", "opus")))
        self.assertEqual(command_of(fake), "sh -c 'claude --model opus'")

    def test_env_goes_in_through_env(self):
        env = {"DEMO": "it's \"two\" words", "NOTES": "a\nb $HOME"}
        fake = running()
        orchestrator(fake).spawn(spec(argv=("claude", "--model", "a b"), env=env))
        words = shlex.split(command_of(fake))
        self.assertEqual(words[:2], ["sh", "-c"])
        self.assertEqual(shlex.split(words[2]),
                         ["env", "DEMO=it's \"two\" words", "NOTES=a\nb $HOME", "claude", "--model", "a b"])

    def test_every_login_shell_reads_the_command_alike(self):
        words = ["a\\", "x\\\\y", "it's", "'", "\\'", "", "$HOME `id` !! \"q\"", "two\nlines\n", PERSONA]
        fake = running()
        orchestrator(fake).spawn(spec(argv=("printf", "[%s]", *words)))
        command = command_of(fake)
        shells = [["sh", "-c"], ["bash", "-c"], ["zsh", "-f", "-c"], ["fish", "--no-config", "-c"]]
        for shell in shells:
            if shutil.which(shell[0]) is None:
                continue
            with self.subTest(shell[0]):
                got = REAL_RUN([*shell, command], capture_output=True, text=True, timeout=30)
                self.assertEqual((got.returncode, got.stdout), (0, "".join(f"[{w}]" for w in words)), got.stderr)

    def test_control_characters_are_refused_before_anything_is_made(self):
        for kw, names in ((dict(argv=("claude", "a\tb")), "argv word 2"),
                          (dict(argv=("claude", "--x", "a\rb")), "argv word 3"),
                          (dict(env={"DEMO": "secret\x1b"}), "DEMO"),
                          (dict(env={"DEMO": "secret\x7f"}), "DEMO")):
            with self.subTest(kw):
                fake = running()
                with self.assertRaisesRegex(PortError, f"control character.*{names}|{names}.*control character") as got:
                    orchestrator(fake).spawn(spec(**kw))
                self.assertNotIn("secret", got.exception.reason)
                self.assertEqual(fake.calls, [])

    def test_no_task_no_message(self):
        fake = running()
        o = orchestrator(fake)
        handle = o.spawn(spec(argv=("sh",), task="", labels={}))
        self.assertEqual(handle.lane_id, "hka-3")  # the name, with no bosun.lane label
        self.assertEqual(fake.calls, [TITLED, create_call("sh -c 'sh'")])
        self.assertIsNone(o.undelivered(handle))

    def test_no_agent_in_the_terminal_no_message(self):
        for fake in (Fake([terminal(9)], []), Fake([terminal(9)], [agent(1, "done")]),
                     Fake([], [agent(9, "done")])):
            o = orchestrator(fake)
            handle = o.spawn(spec())
            self.assertIn("no agent running in term_9", o.undelivered(handle))
            self.assertEqual(fake.made("send"), [])
            self.assertEqual((len(fake.made("list")), sum(fake.slept)), (31, 29))  # one before the create, 30 looks

    def test_an_agent_seen_late_is_waited_for_again(self):
        fake = running()
        fake.answers[("agent", "list")] = [agents(), agents(), agents(agent(9, "done"))]
        o = orchestrator(fake)
        handle = o.spawn(spec())
        self.assertIsNone(o.undelivered(handle))
        self.assertEqual(fake.calls[-4:], [WAIT, TERMINALS, AGENTS, send_call(TASK)])
        self.assertEqual(len(fake.made("wait")), 2)

    def test_an_agent_that_stops_being_ready_gets_nothing(self):
        fake = running(wait=[waited(), waited(False, blockedReason="agent-trust-prompt")])
        fake.answers[("agent", "list")] = [agents(), agents(agent(9, "done"))]
        o = orchestrator(fake)
        self.assertIn("agent-trust-prompt", o.undelivered(o.spawn(spec())))
        self.assertEqual(fake.made("send"), [])

    def test_a_create_orca_cannot_place_names_the_setup(self):
        for code in ("selector_not_found", "repo_not_found", "worktree_not_found_on_server"):
            fake = running(create=failed(code, "No worktree"))
            with self.assertRaisesRegex(PortError, f"{code}: No worktree.*orca-worktree.*orca-ide repo add"):
                orchestrator(fake).spawn(spec())

    def test_other_create_errors_pass_through(self):
        fake = running(create=failed("runtime_unavailable", "Orca is not running"))
        with self.assertRaises(PortError) as got:
            orchestrator(fake).spawn(spec())
        self.assertEqual(got.exception.reason,
                         "orca: `orca-ide terminal create` failed: runtime_unavailable: Orca is not running")
        self.assertEqual(fake.calls, [TITLED, create_call(command_of(fake))])

    def lost(self, create, *after, before=()):
        fake = Fake([terminal(9)], [agent(9, "done")], create=create)
        fake.answers[("terminal", "list")] = [listing(*before), listing(*after), listing(terminal(9))]
        return fake

    def test_a_terminal_whose_handle_was_lost_is_found_again(self):
        for create in (PortError("orca: `orca-ide terminal create` timed out"), ok({"terminal": {}}),
                       failed("runtime_timeout"), OrcaResult(1, "", "boom")):
            for named in (dict(title="hka-3"), dict(paneTitle="hka-3")):
                fake = self.lost(create, terminal(9, **named), terminal(2, title="zsh"))
                o = orchestrator(fake)
                handle = o.spawn(spec())
                self.assertEqual(handle, LaneHandle("hka-3", "term_9"))
                self.assertEqual(fake.calls[2], TITLED)
                self.assertIsNone(o.undelivered(handle))

    def test_only_one_new_terminal_of_that_title_is_taken(self):
        old = terminal(1, title="hka-3")
        for after, says in (((old,), "orca-ide terminal list"),
                            ((old, terminal(9, title="zsh")), "orca-ide terminal list"),
                            ((old, terminal(8, title="hka-3"), terminal(9, title="hka-3")), "term_8, term_9")):
            fake = self.lost(ok({"terminal": {}}), *after, before=(old,))
            with self.assertRaisesRegex(PortError, f"no terminal handle.*{says}"):
                orchestrator(fake).spawn(spec())

    def test_nothing_is_taken_when_the_terminals_before_are_unknown(self):
        for before in (failed("runtime_unavailable"), ok({"terminals": [], "truncated": True})):
            fake = self.lost(ok({"terminal": {}}))
            fake.answers[("terminal", "list")] = [before, listing(terminal(9, title="hka-3"))]
            with self.assertRaisesRegex(PortError, "no terminal handle"):
                orchestrator(fake).spawn(spec())

    def test_a_lane_on_another_machine_is_refused(self):
        fake = running()
        with self.assertRaisesRegex(PortError, "this machine only"):
            orchestrator(fake).spawn(spec(machine="vps"))
        self.assertEqual(fake.calls, [])

    def test_a_failed_first_message_keeps_the_handle(self):
        cases = (
            (dict(wait=waited(False, blockedReason="agent-trust-prompt")), "agent-trust-prompt", 0),
            (dict(wait=failed("timeout", "slow")), "timeout: slow", 0),
            (dict(wait=OrcaResult(1, "", "boom")), "boom", 0),
            (dict(send=failed("agent_prompt_blocked", "agent_prompt_blocked")), "agent_prompt_blocked", 1),
            (dict(send=sent(False, refusedReason="not-writable")), "not-writable", 1),
        )
        for answers, says, sends in cases:
            with self.subTest(says):
                fake = running(**answers)
                o = orchestrator(fake)
                handle = o.spawn(spec())
                self.assertEqual(handle, LaneHandle("hka-3", "term_9"))
                self.assertIn(says, o.undelivered(handle))
                self.assertEqual(len(fake.made("send")), sends)  # no send into an agent that is not ready


class SendTest(Guarded):
    def test_argv(self):
        for text in ("hi", "--enter", "a=b\n'c' \"d\""):
            fake = Fake()
            OrcaOrchestrator(fake).send(LaneHandle("a", "term_1"), text)
            self.assertEqual(fake.calls, [send_call(text, "term_1")])

    def test_a_turn_not_seen_starting_is_not_an_error(self):
        for observation in ("supported", "unsupported"):
            OrcaOrchestrator(Fake(send=sent(observation=observation))).send(LaneHandle("a", "term_1"), "hi")

    def test_a_permission_menu_is_named(self):
        for answer in (failed("agent_prompt_blocked"), failed("runtime_error", "agent_prompt_blocked"),
                       sent(False, refusedReason="agent_prompt_blocked"), sent(observation="permission")):
            with self.assertRaisesRegex(PortError, "agent_prompt_blocked.*term_1.*menu"):
                OrcaOrchestrator(Fake(send=answer)).send(LaneHandle("a", "term_1"), "hi")

    def test_a_send_with_no_answer_says_to_check_what_arrived(self):
        for answer in (PortError("orca: `orca-ide terminal send` timed out"), failed("runtime_timeout"),
                       OrcaResult(1, "", "boom")):
            with self.assertRaisesRegex(PortError, "may have arrived: check"):
                OrcaOrchestrator(Fake(send=answer)).send(LaneHandle("a", "term_1"), "hi")
        with self.assertRaises(PortError) as got:
            OrcaOrchestrator(Fake(send=failed("terminal_gone"))).send(LaneHandle("a", "term_1"), "hi")
        self.assertNotIn("may have arrived", got.exception.reason)

    def test_other_refusals_raise(self):
        for answer, says in ((failed("terminal_gone", "why"), "terminal_gone: why"),
                             (sent(False), "did not accept"),
                             (answered({}), "did not accept"),
                             (OrcaResult(1, ok({"send": {"accepted": True}}).stdout), None)):
            o = OrcaOrchestrator(Fake(send=answer))
            if says is None:  # accepted is accepted, whatever the exit status
                o.send(LaneHandle("a", "term_1"), "hi")
                continue
            with self.assertRaisesRegex(PortError, says):
                o.send(LaneHandle("a", "term_1"), "hi")


class CallerTest(Guarded):
    def test_caller_address_is_the_terminal_handle(self):
        o = OrcaOrchestrator(Fake())
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_4"}):
            self.assertEqual(o.caller_address(), "term_4")
        for env in ({}, {"ORCA_TERMINAL_HANDLE": ""}):
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertIsNone(o.caller_address())

    def test_the_core_finds_the_parent_by_it(self):
        store = mock.Mock()
        store.get_coordinator.return_value = {"lane_id": "orchard-coord", "address": "term_4"}
        store.list_lanes.return_value = []
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_4"}, clear=True):
            got = cli.caller_handle("orchard", store, OrcaOrchestrator(Fake()))
        self.assertEqual(got, LaneHandle("orchard-coord", "term_4"))


class ListTest(Guarded):
    def test_commands(self):
        fake = Fake()
        self.assertEqual(statuses(fake), {})
        self.assertEqual(fake.calls, [["orca-ide", "terminal", "list", "--limit", "10000", *LOCAL],
                                      ["orca-ide", "agent", "list", *LOCAL]])

    def test_status_of_each_terminal(self):
        terminals = [terminal(n) for n in range(1, 7)]
        terminals += [terminal(7, connected=False, exitCause={"kind": "exit"}),
                      terminal(8, connected=False), terminal(9, connected=False)]
        agents = [agent(1, "working"), agent(2, "blocked"), agent(3, "waiting"), agent(4, "done"),
                  agent(5, "pondering"), agent(7, "working"), agent(9, "done")]
        chat = {**agent(6, "working"), "kind": "chat", "paneKey": "chat:x"}
        self.assertEqual(statuses(Fake(terminals, [*agents, chat])), {
            "term_1": AgentStatus.WORKING, "term_2": AgentStatus.BLOCKED, "term_3": AgentStatus.BLOCKED,
            "term_4": AgentStatus.DONE, "term_5": AgentStatus.UNKNOWN, "term_6": AgentStatus.IDLE,
            "term_7": AgentStatus.EXITED, "term_8": AgentStatus.UNKNOWN, "term_9": AgentStatus.DONE})

    def test_no_labels_parent_or_lane_id(self):
        (got,) = OrcaOrchestrator(Fake([terminal(1)])).list()
        self.assertEqual((got.handle, got.labels, got.parent), (LaneHandle("", "term_1"), {}, None))

    def test_cut_agent_list_makes_an_unmatched_terminal_unknown(self):
        fake = Fake([terminal(1), terminal(2)], [agent(1, "working")], truncated=(False, True))
        self.assertEqual(statuses(fake), {"term_1": AgentStatus.WORKING, "term_2": AgentStatus.UNKNOWN})

    def test_cut_terminal_list_is_an_error(self):
        with self.assertRaisesRegex(PortError, "only part"):
            statuses(Fake([terminal(1)], truncated=(True, False)))

    def test_unexpected_shape_is_an_error(self):
        for result in ({}, {"terminals": None}, {"terminals": ["term_1"]}):
            with self.assertRaisesRegex(PortError, "no 'terminals' list"):
                OrcaOrchestrator(lambda argv, timeout, r=result: ok(r)).list()


class StopTest(Guarded):
    def test_closes_the_tab(self):
        fake = Fake()
        OrcaOrchestrator(fake).stop(LaneHandle("a", "term_1"))
        self.assertEqual(fake.calls,
                         [["orca-ide", "terminal", "close", "--terminal", "term_1", "--tab", *LOCAL]])

    def test_a_terminal_already_gone_is_stopped(self):
        for code in ("terminal_not_found", "terminal_gone"):
            OrcaOrchestrator(Fake(close=failed(code))).stop(LaneHandle("a", "term_1"))

    def test_other_failures_raise(self):
        for code in ("terminal_handle_stale", "terminal_stop_live", "terminal_tab_pinned", "runtime_unavailable"):
            with self.assertRaisesRegex(PortError, f"{code}: why"):
                OrcaOrchestrator(Fake(close=failed(code, "why"))).stop(LaneHandle("a", "term_1"))


class RunTest(Guarded):
    def test_bad_answers_are_port_errors(self):
        for res, says in ((OrcaResult(1, "", "boom"), "no JSON.*boom"), (OrcaResult(0, "[1]"), "no JSON"),
                          (OrcaResult(0, '{"ok": true}'), "no result"), (OrcaResult(1, '{"ok": false}'), "exit 1"),
                          (OrcaResult(1, '{"ok": true, "result": {}}'), "exited 1")):
            with self.assertRaisesRegex(PortError, says):
                OrcaOrchestrator(lambda argv, timeout, r=res: r)._run(["terminal", "list"])


class SubprocessTest(Guarded):
    """The default runner, against a stub `orca-ide` that is all PATH holds."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.bin = Path(tmp.name)
        patch = mock.patch.dict(os.environ, {"PATH": str(self.bin)})
        patch.start()
        self.addCleanup(patch.stop)

    def stub(self, body):
        path = self.bin / "orca-ide"
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(0o755)

    def test_list_through_the_stub(self):
        answers = {"terminal": ok({"terminals": [terminal(1)], "truncated": False}).stdout,
                   "agent": ok({"agents": [agent(1, "done")], "truncated": False}).stdout}
        self.stub(f"import sys\nprint({answers!r}[sys.argv[1]])")
        self.assertEqual([s.status for s in OrcaOrchestrator().list()], [AgentStatus.DONE])

    def test_missing_program(self):
        with self.assertRaisesRegex(PortError, "not found on PATH"):
            OrcaOrchestrator().list()

    def test_timeout(self):
        self.stub("import time\ntime.sleep(30)")
        with self.assertRaisesRegex(PortError, "timed out"):
            subprocess_runner(["orca-ide", "terminal", "list"], 0.2)

    def test_the_guard_fails_a_test_that_would_run_the_real_program(self):
        outside = str(Path(sys.executable).resolve())  # any program outside the temp dir
        with mock.patch.object(shutil, "which", return_value=outside):
            with self.assertRaisesRegex(AssertionError, "would run the real orca-ide"):
                OrcaOrchestrator().list()


if __name__ == "__main__":
    unittest.main()
