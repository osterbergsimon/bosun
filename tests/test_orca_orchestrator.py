"""The Orca adapter. No test here runs the real `orca-ide`: a fake runner, or a stub in a temp dir on PATH."""

import contextlib
import io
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
from bosun.model import AgentStatus, CommandResult, LaneHandle, LaneRequest, LaunchSpec, Workspace
from bosun.ports import REMOTE, REMOTE_REPORT, Orchestrator
from bosun.registry import Registry
from bosun.state import LaneRecord, StateStore
from bosun_orca import OrcaOrchestrator, OrcaResult, register, subprocess_runner
from bosun_orca import orchestrator as module
from bosun_orca.events import caller_lanes, diff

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
        env = mock.patch.dict(os.environ, {"ORCA_PROGRAM": "orca-ide"})
        env.start()
        self.addCleanup(env.stop)


class PortTest(Guarded):
    def test_port_capabilities_and_registration(self):
        reg = Registry()
        register(reg)
        self.assertIs(reg.factory("Orchestrator", "orca"), OrcaOrchestrator)
        self.assertIn("orca", cli.adapter_registry().names("Orchestrator"))
        o = OrcaOrchestrator(Fake())
        self.assertIsInstance(o, Orchestrator)
        self.assertEqual(o.capabilities(), frozenset({REMOTE, REMOTE_REPORT}))
        self.assertIsNone(o.install_persona("builder", "standard", "text", ["claude"]))

    def test_program_prefers_orca_server_then_orca_ide_and_never_the_screen_reader(self):
        cases = (((True, True), "orca-server"), ((True, False), "orca-server"),
                 ((False, True), "orca-ide"), ((False, False), "orca-ide"))
        for (server, ide), expected in cases:
            with self.subTest(server=server, ide=ide):
                def found(p, server=server, ide=ide):
                    return "/bin/x" if (p == "orca-server" and server) or (p == "orca-ide" and ide) else None
                with mock.patch.dict(os.environ, {"ORCA_PROGRAM": ""}), \
                        mock.patch.object(module.shutil, "which", side_effect=found):
                    self.assertEqual(module.program_name(), expected)
                    self.assertEqual(OrcaOrchestrator.requires(), [expected])
                    self.assertNotEqual(expected, "orca")

    def test_a_configured_program_wins_over_the_path(self):
        with mock.patch.dict(os.environ, {"ORCA_PROGRAM": "orca-custom"}), \
                mock.patch.object(module.shutil, "which", return_value="/bin/x"):
            self.assertEqual(module.program_name(), "orca-custom")
            self.assertEqual(OrcaOrchestrator.requires(), ["orca-custom"])
        fake = Fake()
        OrcaOrchestrator(fake, program="orca-by-config").list()
        self.assertEqual(fake.calls[0][0], "orca-by-config")
        with mock.patch.dict(os.environ, {"ORCA_PROGRAM": "orca-ide"}), \
                mock.patch.object(module.shutil, "which", return_value="/bin/x"):
            self.assertEqual(module.program_name(), "orca-ide")
            self.assertEqual(OrcaOrchestrator.requires(), ["orca-ide"])

    def test_a_program_named_orca_is_refused_even_as_a_path(self):
        for name in ("orca", "/usr/bin/orca", "./bin/orca/"):
            with self.subTest(name=name):
                with mock.patch.dict(os.environ, {"ORCA_PROGRAM": name}):
                    with self.assertRaisesRegex(PortError, "refusing.*screen reader"):
                        module.program_name()
                    with self.assertRaisesRegex(PortError, "refusing.*screen reader"):
                        OrcaOrchestrator.requires()
                    with self.assertRaisesRegex(PortError, "refusing.*screen reader"):
                        OrcaOrchestrator(Fake())
                with mock.patch.dict(os.environ, {"ORCA_PROGRAM": ""}):
                    with self.assertRaisesRegex(PortError, "refusing.*screen reader"):
                        module.program_name(name)
                    with self.assertRaisesRegex(PortError, "refusing.*screen reader"):
                        OrcaOrchestrator(Fake(), program=name)

    def test_the_default_where_one_orca_program_is_the_only_orchestrator_program(self):
        for program in ("orca-ide", "orca-server"):
            with self.subTest(program=program), mock.patch.dict(os.environ, {"ORCA_PROGRAM": ""}), \
                    mock.patch.object(cli.shutil, "which", side_effect=lambda p: "/bin/x" if p == program else None):
                self.assertEqual(cli.default_orchestrator(cli.adapter_registry()), "orca")

    def test_herdr_stays_the_default_where_both_are_installed(self):
        with mock.patch.dict(os.environ, {"ORCA_PROGRAM": ""}), \
                mock.patch.object(cli.shutil, "which", return_value="/bin/x"):
            self.assertEqual(cli.default_orchestrator(cli.adapter_registry()), "herdr")


class DoctorTest(Guarded):
    """`bosun doctor` on a machine where orca-ide is the only orchestrator program."""

    def doctor(self, config=None):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        if config is not None:
            (root / "config" / "bosun").mkdir(parents=True)
            (root / "config" / "bosun" / "config.toml").write_text(config)
        env = {"HOME": str(root), "XDG_CONFIG_HOME": str(root / "config"), "XDG_STATE_HOME": str(root / "state")}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), \
                mock.patch.object(cli.shutil, "which", side_effect=lambda p: None if p == "hc" else f"/bin/{p}"), \
                mock.patch("bosun.cli.doctor.gh_problem", return_value=None):  # never the real gh
            if isinstance(module.subprocess_runner, mock.Mock):  # the test chose what Orca answers
                rc = cli.main(["doctor"])
            else:  # `environment list`: no machines, and never the real Orca
                listed = OrcaResult(0, json.dumps({"ok": True, "result": {"environments": []}}))
                with mock.patch.object(module, "subprocess_runner", return_value=listed):
                    rc = cli.main(["doctor"])
        return rc, out.getvalue()

    def warnings(self, out):
        return [line for line in out.splitlines() if "warning:" in line]

    def test_an_unset_workspace_is_the_one_orca_runs_lanes_in(self):
        for config in (None, 'orchestrator = "orca"\n'):
            with self.subTest(config=config):
                _, out = self.doctor(config)
                self.assertIn("orchestrator: orca\n", out)
                self.assertIn("workspace: orca-worktree\n", out)
                self.assertEqual(self.warnings(out), [])

    def test_orca_with_git_worktree_configured_is_warned_about(self):
        rc, out = self.doctor('orchestrator = "orca"\nworkspace = "git-worktree"\n')
        self.assertIn("workspace: git-worktree\n", out)  # the configured one is kept
        [warning] = self.warnings(out)
        self.assertIn('set workspace = "orca-worktree"', warning)
        self.assertEqual(rc, 0, out)  # a warning, not a failed check

    def test_orca_with_its_own_workspace_is_not_warned_about(self):
        _, out = self.doctor('orchestrator = "orca"\nworkspace = "orca-worktree"\n')
        self.assertEqual(self.warnings(out), [])

    def test_an_orchestrator_that_names_no_workspace_is_not_warned_about(self):
        _, out = self.doctor('orchestrator = "headless"\n')
        self.assertIn("orchestrator: headless\n", out)
        self.assertIn("workspace: git-worktree\n", out)
        self.assertEqual(self.warnings(out), [])

    def test_the_orca_environment_is_shown(self):
        known = OrcaResult(0, json.dumps({"ok": True, "result": {}}))
        for config, shown in ((None, "local"), ('orchestrator = "orca"\n', "local"),
                              ('orchestrator = "orca"\nenvironment = "box"\n', "box")):
            with self.subTest(config=config):
                with mock.patch.object(module, "subprocess_runner", return_value=known):
                    _, out = self.doctor(config)
                self.assertIn(f"environment: {shown}\n", out)
                self.assertEqual(self.warnings(out), [])

    def test_doctor_lists_the_machines_it_can_place_lanes_on_and_a_warning_for_one_that_is_down(self):
        def runner(argv, timeout):
            if argv[1:3] == ["environment", "list"]:
                return OrcaResult(0, json.dumps({"ok": True, "result": {"environments": [{"name": "desk"}]}}))
            raise PortError("orca: `orca-ide status` timed out")

        with mock.patch.object(module, "subprocess_runner", side_effect=runner):
            rc, out = self.doctor('orchestrator = "orca"\n')
        self.assertIn("machines to place lanes on: desk\n", out)
        [warning] = self.warnings(out)
        self.assertIn("desk: warning: does not answer: orca: `orca-ide status` timed out", warning)
        self.assertEqual(rc, 0, out)

    def test_an_environment_orca_does_not_know_is_warned_about(self):
        with mock.patch.object(module, "subprocess_runner", return_value=UNKNOWN_ENVIRONMENT):
            rc, out = self.doctor('orchestrator = "orca"\nenvironment = "box"\n')
        self.assertIn("environment: box\n", out)
        [warning] = self.warnings(out)
        self.assertIn("Unknown environment: box", warning)
        self.assertIn("environment list", warning)
        self.assertEqual(rc, 0, out)  # a warning, not a failed check


UNKNOWN_ENVIRONMENT = OrcaResult(1, json.dumps({"ok": False, "error": {"code": "invalid_argument",
                                                                       "message": "Unknown environment: box"}}))


class EnvironmentTest(Guarded):
    """The environment the adapter drives: configurable, and each lane keeps the one it was opened on."""

    def check(self, runner, environment="box"):
        with mock.patch.object(module, "subprocess_runner", runner):
            return OrcaOrchestrator.check_environment(environment)

    def test_repo_problem_names_the_repo_add_command_when_orca_does_not_know_it(self):
        orch = OrcaOrchestrator(lambda argv, timeout: failed("repo_not_found", "no such repo"),
                                sleep=lambda s: None)
        problem = orch.repo_problem(Path("/w/orchard"))
        self.assertIn("no such repo", problem)
        self.assertIn("repo add --path /w/orchard", problem)

    def test_repo_problem_is_none_when_orca_knows_the_repo(self):
        fake = Fake()
        fake.answers[("repo", "show")] = ok({"repo": {"id": "r"}})
        self.assertIsNone(OrcaOrchestrator(fake, sleep=lambda s: None).repo_problem(Path("/w/orchard")))
        self.assertIn("path:/w/orchard", fake.calls[0])

    def test_a_custom_environment_is_passed_through(self):
        fake = running()
        OrcaOrchestrator(fake, sleep=lambda s: None, environment="box").spawn(spec())
        self.assertEqual({tuple(c[-3:]) for c in fake.calls}, {("--environment", "box", "--json")})

    def test_local_is_the_default_and_is_never_asked_about(self):
        def boom(argv, timeout):
            raise AssertionError(argv)
        for env in ("", "local"):
            self.assertEqual(self.check(boom, env), ("local", None))

    def test_another_environment_is_asked_about_read_only(self):
        seen = []

        def runner(argv, timeout):
            seen.append(argv)
            return OrcaResult(0, json.dumps({"ok": True, "result": {}}))

        self.assertEqual(self.check(runner), ("box", None))
        self.assertEqual(seen, [["orca-ide", "environment", "show", "--environment", "box", "--json"]])

    def test_a_check_that_cannot_run_says_so(self):
        def boom(argv, timeout):
            raise PortError("orca: `orca-ide environment show` timed out")
        self.assertIn("timed out", self.check(boom)[1])
        self.assertIn("cannot check", self.check(lambda argv, timeout: OrcaResult(1, "no json"))[1])

    def test_the_answer_itself_is_never_passed_on(self):
        said = OrcaResult(1, "orca://pair?code=SECRET", "orca://pair?code=SECRET")
        self.assertNotIn("SECRET", self.check(lambda argv, timeout: said)[1])

    def test_two_environments_keep_their_own_seen_events(self):
        store = StateStore(Path(tempfile.mkdtemp(prefix="bosun-env-")))
        for lane, address, environment in (("L1", "term_a", ""), ("L2", "term_b", "box")):
            store.write_lane(LaneRecord(LaneRequest("demo", "i", "builder", "standard", lane), phase="started",
                                        handle=LaneHandle(lane, address), environment=environment))
        with mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_me"}):
            local, box = (OrcaOrchestrator(lambda *a: None, store=store, environment=e) for e in ("", "box"))
        with local._seen.locked() as seen:
            diff(seen, caller_lanes(store, None, "local"), {"term_a": (AgentStatus.WORKING, 1)})
        with box._seen.locked() as seen:
            diff(seen, caller_lanes(store, None, "box"), {"term_b": (AgentStatus.WORKING, 1)})
        with local._seen.locked() as seen:
            event = diff(seen, caller_lanes(store, None, "local"), {"term_a": (AgentStatus.DONE, 2)})
        self.assertEqual((event.kind, event.lane_id), ("lane.reported", "L1"))


class WaitAcrossSpellingsTest(Guarded):
    """`lane wait` when a lane's record and its project's setting spell `local` differently ("" and "local")."""

    def wait(self, recorded, configured):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        repo = root / "demo"
        (repo / ".bosun").mkdir(parents=True)
        (repo / ".bosun" / "project.toml").write_text(
            'key = "DEMO"\n' + (f'environment = "{configured}"\n' if configured else ""))
        (root / "config" / "bosun").mkdir(parents=True)
        (root / "config" / "bosun" / "config.toml").write_text('orchestrator = "orca"\n')
        (root / "config" / "bosun" / "projects.toml").write_text(f'[projects]\ndemo = "{repo}"\n')
        env = {"HOME": str(root), "XDG_CONFIG_HOME": str(root / "config"), "XDG_STATE_HOME": str(root / "state"),
               "ORCA_TERMINAL_HANDLE": "term_me"}
        out = io.StringIO()
        with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(io.StringIO()), \
                mock.patch.object(module, "subprocess_runner", Fake([terminal(1)], [agent(1, "blocked")])):
            StateStore().write_lane(LaneRecord(
                LaneRequest("demo", "i", "builder", "standard", "L1"), phase="started",
                handle=LaneHandle("L1", "term_1"), orchestrator="orca", workspace_provider="orca-worktree",
                environment=recorded))
            rc = cli.main(["lane", "wait", "--project", "demo", "--timeout", "1"])
        return rc, out.getvalue()

    def test_an_event_is_not_lost(self):
        for recorded, configured in (("", "local"), ("local", "")):
            with self.subTest(recorded=recorded, configured=configured):
                rc, out = self.wait(recorded, configured)
                self.assertEqual((rc, out.strip()), (0, "lane.asked L1 demo"))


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

    def test_a_program_orca_cannot_see_ready_gets_its_first_message_in_argv(self):
        """Orca sends a first message only once `tui-idle` is satisfied and an agent is listed; a program
        that names a prompt flag never reports either, so the task goes in argv after the flag and Orca is
        asked neither to wait nor to send."""
        fake = running()
        o = orchestrator(fake)
        handle = o.spawn(spec(labels={**LANE, "bosun.prompt_flag": "--prompt"}))
        self.assertEqual(handle, LaneHandle("hka-3", "term_9"))
        command = command_of(fake)
        argv = shlex.split(shlex.split(command)[2])  # sh -c '<argv>'
        self.assertEqual(argv[:-1], ["claude", "--append-system-prompt", PERSONA, "--prompt"])
        self.assertEqual(argv[-1], TASK)
        self.assertEqual(fake.calls, [TITLED, create_call(command)])  # no wait, no agent look, no send
        self.assertIsNone(o.undelivered(handle))

    def test_a_prompt_flag_without_a_task_appends_nothing_and_waits_for_nothing(self):
        fake = running()
        o = orchestrator(fake)
        handle = o.spawn(spec(argv=("claude",), task="", labels={**LANE, "bosun.prompt_flag": "--prompt"}))
        self.assertEqual(handle, LaneHandle("hka-3", "term_9"))
        self.assertEqual(command_of(fake), "sh -c 'claude'")
        self.assertEqual(fake.calls, [TITLED, create_call("sh -c 'claude'")])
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

    def test_a_machine_name_orca_cannot_have_is_refused(self):
        fake = running()
        for machine in ("", "desk/term_1"):
            with self.assertRaisesRegex(PortError, "not an Orca environment name"):
                orchestrator(fake).spawn(spec(machine=machine))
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


class NextEventTest(Guarded):
    """next_event over fake `terminal list` and `agent list` answers; the caller is terminal term_c."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(tmp.name)
        env = mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_c"})
        env.start()
        self.addCleanup(env.stop)
        self.fake = Fake()
        self.now = 0.0
        self.slept = []

    def lane(self, n, lane=None, project="orchard", parent="term_c", phase="started"):
        lane = lane or f"hka-{n}"
        starter = None if parent is None else LaneHandle(f"{project}-coord", parent)
        request = LaneRequest(project, lane, "builder", "standard", lane, parent=starter)
        self.store.write_lane(LaneRecord(request, Workspace(Path("/w") / lane, lane, "main"),
                                         LaneHandle(lane, f"term_{n}"), phase))

    def shows(self, states, **exited):
        """{n: agent state, or None for no agent}: the terminals Orca has now."""
        terminals = [terminal(n) if state != "exited" else terminal(n, connected=False, exitCause={"kind": "exit"})
                     for n, state in states.items()]
        rows = [agent(n, state) for n, state in states.items() if state not in (None, "exited")]
        for row in rows:
            row.update(exited.get(f"row_{row['paneKey'].split(':')[0][4:]}", {}))
        self.fake.answers[("terminal", "list")] = listing(*terminals)
        self.fake.answers[("agent", "list")] = agents(*rows)

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def orca(self):
        """A new one each time, as each `bosun lane wait` is a new process."""
        return OrcaOrchestrator(self.fake, sleep=self.sleep, store=self.store, clock=lambda: self.now)

    def next(self, timeout=0):
        event = self.orca().next_event(timeout)
        return None if event is None else (event.kind, event.lane_id)

    def working(self, *ns):
        for n in ns:
            self.lane(n)
        self.shows({n: "working" for n in ns})
        self.assertIsNone(self.next())

    def test_each_transition_gives_one_event_once_across_restarts(self):
        for state, kind in (("done", "lane.reported"), ("blocked", "lane.asked"), ("waiting", "lane.asked"),
                            ("exited", "lane.exited"), ("gone", "lane.exited")):
            with self.subTest(state):
                self.setUp()
                self.working(1)
                self.shows({} if state == "gone" else {1: state})
                self.assertEqual(self.next(), (kind, "hka-1"))
                self.assertIsNone(self.next())
                self.assertIsNone(self.next())

    def test_the_event_names_the_terminal(self):
        self.working(1)
        self.shows({1: "done"})
        event = self.orca().next_event(0)
        self.assertEqual(dict(event.data), {"address": "term_1"})
        self.assertGreater(event.at, 0)

    def test_a_later_turn_is_a_new_event(self):
        self.working(1)
        for state, kind in (("done", "lane.reported"), ("working", None), ("done", "lane.reported"),
                            ("blocked", "lane.asked"), ("working", None), ("blocked", "lane.asked"),
                            ("done", "lane.reported"), ("exited", "lane.exited"), ("done", None)):
            self.shows({1: state})
            self.assertEqual(self.next(), None if kind is None else (kind, "hka-1"), state)

    def test_several_lanes_give_one_event_per_call(self):
        for name, setup in (("both working first", lambda: self.working(1, 2)),
                            ("a lane first seen blocked after another event", lambda: (self.working(1), self.lane(2)))):
            with self.subTest(name):
                self.setUp()
                setup()
                self.shows({1: "done", 2: "blocked"})
                self.assertEqual(self.next(), ("lane.reported", "hka-1"))
                self.assertEqual(self.next(), ("lane.asked", "hka-2"))
                self.assertIsNone(self.next())

    def test_an_event_for_one_lane_still_records_the_lanes_after_it(self):
        for first in ("working", "blocked"):
            with self.subTest(first):
                self.setUp()
                self.working(1)
                self.lane(2)
                self.shows({1: "done", 2: first})
                self.assertEqual(self.next(), ("lane.reported", "hka-1"))
                self.shows({1: "done"})  # hka-2 is gone before the next look
                self.assertEqual(self.next(), ("lane.exited", "hka-2"))

    def test_a_row_from_before_a_send_is_not_the_new_turn(self):
        for state, kind in (("done", "lane.reported"), ("blocked", "lane.asked")):
            with self.subTest(state):
                self.setUp()
                self.working(1)
                self.shows({1: state})  # the turn ended and nobody looked
                self.orca().send(LaneHandle("hka-1", "term_1"), "again")
                self.assertIsNone(self.next())  # Orca still shows the old row
                self.assertIsNone(self.next())
                self.shows({1: state}, row_1={"updatedAt": 2})
                self.assertEqual(self.next(), (kind, "hka-1"))

    def test_an_exit_after_a_send_is_news_whatever_the_row_says(self):
        self.working(1)
        self.shows({1: "done"})
        self.orca().send(LaneHandle("hka-1", "term_1"), "again")
        self.shows({1: "exited"})
        self.assertEqual(self.next(), ("lane.exited", "hka-1"))

    def test_a_send_goes_out_when_the_row_cannot_be_read(self):
        self.working(1)
        self.fake.answers[("terminal", "list")] = failed("runtime_unavailable")
        self.fake.calls.clear()
        self.orca().send(LaneHandle("hka-1", "term_1"), "again")
        self.assertEqual(len(self.fake.made("send")), 1)

    def test_a_terminal_first_seen_done_or_exited_is_only_recorded(self):
        for n in (1, 2, 3, 4):
            self.lane(n)
        self.shows({1: "done", 2: "exited", 3: None})  # term_4 is not listed at all
        self.assertIsNone(self.next())
        self.assertIsNone(self.next())
        self.shows({1: "done", 2: "exited", 3: "done"})
        self.assertEqual(self.next(), ("lane.reported", "hka-3"))  # recorded with no agent, then done

    def test_a_terminal_first_seen_blocked_still_needs_someone(self):
        self.lane(1)
        self.shows({1: "blocked"})
        self.assertEqual(self.next(), ("lane.asked", "hka-1"))
        self.assertIsNone(self.next())

    def test_a_state_orca_cannot_tell_changes_nothing(self):
        self.working(1)
        self.shows({1: "done"})
        self.assertEqual(self.next(), ("lane.reported", "hka-1"))
        for state in (None, "pondering"):
            self.shows({1: state})
            self.assertIsNone(self.next())
            self.shows({1: "done"})
            self.assertIsNone(self.next())

    def test_a_turn_between_two_waits_after_a_send_is_news(self):
        self.working(1)
        self.shows({1: "done"})
        self.assertEqual(self.next(), ("lane.reported", "hka-1"))
        self.orca().send(LaneHandle("hka-1", "term_1"), "again")
        self.assertIsNone(self.next())  # the agent has not moved since
        self.shows({1: "done"}, row_1={"updatedAt": 2})
        self.assertEqual(self.next(), ("lane.reported", "hka-1"))
        self.shows({1: "done"}, row_1={"updatedAt": 3})
        self.assertIsNone(self.next())  # no send since

    def test_a_menu_answered_by_a_send_and_shown_again_is_news(self):
        self.working(1)
        self.shows({1: "blocked"})
        self.assertEqual(self.next(), ("lane.asked", "hka-1"))
        self.orca().send(LaneHandle("hka-1", "term_1"), "yes")
        self.shows({1: "blocked"}, row_1={"updatedAt": 2})
        self.assertEqual(self.next(), ("lane.asked", "hka-1"))

    def test_only_this_callers_open_lanes(self):
        self.lane(1)
        self.lane(2, parent="term_other")
        self.lane(3, parent=None)  # opened by the owner
        self.lane(4, phase="closed")
        self.lane(5, project="demo", parent="term_old")  # demo's coordinator moved here
        self.store.put_coordinator("demo", {"lane_id": "demo-coord", "address": "term_c"})
        self.shows({n: "working" for n in range(1, 7)})
        self.assertIsNone(self.next())
        self.shows({n: "done" for n in range(1, 7)})
        got = [self.next() for _ in range(4)]
        self.assertEqual(got, [("lane.reported", "hka-5"), ("lane.reported", "hka-1"),
                               ("lane.reported", "hka-3"), None])

    def test_no_lanes_asks_orca_nothing(self):
        self.assertIsNone(self.next(3))
        self.assertEqual((self.fake.calls, self.now), ([], 3.0))

    def test_timeout_gives_none_after_backing_off(self):
        self.working(1, 2)
        self.slept.clear()
        self.fake.calls.clear()
        start = self.now
        self.assertIsNone(self.next(20))
        self.assertEqual(self.slept, [1.0, 2.0, 4.0, 5.0, 5.0, 3.0])
        self.assertEqual(self.now - start, 20)
        self.assertEqual(self.fake.made("wait"), [])

    def test_the_backoff_carries_over_to_the_next_call(self):
        self.working(1, 2)
        o = self.orca()
        for _ in range(3):
            self.assertIsNone(o.next_event(2))
        self.slept.clear()
        self.fake.calls.clear()
        self.assertIsNone(o.next_event(2))
        self.assertEqual((self.slept, len(self.fake.made("agents"))), ([2.0], 1))

    def test_an_event_during_the_wait_is_returned(self):
        self.working(1, 2)
        self.fake.answers[("agent", "list")] = [agents(agent(1, "working"), agent(2, "working")),
                                                agents(agent(1, "done"), agent(2, "working"))]
        event = self.orca().next_event(None)
        self.assertEqual((event.kind, event.lane_id), ("lane.reported", "hka-1"))
        self.assertEqual(self.slept[-1], 1.0)

    def test_one_working_lane_is_waited_for_in_orca(self):
        self.working(1)
        self.fake.calls.clear()
        self.slept.clear()
        self.fake.answers[("agent", "list")] = [agents(agent(1, "working")), agents(agent(1, "done"))]
        self.assertEqual(self.next(30), ("lane.reported", "hka-1"))
        (call,) = self.fake.made("wait")
        self.assertEqual(call, ["orca-ide", "terminal", "wait", "--terminal", "term_1", "--for", "tui-idle",
                                "--timeout-ms", "30000", *LOCAL])
        self.assertEqual(self.slept, [])

    def test_a_wait_that_fails_or_comes_early_does_not_spin(self):
        for wait in (failed("timeout"), waited(), waited(False, blockedReason="agent-trust-prompt")):
            with self.subTest(wait.stdout):
                self.setUp()
                self.working(1)
                self.fake.answers[("terminal", "wait")] = wait
                self.fake.calls.clear()
                self.assertIsNone(self.next(10))
                self.assertLessEqual(len(self.fake.made("agents")), 6)
                self.assertLessEqual(len(self.fake.made("wait")), 4)

    def test_a_lane_that_is_not_working_is_not_waited_for(self):
        self.lane(1)
        self.shows({1: "done"})
        self.assertIsNone(self.next(5))
        self.assertEqual(self.fake.made("wait"), [])

    def test_no_caller_terminal_keeps_memory_only(self):
        os.environ.pop("ORCA_TERMINAL_HANDLE")
        self.lane(1)
        self.shows({1: "working"})
        o = self.orca()
        self.assertIsNone(o.next_event(0))
        self.shows({1: "done"})
        self.assertEqual(o.next_event(0).kind, "lane.reported")
        self.assertFalse((self.store.root / "orca").exists())

    def test_the_seen_file(self):
        self.working(1)
        folder = self.store.root / "orca"
        self.assertEqual(sorted(p.name for p in folder.iterdir()), [".seen-term_c.json.lock", "seen-term_c.json"])
        (folder / "seen-term_c.json").write_text("{half")
        self.shows({1: "done"})
        self.assertIsNone(self.next())  # unreadable: as if first seen
        self.assertIsNone(self.next())
        self.shows({1: "working"})
        self.assertIsNone(self.next())
        self.shows({1: "done"})
        self.assertEqual(self.next(), ("lane.reported", "hka-1"))

    def test_orca_not_answering_is_an_error_not_an_exit(self):
        self.working(1)
        self.fake.answers[("terminal", "list")] = failed("runtime_unavailable")
        with self.assertRaisesRegex(PortError, "runtime_unavailable"):
            self.orca().next_event(0)
        self.shows({1: "working"})
        self.assertIsNone(self.next())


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


class StaleStopTest(Guarded):
    """A closed tab and a reissued handle both answer `terminal_handle_stale`: the pane spawn recorded
    tells them apart."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(tmp.name)
        self.fake = running()

    def orca(self):
        """A new one each time: `lane open` and `lane close` are two processes."""
        return OrcaOrchestrator(self.fake, sleep=lambda s: None, store=self.store)

    def opened(self, **extra):
        return self.orca().spawn(spec(**extra))

    def stale(self, *terminals, truncated=False):
        self.fake.answers[("terminal", "close")] = failed("terminal_handle_stale", "why")
        self.fake.answers[("terminal", "list")] = ok({"terminals": list(terminals), "truncated": truncated})

    def refused(self, handle):
        with self.assertRaisesRegex(PortError, "terminal_handle_stale: why"):
            self.orca().stop(handle)

    def test_a_closed_tab_is_stopped(self):
        for extra in (dict(), dict(task="")):
            with self.subTest(extra):
                self.setUp()
                handle = self.opened(**extra)
                self.stale(terminal(1), terminal(2))
                self.orca().stop(handle)
                self.orca().stop(handle)  # a close run again

    def test_a_terminal_under_a_new_handle_is_closed_by_that_handle(self):
        """bosun-3yx (4iu review m1): the PTY spawn recorded, listed under another handle, is that terminal."""
        renamed = {**terminal(9), "handle": "term_new"}
        for name, row in (("same pane and pty", renamed),
                          ("same pty, pane not listed", {**renamed, "tabId": "pty:pty-9", "leafId": "pty:pty-9"})):
            with self.subTest(name):
                handle = self.opened()
                self.stale(terminal(1), row)
                self.fake.answers[("terminal", "close")] = [failed("terminal_handle_stale", "why"), ok({})]
                self.orca().stop(handle)
                self.assertEqual([c[4] for c in self.fake.made("close")], ["term_9", "term_new"])
                self.fake = running()

    def test_a_message_to_a_terminal_under_a_new_handle_goes_to_that_handle(self):
        handle = self.opened(task="")
        self.fake.answers[("terminal", "list")] = listing(terminal(1), {**terminal(9), "handle": "term_new"})
        self.fake.answers[("terminal", "send")] = [failed("terminal_handle_stale", "why"), sent()]
        self.orca().send(handle, "hi")
        self.assertEqual([c[4] for c in self.fake.made("send")], ["term_9", "term_new"])
        self.fake.answers[("terminal", "list")] = listing(terminal(1))  # gone: the refusal stands
        self.fake.answers[("terminal", "send")] = failed("terminal_handle_stale", "why")
        with self.assertRaisesRegex(PortError, "terminal_handle_stale: why"):
            self.orca().send(handle, "hi")

    def test_a_terminal_under_a_new_handle_is_not_stopped(self):
        renamed = {**terminal(9), "handle": "term_new"}
        for name, row in (("same pane, new pty", {**renamed, "ptyId": "pty-new"}),
                          ("pane asleep", {**renamed, "ptyId": None, "connected": False}),
                          ("handle still listed", {**terminal(9), "ptyId": "p", "tabId": "t", "leafId": "l"})):
            with self.subTest(name):
                handle = self.opened()
                self.stale(terminal(1), row)
                self.refused(handle)
                self.fake = running()

    def test_without_a_whole_list_nothing_is_concluded(self):
        handle = self.opened()
        self.stale(truncated=True)
        self.refused(handle)
        self.fake.answers[("terminal", "list")] = failed("runtime_unavailable")
        self.refused(handle)

    def test_a_terminal_with_no_recorded_pane_is_not_stopped(self):
        """The handle alone proves nothing: `_moved` cannot find a reissued terminal without the recorded PTY."""
        for listed in ((), (terminal(9),), ({**terminal(9), "handle": "term_new"},)):
            with self.subTest(listed=len(listed)):
                self.stale(*listed)
                self.refused(LaneHandle("a", "term_9"))  # opened before bosun recorded panes

    def test_a_pane_orca_could_not_tell_is_not_recorded(self):
        orphan = {**terminal(9), "tabId": "pty:pty-9", "leafId": "pty:pty-9", "orphaned": True}
        for name, answer in (("list failed", failed("runtime_unavailable")),
                             ("not listed", listing(terminal(1))), ("no pane yet", listing(orphan)),
                             ("no pty", listing({**terminal(9), "ptyId": None}))):
            with self.subTest(name):
                self.fake = running()
                self.fake.answers[("terminal", "list")] = [listing(), answer]
                handle = self.opened(task="")
                self.assertEqual(handle.address, "term_9")
                self.stale(terminal(9))
                self.refused(handle)

    def test_a_record_that_cannot_be_written_does_not_fail_the_spawn(self):
        (self.store.root / "orca").write_text("a file where the folder goes")
        handle = self.opened()
        self.stale(terminal(9))
        self.refused(handle)


class CoordinatorListTest(Guarded):
    """`list` shows the recorded coordinator's terminal, also under a handle Orca reissued, so `coordinator
    start`, `attach` and the tick see a live one and never start a second beside it."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(tmp.name)
        self.fake = running()
        handle = self.orca().spawn(spec(name="orchard-coord", task=""))
        self.coord = {"lane_id": "orchard-coord", "address": handle.address, "machine": None,
                      "orchestrator": "orca", "environment": ""}
        self.store.put_coordinator("orchard", self.coord)

    def orca(self):
        return OrcaOrchestrator(self.fake, sleep=lambda s: None, store=self.store)

    def shows(self, *rows, state="working"):
        self.fake.answers[("terminal", "list")] = listing(*rows)
        self.fake.answers[("agent", "list")] = agents(*([agent(9, state)] if state else []))

    def states(self):
        from bosun.cli import coordinator, tick
        orchs = mock.Mock()
        orchs.of.return_value = self.orca()
        listed = statuses_of(self.orca())
        return coordinator.recorded_status(self.coord, listed), tick.coordinator_state(self.coord, orchs)[0]

    def test_the_coordinators_terminal_is_listed(self):
        self.shows(terminal(9))
        self.assertEqual(self.states(), (AgentStatus.WORKING, "working"))

    def test_a_reissued_handle_still_shows_the_coordinator_live(self):
        for name, row, state, want in (
                ("working", {**terminal(9), "handle": "term_new"}, "working", (AgentStatus.WORKING, "working")),
                ("idle", {**terminal(9), "handle": "term_new"}, None, (AgentStatus.IDLE, "idle")),
                ("exited", {**terminal(9, connected=False, exitCause={"kind": "exit"}), "handle": "term_new"},
                 None, (AgentStatus.EXITED, "gone"))):
            with self.subTest(name):
                self.shows(terminal(1), row, state=state)
                self.assertEqual(self.states(), want)
                self.assertEqual(statuses_of(self.orca())["term_new"], want[0])

    def test_gone_when_neither_handle_nor_pty_is_listed(self):
        for name, row in (("nothing", terminal(1)), ("same pane, new pty", {**terminal(9), "handle": "term_new",
                                                                             "ptyId": "pty-new"})):
            with self.subTest(name):
                self.shows(row)
                self.assertEqual(self.states(), (None, "gone"))

    def test_no_recorded_pane_or_another_environment_is_not_matched(self):
        self.shows({**terminal(9), "handle": "term_new"})
        for name, coord in (("no pane recorded", {**self.coord, "address": "term_old"}),
                            ("another environment", {**self.coord, "environment": "box"}),
                            ("on a machine", {**self.coord, "address": "desk/term_9"})):
            with self.subTest(name):
                self.store.put_coordinator("orchard", coord)
                self.assertNotIn(coord["address"], statuses_of(self.orca()))

    def test_an_attached_coordinator_not_listed_stays_unknown(self):
        self.coord = {**self.coord, "address": "term_attached", "attached": True}
        self.store.put_coordinator("orchard", self.coord)
        self.shows(terminal(1))
        self.assertEqual(self.states(), (AgentStatus.UNKNOWN, "unknown"))


def statuses_of(orca):
    return {s.handle.address: s.status for s in orca.list()}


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
        patch = mock.patch.dict(os.environ, {"PATH": str(self.bin), "ORCA_PROGRAM": ""})
        patch.start()
        self.addCleanup(patch.stop)

    def stub(self, body, name="orca-ide"):
        path = self.bin / name
        path.write_text(f"#!{sys.executable}\n{body}\n")
        path.chmod(0o755)

    def test_list_through_the_stub(self):
        answers = {"terminal": ok({"terminals": [terminal(1)], "truncated": False}).stdout,
                   "agent": ok({"agents": [agent(1, "done")], "truncated": False}).stdout}
        for name in ("orca-ide", "orca-server"):
            with self.subTest(program=name):
                self.stub(f"import sys\nprint({answers!r}[sys.argv[1]])", name)
                self.assertEqual([s.status for s in OrcaOrchestrator().list()], [AgentStatus.DONE])
                (self.bin / name).unlink()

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
            with self.assertRaisesRegex(AssertionError, "would run the real orca-server"):
                OrcaOrchestrator().list()


if __name__ == "__main__":
    unittest.main()


DESK = ["--environment", "desk", "--json"]
WT = "/home/me/.local/share/bosun/worktrees/orchard/hka-3"  # the worktree the core made on desk
CLONE = "/home/me/.local/share/bosun/clones/orchard"


class Environments:
    """One Fake per `--environment`; `down` environments raise as a runner that times out does."""

    def __init__(self, **fakes):
        self.fakes, self.calls, self.down = fakes, [], set()

    def __call__(self, argv, timeout):
        self.calls.append(list(argv))
        environment = argv[argv.index("--environment") + 1]
        if environment in self.down:
            raise PortError(f"orca: `orca-ide {argv[1]} {argv[2]}` timed out")
        return self.fakes[environment](argv, timeout)

    def on(self, environment):
        return [c for c in self.calls if c[-3:] == ["--environment", environment, "--json"]]


class RemoteLaneTest(Guarded):
    """A lane whose spec names a machine: a paired Orca environment, `desk`, from a box whose own is local."""

    def setUp(self):
        super().setUp()
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.store = StateStore(tmp.name)
        env = mock.patch.dict(os.environ, {"ORCA_TERMINAL_HANDLE": "term_c"})
        env.start()
        self.addCleanup(env.stop)
        self.desk, self.local = running(), Fake([terminal(1)], [agent(1, "working")])
        self.fakes = Environments(local=self.local, desk=self.desk)
        self.now, self.slept = 0.0, []

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds

    def orca(self):
        return OrcaOrchestrator(self.fakes, sleep=self.sleep, store=self.store, clock=lambda: self.now)

    def lane(self, n, machine="desk"):
        lane = f"hka-{n}"
        address = f"{machine}/term_{n}" if machine else f"term_{n}"
        request = LaneRequest("orchard", lane, "builder", "standard", lane, parent=LaneHandle("c", "term_c"),
                              machine=machine)
        self.store.write_lane(LaneRecord(request, Workspace(Path(WT), lane, "main", machine=machine),
                                         LaneHandle(lane, address, machine), "started"))

    def test_spawn_makes_the_terminal_there_and_sends_the_task(self):
        handle = self.orca().spawn(spec(machine="desk", cwd=Path(WT)))
        self.assertEqual(handle, LaneHandle("hka-3", "desk/term_9", "desk"))
        command = command_of(self.desk)
        on = lambda call: [*call[:-3], *DESK]
        self.assertEqual(self.fakes.calls, [
            ["orca-ide", "terminal", "list", "--worktree", f"path:{WT}", "--limit", "10000", *DESK],
            on(create_call(command, cwd=WT)), on(WAIT), on(TERMINALS), on(AGENTS), on(send_call(TASK)),
            on(TERMINALS)])
        pane = json.loads((self.store.root / "orca" / "pane-desk%2Fterm_9.json").read_text())
        self.assertEqual(pane, {"ptyId": "pty-9", "tabId": "tab-9", "leafId": "leaf-9"},
                         "for stop's stale-handle check")

    def test_spawn_adds_the_clone_once_when_orca_there_does_not_know_the_worktree(self):
        self.desk.answers[("terminal", "create")] = [failed("selector_not_found"), created()]
        self.desk.answers[("repo", "add")] = ok({"repo": {"path": CLONE}})
        o = self.orca()
        with mock.patch.object(o, "run_command", return_value=CommandResult(0, f"{CLONE}/.git\n")) as run:
            handle = o.spawn(spec(machine="desk", cwd=Path(WT)))
        self.assertEqual(handle.address, "desk/term_9")
        run.assert_called_once_with("desk", ["git", "-C", WT, "rev-parse", "--path-format=absolute",
                                             "--git-common-dir"])
        self.assertIn(["orca-ide", "repo", "add", "--path", CLONE, *DESK], self.fakes.calls)
        self.assertEqual(len(self.desk.made("create")), 2)

    def test_a_worktree_orca_there_still_does_not_take_is_an_error(self):
        self.desk.answers[("terminal", "create")] = failed("selector_not_found")
        self.desk.answers[("repo", "add")] = ok({})
        o = self.orca()
        with mock.patch.object(o, "run_command", return_value=CommandResult(0, f"{CLONE}/.git\n")), \
                self.assertRaisesRegex(PortError, "Orca on desk does not take the worktree"):
            o.spawn(spec(machine="desk", cwd=Path(WT)))
        self.assertEqual(len(self.desk.made("create")), 2, "tried once more, not again and again")
        with mock.patch.object(o, "run_command", return_value=CommandResult(128, "fatal: not a git repository")), \
                self.assertRaisesRegex(PortError, "cannot add the clone of .* on desk: .*fatal: not a git"):
            o.spawn(spec(machine="desk", cwd=Path(WT)))

    def test_a_closed_tab_there_is_stopped(self):
        handle = self.orca().spawn(spec(machine="desk", cwd=Path(WT)))
        self.desk.answers[("terminal", "close")] = failed("terminal_handle_stale", "why")
        self.desk.answers[("terminal", "list")] = listing(terminal(1))
        self.orca().stop(handle)
        self.assertEqual(self.fakes.on("local"), [], "the stale-handle check lists desk, not this machine")
        self.desk.answers[("terminal", "list")] = listing({**terminal(9), "handle": "term_new"})
        with self.assertRaisesRegex(PortError, "terminal_handle_stale: why"):
            self.orca().stop(handle)  # runs on there under a new handle

    def test_a_clone_that_cannot_be_looked_up_is_not_taken_for_a_lost_create(self):
        self.desk.answers[("terminal", "create")] = failed("selector_not_found")
        o = self.orca()
        with mock.patch.object(o, "run_command", side_effect=PortError("orca: helper on desk timed out")), \
                self.assertRaises(PortError) as raised:
            o.spawn(spec(machine="desk", cwd=Path(WT)))
        self.assertEqual(raised.exception.reason,
                         f"orca: cannot add the clone of {WT} on desk: orca: helper on desk timed out")

    def test_the_clone_is_the_last_line_git_prints_there(self):
        self.desk.answers[("terminal", "create")] = [failed("selector_not_found"), created()]
        self.desk.answers[("repo", "add")] = ok({"repo": {"path": CLONE}})
        o = self.orca()
        out = CommandResult(0, f"warning: unable to access '/home/me/.config/git/attributes'\n{CLONE}/.git\n\n")
        with mock.patch.object(o, "run_command", return_value=out):
            o.spawn(spec(machine="desk", cwd=Path(WT)))
        self.assertIn(["orca-ide", "repo", "add", "--path", CLONE, *DESK], self.fakes.calls)

    def test_this_orcas_own_environment_is_not_another_machine(self):
        with self.assertRaisesRegex(PortError, "local is this Orca's own environment; open the lane without"):
            self.orca().spawn(spec(machine="local", cwd=Path(WT)))
        self.assertEqual(self.fakes.calls, [])

    def test_send_and_stop_go_to_the_terminal_there(self):
        handle = LaneHandle("hka-3", "desk/term_9", "desk")
        self.orca().send(handle, "hi")
        self.orca().stop(handle)
        self.assertEqual(self.fakes.calls, [[*send_call("hi")[:-3], *DESK],
                                            ["orca-ide", "terminal", "close", "--terminal", "term_9", "--tab", *DESK]])
        self.desk.answers[("terminal", "close")] = failed("terminal_not_found")
        self.orca().stop(handle)  # gone there: stopped

    def test_list_gives_the_terminals_there_by_machine(self):
        self.lane(9)
        got = {s.handle.address: (s.handle.machine, s.status) for s in self.orca().list()}
        self.assertEqual(got, {"term_1": (None, AgentStatus.WORKING), "desk/term_9": ("desk", AgentStatus.DONE)})

    def test_list_gives_the_lanes_of_a_machine_that_does_not_answer_as_unknown(self):
        self.lane(9)
        self.fakes.down.add("desk")
        got = {s.handle.address: s.status for s in self.orca().list()}
        self.assertEqual(got, {"term_1": AgentStatus.WORKING, "desk/term_9": AgentStatus.UNKNOWN})

    def test_next_event_reports_a_lane_there(self):
        self.lane(9)
        self.desk.answers[("agent", "list")] = agents(agent(9, "working"))
        self.assertIsNone(self.orca().next_event(0))
        self.desk.answers[("agent", "list")] = agents(agent(9, "done"))
        event = self.orca().next_event(0)
        self.assertEqual((event.kind, event.lane_id, dict(event.data)), ("lane.reported", "hka-9",
                                                                        {"address": "desk/term_9"}))
        self.assertEqual(self.fakes.on("local"), [], "only the environments the lanes are on are asked")

    def test_next_event_waits_on_the_only_lane_there(self):
        self.lane(9)
        self.desk.answers[("agent", "list")] = agents(agent(9, "working"))
        self.orca().next_event(5)
        waits = self.desk.made("wait")
        self.assertTrue(waits)
        self.assertEqual(waits[0][:5], ["orca-ide", "terminal", "wait", "--terminal", "term_9"])

    def test_a_machine_that_does_not_answer_gives_no_exited(self):
        self.lane(9)
        self.lane(1, machine=None)
        self.desk.answers[("agent", "list")] = agents(agent(9, "working"))
        self.assertIsNone(self.orca().next_event(0))
        self.fakes.down.add("desk")
        self.assertIsNone(self.orca().next_event(0))
        self.local.answers[("agent", "list")] = agents(agent(1, "done"))
        self.assertEqual(self.orca().next_event(0).lane_id, "hka-1", "the other lanes still report")
        self.assertIsNone(self.orca().next_event(0))
        self.fakes.down.discard("desk")
        self.desk.answers[("agent", "list")] = agents(agent(9, "done"))
        self.assertEqual(self.orca().next_event(0).kind, "lane.reported")
        self.desk.answers[("terminal", "list")] = listing()
        self.assertEqual(self.orca().next_event(0).kind, "lane.exited", "gone from a machine that answers")
