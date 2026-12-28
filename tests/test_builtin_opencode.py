import json
import os
import queue
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from bosun.builtin import opencode_launcher as launcher  # noqa: E402
from bosun.builtin import register_builtins  # noqa: E402
from bosun.builtin.git_worktree import GitWorktreeProvider  # noqa: E402
from bosun.builtin.opencode import LAUNCHER, SIMPLIFIER, SIMPLIFIER_LINE, OpencodeHarness  # noqa: E402
from bosun.errors import PortError  # noqa: E402
from bosun.model import LaneRequest, Workspace  # noqa: E402
from bosun.pipeline import _place_files, delivery_of  # noqa: E402
from bosun.ports import Harness  # noqa: E402
from bosun.registry import Registry  # noqa: E402
from support import git, seed_repo  # noqa: E402

TIERS = {"swift": "none", "standard": "claude:sonnet", "deep": "opencode:demo/big", "top": "opencode:big"}
LAUNCHER_FILE = ".bosun/lanes/D-1/opencode_launcher.py"
AGENT_FILE = ".opencode/agents/bosun-code-simplifier.md"


def temp_dir(case) -> Path:
    path = Path(tempfile.mkdtemp(prefix="bosun-oc-")).resolve()
    case.addCleanup(shutil.rmtree, path, True)
    return path


def temp_repo(case) -> Path:
    path = temp_dir(case)
    git(path, "init", "-q", "-b", "main")
    return path


def req(tier="deep", brief=None, role="builder"):
    return LaneRequest("demo", "D-1", role, tier, "D-1", brief)


def session_of(spec):
    return spec.argv[spec.argv.index("--session") + 1]


class OpencodeTest(unittest.TestCase):
    placed = ".bosun/lanes/D-1/opencode_launcher.py"

    def setUp(self):
        self.ws = Workspace(temp_repo(self), "b", "main")

    def command(self, spec):
        """What the launcher is told to start."""
        return spec.argv[spec.argv.index("--") + 1:]

    def test_registered_with_its_own_tiers_only(self):
        reg = Registry()
        register_builtins(reg)
        self.assertIs(reg.factory("Harness", "opencode"), OpencodeHarness)
        h = OpencodeHarness(TIERS)
        self.assertIsInstance(h, Harness)
        self.assertEqual(h.tiers(), {"deep": "demo/big", "top": "big"})
        self.assertEqual(h.requires(), ["opencode", "python3"])
        self.assertFalse(hasattr(h, "default_tiers"))  # no default model

    def test_a_lane_runs_the_full_interface_through_the_launcher_in_its_lane_folder(self):
        s = OpencodeHarness(TIERS).launch(req(), "", "do it", self.ws)
        self.assertEqual(s.argv, ("python3", str(self.ws.path / self.placed), "--model", "demo/big", "--",
                                  "opencode", "--standalone", "--session", session_of(s)))
        self.assertRegex(session_of(s), r"^ses_bosun_[0-9a-f]{32}$")
        self.assertEqual(s.files[self.placed], LAUNCHER.read_text())
        self.assertEqual((s.task, s.cwd, s.name), (f"do it\n\n{SIMPLIFIER_LINE}", self.ws.path, "D-1"))
        self.assertFalse(s.env)  # bosun sets no config variable; a herdr persona template refuses env
        self.assertNotIn("\n", " ".join(s.argv))  # a template command must fit on one line

    def test_in_the_main_checkout_no_file_is_placed_and_the_installed_launcher_runs(self):
        h = OpencodeHarness(TIERS)
        for request, ws in ((req(role="scout"), Workspace(self.ws.path, "", "main", mode="none")),
                            (req(role="coordinator"), Workspace(self.ws.path, "main", "main"))):
            with self.subTest(request.role):
                s = h.launch(request, "", "do it", ws)
                self.assertEqual((s.argv[1], dict(s.files)), (str(LAUNCHER), {}))
                self.assertEqual(self.command(s)[:3], ("opencode", "--standalone", "--session"))
        self.assertEqual(git(self.ws.path, "status", "--porcelain"), "")  # nothing written there

    def test_on_another_machine_the_launcher_goes_with_the_lane(self):
        ws = Workspace(Path("/there/D-1"), "b", "main", machine="attic")
        s = OpencodeHarness(TIERS).launch(req(), "", "do it", ws)
        self.assertEqual((s.argv[1], list(s.files)), (f"/there/D-1/{self.placed}", [self.placed]))

    def test_the_users_config_content_is_nowhere_in_the_spec(self):
        user = '{"provider": {"demo": {"options": {"apiKey": "not-a-real-key"}}}}'
        with mock.patch.dict(os.environ, {"OPENCODE_CONFIG_CONTENT": user}):
            s = OpencodeHarness(TIERS).launch(req(), "be good", "do it", self.ws)
        self.assertFalse(s.env)
        self.assertNotIn("not-a-real-key", json.dumps([s.argv, dict(s.files), s.task, dict(s.labels)]))

    def test_persona_leads_the_first_message(self):
        s = OpencodeHarness(TIERS).launch(req(brief="/b.md"), "be good\n", "do it", self.ws)
        self.assertEqual(s.task, f"be good\n\nRead /b.md and do what it says.\n\n{SIMPLIFIER_LINE}")
        self.assertNotIn("be good\n", s.argv)

    def test_it_names_the_flag_that_takes_a_first_message(self):
        # The full TUI submits --prompt as the session opens; the orchestrator puts persona and task in argv
        # instead of waiting for a status and sending afterwards. It lands after "--", on opencode.
        s = OpencodeHarness(TIERS).launch(req(), "", "do it", self.ws)
        self.assertEqual(s.labels["bosun.prompt_flag"], "--prompt")

    def test_extra_args_go_to_opencode(self):
        s = OpencodeHarness(TIERS, extra_args=["--log-level", "warn"]).launch(req(), "", "x", self.ws)
        self.assertEqual(self.command(s)[-2:], ("--log-level", "warn"))

    def test_a_tier_without_a_provider_and_model_is_refused(self):
        for tier in ("top", "standard", "swift"):
            with self.subTest(tier=tier), self.assertRaisesRegex(PortError, f"opencode: tier '{tier}'"):
                OpencodeHarness(TIERS).launch(req(tier), "", "do it", self.ws)

    def test_model_override(self):
        h = OpencodeHarness(TIERS)
        r = LaneRequest("demo", "D-1", "builder", "swift", "D-1", model="opencode:demo/other")
        s = h.launch(r, "", "do it", self.ws)
        self.assertEqual(s.argv[2:4], ("--model", "demo/other"))
        for bad in ("opencode:big", "claude:opus"):
            with self.subTest(model=bad), self.assertRaises(PortError):
                h.launch(LaneRequest("demo", "D-1", "builder", "swift", "D-1", model=bad), "", "x", self.ws)


class MergeTest(unittest.TestCase):
    """What goes into OPENCODE_CONFIG_CONTENT."""

    def merge(self, document):
        return json.loads(launcher.merged(None if document is None else json.dumps(document), "demo/big"))

    def test_without_a_document_only_the_model_keys(self):
        want = {"model": "demo/big", "agents": {"build": {"model": "demo/big"}}}
        self.assertEqual(self.merge(None), want)
        self.assertEqual(json.loads(launcher.merged("  ", "demo/big")), want)

    def test_the_users_keys_stay_and_only_the_model_keys_change(self):
        user = {"permission": {"edit": "deny"}, "model": "user/own", "small_model": "user/small",
                "agents": {"build": {"system": "s", "model": "user/own"}, "plan": {"model": "user/plan"}}}
        self.assertEqual(self.merge(user), {**user, "model": "demo/big", "agents": {
            "build": {"system": "s", "model": "demo/big"}, "plan": {"model": "user/plan"}}})

    def test_the_default_agent_the_document_names_gets_the_model_too(self):
        got = self.merge({"default_agent": "rev", "agents": {"rev": {"system": "r"}}})
        self.assertEqual(got["agents"], {"rev": {"system": "r", "model": "demo/big"},
                                         "build": {"model": "demo/big"}})

    def test_an_agent_in_the_old_shape_is_changed_where_it_is(self):
        # A new "agents" entry would replace the whole "agent" or "mode" entry of the same name.
        user = {"agent": {"build": {"prompt": "p"}}, "mode": {"rev": {"prompt": "r"}}, "default_agent": "rev"}
        got = self.merge(user)
        self.assertEqual(got["agent"], {"build": {"prompt": "p", "model": "demo/big"}})
        self.assertEqual(got["mode"], {"rev": {"prompt": "r", "model": "demo/big"}})
        self.assertNotIn("agents", got)

    def test_the_entry_that_wins_is_the_one_changed(self):
        user = {"agents": {"build": {"a": 1}}, "mode": {"build": {"b": 2}}, "agent": {"build": {"c": 3}}}
        got = self.merge(user)
        self.assertEqual(got["agents"]["build"], {"a": 1, "model": "demo/big"})
        self.assertEqual((got["mode"], got["agent"]), (user["mode"], user["agent"]))

    def test_a_default_agent_the_document_does_not_define_is_not_made_up(self):
        # It would be a new primary agent without the permission rules of the one opencode falls back to.
        got = self.merge({"default_agent": "gone"})
        self.assertEqual(got["agents"], {"build": {"model": "demo/big"}})

    def test_non_ascii_text_stays_as_written(self):
        # opencode reads {file:...} references from the document's text, so an escaped path is another path.
        user = '{"permission": {"bash": "{file:/home/demo/\u00e9.txt}"}}'
        self.assertIn("{file:/home/demo/\u00e9.txt}", launcher.merged(user, "demo/big"))

    def test_text_that_cannot_go_into_the_environment_is_refused(self):
        with self.assertRaises(launcher.Refused):
            launcher.merged('{"k": "\\ud800"}', "demo/big")

    def test_a_document_that_cannot_be_merged_is_refused_without_quoting_it(self):
        for bad in ('{"apiKey": "not-a-real-key",', "[1]", '"text"', "null", '{"agents": "not-a-real-key"}',
                    '{"agents": {"build": "not-a-real-key"}}', '// comment\n{"k": "not-a-real-key"}'):
            with self.subTest(document=bad), self.assertRaises(launcher.Refused) as caught:
                launcher.merged(bad, "demo/big")
            self.assertNotIn("not-a-real-key", str(caught.exception))
            self.assertIsNone(caught.exception.__cause__)


def export(info=None, *answers):
    """A `session export` as OpenCode 2.2.1 prints it."""
    model = lambda name: {"providerID": name.partition("/")[0], "id": name.partition("/")[2], "variant": "default"}  # noqa: E731
    messages = [{"type": "user", "text": "hi"}] + [{"type": "assistant", "model": model(a)} for a in answers]
    return json.dumps({"info": {"id": "ses_x", **({"model": model(info)} if info else {})}, "messages": messages})


class SessionModelsTest(unittest.TestCase):
    def test_what_an_export_shows(self):
        self.assertEqual(launcher.session_models(export()), ([], False))
        self.assertEqual(launcher.session_models(export("demo/big")), (["demo/big"], False))
        self.assertEqual(launcher.session_models(export("demo/a/b", "demo/other", "demo/late")),
                         (["demo/a/b", "demo/other"], True))


# Stands in for `opencode`. `serve --stdio` is the private server: its catalog lists the model a user used
# last from the start and the lane's $OFFERED only from the third look on, as a provider that comes from the network
# does; it ends when its stdin closes. `session export` prints $EXPORT (absent: no such session yet). Otherwise it is the
# interface: it records its argv and environment in $CALLS, holds while $HOLD exists and exits with 7. With
# $STUBBORN there it ignores SIGTERM and SIGHUP. The server writes a line to stderr and starts a helper that
# runs until it is stopped, as an MCP server or a shell command it runs would.
FAKE = f"""#!{sys.executable}
import base64, http.server, json, os, signal, subprocess, sys, threading, time, urllib.request
def allowed(password):
    return "Basic " + base64.b64encode(f"opencode:{{password}}".encode()).decode()
if sys.argv[1] == "serve":
    if os.environ["OFFERED"] == "no server":
        sys.exit(1)
    password, looks = os.environ["OPENCODE_PASSWORD"], []
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            looks.append(self.path)
            names = ["user/recent"] + ([os.environ["OFFERED"]] if len(looks) > 2 else [])
            models = [dict(zip(("providerID", "id"), n.split("/", 1))) for n in names]
            ok = self.headers["Authorization"] == allowed(password) and self.path.startswith("/api/model")
            self.send_response(200 if ok else 401)
            self.end_headers()
            self.wfile.write(json.dumps({{"data": models if ok else []}}).encode())
        def log_message(self, *args):
            pass
    server = http.server.HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    helper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"], stdin=subprocess.DEVNULL)
    with open(os.environ["CALLS"] + ".server", "w") as f:
        json.dump({{"argv": sys.argv[1:], "content": os.environ.get("OPENCODE_CONFIG_CONTENT"), "pid": os.getpid(),
                   "helper": helper.pid}}, f)
    print("server log", file=sys.stderr, flush=True)
    print(json.dumps({{"url": f"http://127.0.0.1:{{server.server_port}}"}}), flush=True)
    sys.stdin.read()
    open(os.environ["CALLS"] + ".ended", "w").close()
    sys.exit(0)
if sys.argv[1:3] == ["session", "export"]:
    if not os.path.exists(os.environ["CALLS"]):  # no session to show before the stand-in has started
        sys.exit(1)
    try:
        print(open(os.environ["EXPORT"]).read())
    except OSError:
        sys.exit(1)
    sys.exit(0)
if os.path.exists(os.environ["STUBBORN"]):
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)
models = []
if "--server" in sys.argv:  # what the interface can choose from as it opens
    ask = urllib.request.Request(sys.argv[sys.argv.index("--server") + 1] + "/api/model",
                                 headers={{"Authorization": allowed(os.environ["OPENCODE_PASSWORD"])}})
    direct = urllib.request.build_opener(urllib.request.ProxyHandler({{}}))
    models = [m["providerID"] + "/" + m["id"] for m in json.load(direct.open(ask))["data"]]
with open(os.environ["CALLS"] + ".tmp", "w") as f:
    json.dump({{"models": models, "argv": sys.argv[1:], "content": os.environ.get("OPENCODE_CONFIG_CONTENT"), "pid": os.getpid()}}, f)
os.replace(os.environ["CALLS"] + ".tmp", os.environ["CALLS"])
while os.path.exists(os.environ["HOLD"]):
    time.sleep(0.02)
sys.exit(7)
"""


# The launcher with some of its constants changed. It leaves <marks>/looked once a look at the session showed
# a model, and <marks>/stopping once it ignores further stop signals.
WRAPPER = """import json, pathlib, sys
source, marks = sys.argv.pop(1), pathlib.Path(sys.argv.pop(1))
sys.path.insert(0, source)
import opencode_launcher as launcher
vars(launcher).update(json.loads(sys.argv.pop(1)))
look, ignore_stops = launcher.look, launcher.ignore_stops
def looked(*args):
    seen = look(*args)
    if seen[0]:
        (marks / "looked").touch()
    return seen
def ignoring():
    ignore_stops()
    (marks / "stopping").touch()
launcher.look, launcher.ignore_stops = looked, ignoring
sys.exit(launcher.main(sys.argv[1:]))
"""


class LauncherTest(unittest.TestCase):
    """The launcher as the lane terminal runs it, against the stand-in."""

    def setUp(self):
        self.tmp = temp_dir(self)
        fake = self.tmp / "bin" / "opencode"
        fake.parent.mkdir()
        fake.write_text(FAKE)
        fake.chmod(0o755)
        self.hold, self.calls, self.export = self.tmp / "hold", self.tmp / "calls", self.tmp / "export"

    def start(self, content=None, offered="demo/big", print_logs=None, **constants):
        env = {**os.environ, "PATH": f"{self.tmp / 'bin'}{os.pathsep}{os.environ['PATH']}",
               "CALLS": str(self.calls), "HOLD": str(self.hold), "EXPORT": str(self.export),
               "STUBBORN": str(self.tmp / "stubborn"), "OFFERED": offered,
               "http_proxy": "http://127.0.0.1:9"}  # a user's proxy must not get in the way of the local server
        env.pop("no_proxy", None)
        env.pop("OPENCODE_CONFIG_CONTENT", None)
        env.pop("OPENCODE_PRINT_LOGS", None)
        if print_logs is not None:
            env["OPENCODE_PRINT_LOGS"] = print_logs
        if content is not None:
            env["OPENCODE_CONFIG_CONTENT"] = content
        program = [str(LAUNCHER)]
        if constants:  # the same main() and argv, with shorter times
            program = ["-c", WRAPPER, str(LAUNCHER.parent), str(self.tmp), json.dumps(constants)]
        argv = [sys.executable, *program, "--model", "demo/big", "--", "opencode", "--standalone",
                "--session", "ses_x", "--prompt", "- be good"]
        proc = subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True)

        def end():
            self.hold.unlink(missing_ok=True)
            if proc.poll() is None:
                proc.communicate(timeout=20)
            proc.stdout.close()

        self.addCleanup(end)
        return proc

    def wait_for(self, path, why):
        end = time.monotonic() + 20
        while not path.exists():
            self.assertLess(time.monotonic(), end, why)
            time.sleep(0.02)

    def call(self):
        self.wait_for(self.calls, "opencode never started")
        return json.loads(self.calls.read_text())

    def test_opencode_gets_the_merged_document_and_its_exit_code_is_passed_on(self):
        proc = self.start('{"permission": {"edit": "deny"}}')
        out, _ = proc.communicate(timeout=20)
        self.assertEqual((proc.returncode, out), (7, ""))  # nothing is printed over the interface
        call = self.call()
        self.assertEqual(call["argv"][0], "--server")
        self.assertEqual(call["argv"][2:], ["--session", "ses_x", "--prompt", "- be good"])
        self.assertEqual(json.loads(call["content"]), {"permission": {"edit": "deny"}, "model": "demo/big",
                                                       "agents": {"build": {"model": "demo/big"}}})

    def server(self):
        return json.loads(Path(f"{self.calls}.server").read_text())

    def assert_gone(self, pid):
        with self.assertRaises(ProcessLookupError):
            os.kill(pid, 0)

    def test_the_interface_opens_only_once_the_server_offers_the_lanes_model(self):
        proc = self.start('{"shell": "sh"}')
        self.assertEqual(proc.wait(20), 7)
        self.assertIn("demo/big", self.call()["models"])
        server = self.server()
        self.assertEqual(server["argv"], ["serve", "--stdio", "--port", "0"])
        self.assertEqual(server["content"], self.call()["content"])  # the agent runs in the server
        self.assert_gone(server["pid"])

    def test_a_model_that_is_never_offered_starts_no_interface(self):
        proc = self.start(offered="demo/other", OFFER_WAIT=0.5)
        out, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("does not offer the lane's model demo/big", out)
        self.assertIn("\x1b]7501;state=error:app=opencode\x1b\\", out)
        self.assertFalse(self.calls.exists())
        self.assert_gone(self.server()["pid"])

    def assert_ends(self, pid):
        """`pid`, which is not the test's child, is gone within some seconds (its new parent reaps it)."""
        end = time.monotonic() + 10
        while True:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                return
            self.assertLess(time.monotonic(), end, f"process {pid} is still running")
            time.sleep(0.05)

    def end_helper(self):
        def kill():  # the server's helper, if the test leaves it running
            if not Path(f"{self.calls}.server").exists():
                return
            try:
                os.kill(self.server()["helper"], signal.SIGKILL)
            except ProcessLookupError:
                pass
        self.addCleanup(kill)

    def test_what_the_server_started_ends_with_it(self):
        # The server runs in its own session, so the terminal's signals and close do not reach what it starts.
        self.end_helper()
        proc = self.start()
        self.assertEqual(proc.wait(20), 7)
        self.assert_ends(self.server()["helper"])

    def test_what_the_server_started_ends_when_the_launcher_is_stopped_while_it_waits(self):
        self.end_helper()
        proc = self.start(offered="demo/other")
        self.wait_for(Path(f"{self.calls}.server"), "the server never started")
        proc.send_signal(signal.SIGTERM)
        self.assertEqual(proc.wait(20), 128 + signal.SIGTERM)
        self.assert_ends(self.server()["helper"])

    def test_the_server_log_shows_only_with_opencode_print_logs(self):
        for value, shown in (("1", True), ("true", True), (None, False), ("0", False)):
            with self.subTest(value=value):
                self.calls.unlink(missing_ok=True)
                self.end_helper()
                proc = self.start(print_logs=value)
                out, _ = proc.communicate(timeout=20)
                self.assertEqual(proc.returncode, 7)
                self.assertEqual("server log" in out, shown)

    def test_a_server_that_does_not_start_is_said(self):
        proc = self.start(offered="no server")
        out, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("its server did not start", out)
        self.assertFalse(self.calls.exists())

    def test_stopping_the_launcher_while_it_waits_stops_the_server(self):
        # SIGINT and SIGQUIT are what the terminal's ^C and ^\\ send before the interface is there to take them.
        for sig in (signal.SIGTERM, signal.SIGHUP, signal.SIGINT, signal.SIGQUIT):
            with self.subTest(sig=sig.name):
                Path(f"{self.calls}.server").unlink(missing_ok=True)
                self.end_helper()
                proc = self.start(offered="demo/other")
                self.wait_for(Path(f"{self.calls}.server"), "the server never started")
                time.sleep(0.2)
                pid = self.server()["pid"]
                proc.send_signal(sig)
                self.assertEqual(proc.wait(20), 128 + sig)
                self.assert_gone(pid)

    def test_the_server_ends_when_the_launcher_is_killed(self):
        self.hold.write_text("")
        proc = self.start()
        self.call()
        proc.kill()  # nothing of the launcher runs any more: only the closed stdin tells the server
        self.wait_for(Path(f"{self.calls}.ended"), "the server outlived the launcher")

    def test_a_long_wait_is_said_in_the_terminal(self):
        proc = self.start(offered="demo/other", OFFER_WAIT=1.0, SAY_WAIT=0.1)
        out, _ = proc.communicate(timeout=20)
        self.assertEqual(out.count("waiting for opencode to offer demo/big"), 1)

    def test_a_malformed_document_starts_nothing(self):
        proc = self.start('{"apiKey": "not-a-real-key"')
        out, _ = proc.communicate(timeout=20)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("opencode was not started", out)
        self.assertNotIn("not-a-real-key", out)
        self.assertFalse(self.calls.exists())

    def test_a_session_on_another_model_is_stopped(self):
        self.hold.write_text("")
        self.export.write_text(export("demo/big", "user/recent"))
        proc = self.start('{"apiKey": "not-a-real-key"}', FIRST_LOOK=0.1)
        out, _ = proc.communicate(timeout=30)
        self.assertEqual(proc.returncode, 3)
        self.assertIn("opencode ran user/recent, not the lane's model demo/big", out)
        self.assertIn("\x1b]7501;state=error:app=opencode\x1b\\", out)
        self.assertNotIn("not-a-real-key", out)
        with self.assertRaises(ProcessLookupError):
            os.kill(self.call()["pid"], 0)

    def test_a_session_on_the_lanes_model_goes_on(self):
        self.hold.write_text("")
        self.export.write_text(export("demo/big", "demo/big"))
        proc = self.start(FIRST_LOOK=0.1)
        self.call()
        self.wait_for(self.tmp / "looked", "no look showed the session's model")
        time.sleep(0.5)  # long enough to act on it
        self.assertIsNone(proc.poll())
        self.hold.unlink()
        self.assertEqual(proc.wait(20), 7)

    def test_a_second_signal_does_not_leave_a_slow_opencode_running(self):
        self.hold.write_text("")
        (self.tmp / "stubborn").write_text("")
        proc = self.start(GRACE=2.0)
        child = self.call()["pid"]
        proc.send_signal(signal.SIGHUP)
        self.wait_for(self.tmp / "stopping", "the launcher never began to stop")
        proc.send_signal(signal.SIGTERM)
        self.assertIsNone(proc.poll())  # the second signal met a launcher still stopping opencode
        self.assertEqual(proc.wait(20), 128 + signal.SIGHUP)
        with self.assertRaises(ProcessLookupError):
            os.kill(child, 0)

    def test_stopping_the_launcher_stops_opencode(self):
        for sig in (signal.SIGTERM, signal.SIGHUP):
            with self.subTest(sig=sig.name):
                self.calls.unlink(missing_ok=True)
                self.hold.write_text("")
                proc = self.start()
                child = self.call()["pid"]
                proc.send_signal(sig)
                self.assertEqual(proc.wait(20), 128 + sig)
                with self.assertRaises(ProcessLookupError):
                    os.kill(child, 0)


class StartServerTest(unittest.TestCase):
    def test_only_the_first_line_is_kept(self):
        program = temp_dir(self) / "opencode"
        program.write_text(f"#!{sys.executable}\nprint('first'); print('second'); print('third')\n")
        program.chmod(0o755)
        server, first = launcher.start_server(str(program), dict(os.environ))
        self.addCleanup(server.stdout.close)
        self.addCleanup(server.stdin.close)
        self.assertEqual(server.wait(20), 0)
        self.assertEqual(first.get(timeout=20), b"first\n")
        self.assertIsNone(first.get(timeout=20))  # the end
        time.sleep(0.1)
        self.assertTrue(first.empty())


class OffersTest(unittest.TestCase):
    """Looks at a server that does not answer as it should."""

    def serve(self, reply):
        """The address of a server that gives `reply` to each request, or never answers when it is None."""
        listener = socket.create_server(("127.0.0.1", 0))
        kept = []

        def run():
            while True:
                try:
                    conn, _ = listener.accept()
                except OSError:
                    return
                kept.append(conn)
                if reply is not None:
                    conn.recv(65536)
                    conn.sendall(reply)
                    conn.close()

        thread = threading.Thread(target=run, daemon=True)
        thread.start()

        def end():
            listener.shutdown(socket.SHUT_RDWR)
            listener.close()
            thread.join(5)
            for conn in kept:
                conn.close()

        self.addCleanup(end)
        return f"http://127.0.0.1:{listener.getsockname()[1]}"

    def test_a_malformed_or_cut_off_reply_is_not_an_offer(self):
        for reply in (b"garbage\r\n\r\n", b'HTTP/1.1 200 OK\r\nContent-Length: 99\r\n\r\n{"data"'):
            with self.subTest(reply):
                self.assertFalse(launcher.offers(self.serve(reply), "x", "demo/big", 5.0))

    def test_a_server_that_hangs_does_not_stretch_the_wait(self):
        first = queue.Queue()
        first.put(json.dumps({"url": self.serve(None)}))
        server = mock.Mock(**{"poll.return_value": None})
        start = time.monotonic()
        with mock.patch.object(launcher, "OFFER_WAIT", 0.5), self.assertRaises(launcher.Refused):
            launcher.wait_for_model(server, first, "x", "demo/big")
        self.assertLess(time.monotonic() - start, 5)


class UnverifiedTest(unittest.TestCase):
    def test_a_launcher_in_a_lane_folder_leaves_a_file_there(self):
        folder = temp_dir(self) / ".bosun" / "lanes" / "D-1"
        folder.mkdir(parents=True)
        launcher.leave_trace(folder / "opencode_launcher.py")
        self.assertIn("not verified", (folder / "model-unverified").read_text())

    def test_the_installed_launcher_writes_nothing(self):
        folder = temp_dir(self)
        launcher.leave_trace(folder / "opencode_launcher.py")
        self.assertEqual(list(folder.iterdir()), [])


class WatchTest(unittest.TestCase):
    """The looks at the session, without waiting between them."""

    class Child:
        args = ("opencode",)

        def __init__(self, looks):
            self.looks, self.waits = looks, []

        def wait(self, timeout=None):
            self.waits.append(timeout)
            if timeout is None or len(self.waits) > self.looks:
                return 0
            raise subprocess.TimeoutExpired(self.args, timeout)

    def watch(self, seen, model="demo/big"):
        child = self.Child(len(seen) + 1)
        self.unverified = []
        with mock.patch.object(launcher, "look", side_effect=list(seen)) as look:
            wrong = launcher.watch(child, "ses_x", model, lambda: self.unverified.append(True), first_look=2.0)
        return wrong, look.call_count, child.waits

    def test_it_looks_until_the_agent_answered_then_only_waits(self):
        seen = [([], False), (["demo/big"], False), (["demo/big", "demo/big"], True)]
        self.assertEqual(self.watch(seen), (None, 3, [2.0, 4.0, 8.0, None]))

    def test_it_gives_up_after_some_minutes_and_says_the_model_was_never_seen(self):
        wrong, looks, waits = self.watch([([], False)] * 40)
        self.assertIsNone(wrong)
        self.assertLess(looks, 20)
        self.assertGreaterEqual(sum(waits[:-1]), launcher.GIVE_UP)
        self.assertEqual((waits[-1], self.unverified), (None, [True]))  # then it only waits

    def test_a_model_seen_without_an_answer_is_not_reported_as_unverified(self):
        wrong, looks, waits = self.watch([(["demo/big"], False)] * 40)
        self.assertLess(looks, 20)
        self.assertEqual((waits[-1], self.unverified), (None, []))

    def test_another_model_is_returned_at_once(self):
        self.assertEqual(self.watch([(["user/recent"], False)])[0], "user/recent")

    def test_a_variant_is_not_a_mismatch(self):
        self.assertIsNone(self.watch([(["demo/big"], True)], "demo/big#high")[0])

    def test_a_program_that_cannot_say_is_not_a_mismatch(self):
        for broken in ("", "not json", "[]", '{"info": null}'):
            done = subprocess.CompletedProcess([], 0, broken, "")
            with self.subTest(broken), mock.patch.object(launcher.subprocess, "run", return_value=done):
                self.assertEqual(launcher.look("opencode", "ses_x"), ([], False))


class OpencodeSimplifierTest(unittest.TestCase):
    def setUp(self):
        self.ws = Workspace(temp_repo(self), "b", "main")

    def launch(self, role="builder", ws=None):
        return OpencodeHarness(TIERS).launch(req(role=role), "be good", "do it", ws or self.ws)

    def test_the_pre_pr_roles_get_the_subagent_and_one_line_naming_it(self):
        for role in ("builder", "frontend-builder", "team-lead"):
            with self.subTest(role):
                spec = self.launch(role)
                self.assertEqual(spec.files[AGENT_FILE], SIMPLIFIER.read_text())
                self.assertEqual(spec.task, f"be good\n\ndo it\n\n{SIMPLIFIER_LINE}")
        self.assertIn("bosun-code-simplifier", SIMPLIFIER_LINE)
        self.assertNotIn("\n", SIMPLIFIER_LINE)

    def test_git_ignores_the_placed_file(self):
        spec = self.launch()
        _place_files(spec.files, self.ws.path)
        self.assertTrue((self.ws.path / AGENT_FILE).is_file())
        self.assertNotIn(".opencode", git(self.ws.path, "status", "--porcelain", "--untracked-files=all"))
        self.launch()
        exclude = (self.ws.path / ".git" / "info" / "exclude").read_text().splitlines()
        self.assertEqual(exclude.count(AGENT_FILE), 1)

    def test_other_roles_remote_and_main_checkout_lanes_are_unchanged(self):
        cases = [(role, None) for role in ("reviewer", "scout", "debugger", "coordinator")]
        cases += [("builder", Workspace(Path("/there/D-1"), "b", "main", machine="attic")),
                  ("builder", Workspace(self.ws.path, "", "main", mode="none"))]
        for role, ws in cases:
            with self.subTest(role, ws=ws):
                spec = self.launch(role, ws)
                self.assertNotIn(AGENT_FILE, spec.files)
                self.assertEqual(spec.task, "be good\n\ndo it")

    def test_a_file_git_would_still_show_is_not_placed_nor_named(self):
        (self.ws.path / ".gitignore").write_text("!.opencode/agents/bosun-code-simplifier.md\n")
        spec = self.launch()
        self.assertNotIn(AGENT_FILE, spec.files)
        self.assertNotIn(SIMPLIFIER_LINE, spec.task)

    def test_the_agent_file_is_a_subagent_on_the_lanes_model_with_its_licence_notice(self):
        _, front, body = SIMPLIFIER.read_text().split("---\n", 2)
        keys = [line.partition(":")[0] for line in front.splitlines() if line and not line.startswith("#")]
        self.assertEqual(keys, ["description", "mode"])  # no model: it inherits the lane's
        self.assertIn("mode: subagent", front)
        self.assertIn("SPDX-License-Identifier: Apache-2.0", front)
        self.assertIn("Modified from", front)
        self.assertIn("AGENTS.md", body)
        self.assertNotIn("CLAUDE.md", body)
        root = Path(__file__).resolve().parents[1]
        self.assertIn(SIMPLIFIER.relative_to(root).as_posix(), (root / "THIRD_PARTY_NOTICES.md").read_text())
        self.assertIn("Apache License", (root / "LICENSES" / "Apache-2.0.txt").read_text())

    def test_doctor_says_it_is_bundled(self):
        self.assertIn("bundled", OpencodeHarness().simplifier())


class OpencodeInboxTest(unittest.TestCase):
    PLUGIN = ".opencode/plugins/bosun-inbox-D-1.js"

    def setUp(self):
        self.ws = Workspace(temp_repo(self), "b", "main")

    def test_a_lane_in_a_worktree_reads_its_inbox(self):
        h = OpencodeHarness(TIERS)
        for ws in (self.ws, Workspace(self.ws.path, "", "main", mode="commit", commit="0" * 40)):
            with self.subTest(mode=ws.mode):
                self.assertEqual(delivery_of(h, req(), ws), "inbox")
                spec = h.launch(req(), "", "do it", ws)
                self.assertEqual(list(spec.files), [LAUNCHER_FILE, self.PLUGIN, AGENT_FILE])
                self.assertIn(session_of(spec), spec.files[self.PLUGIN])
                self.assertFalse(spec.env)

    def test_each_launch_has_its_own_session(self):
        h = OpencodeHarness(TIERS)
        first, second = (session_of(h.launch(req(), "", "do it", self.ws)) for _ in range(2))
        self.assertTrue(first.startswith("ses_"))
        self.assertNotEqual(first, second)

    def test_where_no_file_is_placed_there_is_no_inbox(self):
        h = OpencodeHarness(TIERS)
        cases = {"no worktree": (req(), Workspace(Path("/r"), "", "main", mode="none")),
                 "coordinator": (req(role="coordinator"), self.ws),
                 "another machine": (req(), Workspace(self.ws.path, "b", "main", machine="attic")),
                 "not a git checkout": (req(), Workspace(Path("/nowhere/D-1"), "b", "main"))}
        for what, (request, ws) in cases.items():
            with self.subTest(what):
                self.assertEqual(delivery_of(h, request, ws), "terminal")
                spec = h.launch(request, "", "do it", ws)
                want = [] if what in ("no worktree", "coordinator") else [LAUNCHER_FILE]
                self.assertEqual(list(spec.files), want)  # the launcher, but no plugin
                self.assertFalse(spec.env)

    def test_its_reader_queues_so_a_lane_waits_for_the_seen_marker(self):
        from bosun.pipeline import queues_inbox
        self.assertTrue(queues_inbox(OpencodeHarness(TIERS)))
        self.assertIn(".seen", OpencodeHarness(TIERS).launch(req(), "", "do it", self.ws).files[self.PLUGIN])

    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_the_placed_plugin_claims_and_hands_over(self):
        tmp = temp_repo(self)
        spec = OpencodeHarness(TIERS).launch(req(), "", "do it", Workspace(tmp, "b", "main"))
        self.assertIn('"every": 1000', spec.files[self.PLUGIN])
        (tmp / "package.json").write_text('{"type": "module"}')
        self.assertIn('"patience": 30000', spec.files[self.PLUGIN])
        _place_files({k: v.replace('"every": 1000', '"every": 10').replace('"patience": 30000', '"patience": 100')
                      for k, v in spec.files.items()}, tmp)
        done = subprocess.run(
            ["node", "--test", str(Path(__file__).resolve().parent / "opencode_inbox.mjs")],
            env={**os.environ, "PLUGIN": str(tmp / self.PLUGIN), "SESSION": session_of(spec)},
            capture_output=True, text=True, timeout=120, check=False)
        self.assertEqual(done.returncode, 0, done.stdout + done.stderr)


class OpencodePluginInGitTest(unittest.TestCase):
    """The placed plugin in a real worktree: git never sees it, whether or not OpenCode ever loads it."""

    def worktree(self, ignore=None):
        tmp = temp_dir(self)
        files = {"f": "1", **({} if ignore is None else {".opencode/plugins/.gitignore": ignore})}
        clone = seed_repo(tmp, "clone", origin="origin.git", files=files, upstream=False)
        provider = GitWorktreeProvider(clone, root=tmp / "wt")
        return clone, provider, provider.create(req())

    def open(self, ws):
        h = OpencodeHarness(TIERS)
        spec = h.launch(req(), "", "do it", ws)
        (ws.path / ".bosun/lanes").mkdir(parents=True, exist_ok=True)
        (ws.path / ".bosun/lanes/.gitignore").write_text("*\n")  # as `lane open` does with the brief
        _place_files(spec.files, ws.path)
        return delivery_of(h, req(), ws), spec

    def test_git_never_sees_the_plugin_and_the_close_needs_no_force(self):
        for what, ignore in (("no .gitignore", None), ("the repo's own .gitignore", "node_modules\n")):
            with self.subTest(what):
                _, provider, ws = self.worktree(ignore)
                delivery, spec = self.open(ws)
                self.assertEqual((delivery, len(spec.files)), ("inbox", 3))
                self.assertEqual(git(ws.path, "status", "--porcelain", "--untracked-files=all"), "")
                git(ws.path, "add", "-A")
                self.assertEqual(git(ws.path, "diff", "--cached", "--name-only"), "")
                provider.remove(ws, force=False)
                self.assertFalse(ws.path.exists())

    def test_a_repo_whose_gitignore_shows_the_plugin_anyway_gets_no_inbox(self):
        _, provider, ws = self.worktree("!*.js\n")
        delivery, spec = self.open(ws)
        self.assertEqual((delivery, list(spec.files)), ("terminal", [LAUNCHER_FILE, AGENT_FILE]))
        provider.remove(ws, force=False)

    def test_the_exclude_line_is_added_once_and_keeps_what_is_there(self):
        clone, _, ws = self.worktree()
        exclude = clone / ".git/info/exclude"
        exclude.write_text("theirs")  # no newline at the end
        self.open(ws)
        self.open(ws)
        self.assertEqual(exclude.read_text(), f"theirs\n.opencode/plugins/bosun-inbox-*.js\n{AGENT_FILE}\n")


if __name__ == "__main__":
    unittest.main()
