"""bosun's launcher for an opencode lane: what runs in the lane terminal. Standard library only, one file, so
it can be copied to where the lane runs.

    opencode_launcher.py --model <provider/model> -- opencode --standalone --session <id> ... [--prompt <message>]

The interface takes no `--model`, so the model goes in `OPENCODE_CONFIG_CONTENT`, the config document that
outranks the user's global and project files. The launcher takes the one it inherited, if any, adds the model
(`model`, and the model of the `build` agent and, when the document defines it, of its `default_agent`), keeps
every other key and starts opencode with it. The document may hold the user's secrets: it stays in the environment, never
on a command line or in a message.

The interface sends the first message as soon as its server lists any model, and takes another one when the
lane's is not listed yet: a provider that comes with the user's OpenCode account is fetched over the network at
each start, about a second after the first models are there. So the launcher runs what `--standalone` would, a
private server (`opencode serve --stdio`, which ends when its stdin closes), waits until that offers the
lane's model and only then opens the interface on it (`--server`, in place of `--standalone`).

OpenCode has been seen to start a session on another model all the same, so the launcher then looks at what
the session runs (`opencode session export`, until its first answer) and stops opencode when it is not the
lane's model. When it never sees a model (another OpenCode's `export` may answer differently) it stops
looking after some minutes and says so.
"""

from __future__ import annotations

import base64
import http.client
import json
import os
import queue
import secrets
import signal
import subprocess
import sys
import termios
import threading
import time
import urllib.request
from pathlib import Path
from typing import Callable

ENV = "OPENCODE_CONFIG_CONTENT"
# Where a document may define an agent, the one OpenCode prefers first (`mode` and `agent` are the old
# names). Its entry there replaces the whole entry of the same name in a later one, so the model has to go
# into the entry that wins.
AGENT_KEYS = ("agents", "mode", "agent")
FIRST_LOOK = 2.0  # seconds before the first look at the session, doubling up to SLOW
SLOW = 30.0
EXPORT_TIMEOUT = 60.0
GIVE_UP = 300.0  # seconds of waiting between looks after which it stops looking
UNVERIFIED = "the lane's model was not verified: `opencode session export` showed no model for the session"
OFFER_WAIT = 60.0  # seconds the server gets to start and offer the lane's model
SAY_WAIT = 5.0  # seconds of that after which the terminal says what it waits for
OFFER_LOOK = 0.1  # seconds between looks at what it offers
FAILED = "\x1b]7501;state=error:app=opencode\x1b\\"  # the program status orchestrators read
GRACE = 5.0  # seconds opencode gets to end after SIGTERM
# Leave the alternate screen, show the cursor, end mouse, paste and focus reporting and the keyboard protocol.
RESTORE = "\x1b[<u\x1b[?1000l\x1b[?1002l\x1b[?1003l\x1b[?1006l\x1b[?2004l\x1b[?1004l\x1b[?1049l\x1b[?25h\x1b[0m"


class Refused(Exception):
    """Why opencode must not start. Never quotes the document."""


def merged(document: str | None, model: str) -> str:
    """The document to hand to opencode: `document` (the inherited one, or None) with `model` in it."""
    try:
        config = json.loads(document) if document and document.strip() else {}
    except ValueError as e:
        line = getattr(e, "lineno", "?")
        raise Refused(f"{ENV} is not valid JSON (line {line}); fix or unset it") from None
    if not isinstance(config, dict):
        raise Refused(f"{ENV} is not a JSON object; fix or unset it")
    for key in AGENT_KEYS:
        if key in config and not isinstance(config[key], dict):
            raise Refused(f'"{key}" in {ENV} is not an object; fix or unset it')
    config["model"] = model
    names = ["build"]
    default = config.get("default_agent")
    # Only an agent the document defines: an entry for any other name could make up an agent without the
    # permission rules of the one opencode falls back to. The session check covers the rest.
    if isinstance(default, str) and default != "build" and any(default in config.get(k, {}) for k in AGENT_KEYS):
        names.append(default)
    for name in names:
        key = next((k for k in AGENT_KEYS if name in config.get(k, {})), "agents")
        agent = config.setdefault(key, {}).get(name, {})
        if not isinstance(agent, dict):
            raise Refused(f"an agent in {ENV} is not an object; fix or unset it")
        config[key][name] = {**agent, "model": model}
    # Not escaped: opencode reads `{file:...}` references from the text, so a path must stay as written.
    text = json.dumps(config, ensure_ascii=False)
    try:
        text.encode("utf-8", "surrogateescape")
    except UnicodeEncodeError:
        raise Refused(f"{ENV} has a character that cannot be passed on (a lone surrogate); fix or unset it") from None
    return text


def start_server(program: str, env: dict[str, str]) -> tuple[subprocess.Popen, queue.Queue]:
    """The private server, as `--standalone` starts it, and where its first line will be (None: it ended)."""
    logs = env.get("OPENCODE_PRINT_LOGS", "").lower() in ("1", "true")  # as OpenCode reads it
    # Its own session: ^C and ^\ in the terminal reach the interface, which decides, not the server and what it
    # runs (MCP servers, language servers, shell commands). stop() ends that whole process group.
    server = subprocess.Popen([program, "serve", "--stdio", "--port", "0"], env=env, stdin=subprocess.PIPE,
                              stdout=subprocess.PIPE, stderr=None if logs else subprocess.DEVNULL,
                              start_new_session=True)
    first: queue.Queue = queue.Queue()

    def drain():  # to the end, so that the server never blocks on a full pipe
        for number, line in enumerate(server.stdout):
            if number == 0:
                first.put(line)
        first.put(None)

    threading.Thread(target=drain, daemon=True).start()
    return server, first


def offers(url: str, password: str, model: str, timeout: float) -> bool:
    """Whether the server lists `model` now."""
    login = base64.b64encode(f"opencode:{password}".encode()).decode()
    request = urllib.request.Request(f"{url.rstrip('/')}/api/model", headers={"Authorization": f"Basic {login}"})
    try:
        # No proxy: the server is on this machine.
        with urllib.request.build_opener(urllib.request.ProxyHandler({})).open(request, timeout=timeout) as answer:
            listed = json.load(answer)["data"]
        return any(f"{m['providerID']}/{m['id']}" == model for m in listed)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        return False


def wait_for_model(server: subprocess.Popen, first: queue.Queue, password: str, model: str) -> str:
    """The server's address, once it offers `model`."""
    end = time.monotonic() + OFFER_WAIT
    try:
        url = json.loads(first.get(timeout=OFFER_WAIT))["url"]
    except (queue.Empty, ValueError, KeyError, TypeError):
        raise Refused("its server did not start; run `opencode serve` to see why") from None
    while not offers(url, password, model.partition("#")[0], max(0.1, min(10.0, end - time.monotonic()))):
        if server.poll() is not None:
            raise Refused("its server ended while starting; run `opencode serve` to see why")
        if time.monotonic() > end:
            raise Refused(f"it does not offer the lane's model {model} (waited {OFFER_WAIT:.0f} s); see "
                          "`opencode models` and `opencode auth list`")
        time.sleep(OFFER_LOOK)
    return url


def session_models(export: str) -> tuple[list[str], bool]:
    """(the "provider/model" names a `session export` shows, whether the agent has answered)."""
    data = json.loads(export)
    found = [data["info"].get("model")]
    answered = [m.get("model") for m in data.get("messages", []) if m.get("type") == "assistant"]
    names = [f"{m['providerID']}/{m['id']}" for m in [*found, *answered[:1]] if m]
    return names, any(answered)


def look(program: str, session: str) -> tuple[list[str], bool]:
    """What the session runs now; ([], False) when that cannot be said yet."""
    try:
        done = subprocess.run([program, "session", "export", "--standalone", session], stdin=subprocess.DEVNULL,
                              capture_output=True, text=True, timeout=EXPORT_TIMEOUT, start_new_session=True,
                              check=False)
        return session_models(done.stdout) if done.returncode == 0 else ([], False)
    except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError, AttributeError):
        return [], False


def ignore_stops() -> None:
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGHUP, signal.SIG_IGN)


def leave_trace(script: Path) -> None:
    """Say in the lane folder, where the script sits in one, that the model was never seen. Nothing is
    printed now: it would land on the interface."""
    folder = script.parent
    if (folder.parent.name, folder.parent.parent.name) != ("lanes", ".bosun"):
        return
    try:
        (folder / "model-unverified").write_text(UNVERIFIED + "\n")
    except OSError:
        pass


def stop(child: subprocess.Popen, group: bool = False) -> None:
    """End `child`: SIGTERM, then SIGKILL after GRACE seconds. With `group`, the child leads its own process
    group and everything left in it is ended too, also after the child itself has."""
    ignore_stops()  # a second one must not cut this short and leave opencode running

    def running() -> bool:
        if child.poll() is None:
            return True
        if not group:
            return False
        try:
            os.killpg(child.pid, 0)  # the group's id is not reused while it has members
            return True
        except OSError:
            return False

    def send(number: int) -> None:
        try:
            if group:
                os.killpg(child.pid, number)
            else:
                child.send_signal(number)
        except ProcessLookupError:
            pass

    if not running():
        return
    send(signal.SIGTERM)
    end = time.monotonic() + GRACE
    while running() and time.monotonic() < end:
        time.sleep(0.05)
    if running():
        send(signal.SIGKILL)
    child.wait()


def restore(saved) -> None:
    """Put the terminal back after an interface that was stopped from outside."""
    if saved is None:
        return
    sys.stdout.write(RESTORE)
    sys.stdout.flush()
    try:
        termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, saved)
    except (termios.error, OSError):
        pass


def watch(child: subprocess.Popen, session: str, model: str, unverified: Callable[[], None],
          first_look: float = FIRST_LOOK) -> str | None:
    """Wait for opencode to end. Returns the model the session runs when it is not `model`, else None. Looks
    until the agent answered, or for GIVE_UP seconds; `unverified` is called when no model was seen by then."""
    delay, waited, checking, seen = first_look, 0.0, True, False
    while True:
        try:
            child.wait(delay if checking else None)
            return None
        except subprocess.TimeoutExpired:
            waited += delay
        names, answered = look(child.args[0], session)
        wrong = next((n for n in names if n != model.partition("#")[0]), None)
        if wrong:
            return wrong
        seen = seen or bool(names)
        checking = not answered and waited < GIVE_UP
        if not checking and not seen:
            unverified()
        delay = min(delay * 2, SLOW)


def main(argv: list[str]) -> int:
    if (len(argv) < 5 or argv[0] != "--model" or argv[2] != "--" or argv[4] != "--standalone"
            or "--session" not in argv[5:-1]):
        print("usage: opencode_launcher.py --model <provider/model> -- opencode --standalone --session <id> ...",
              file=sys.stderr)
        return 2
    model, program, rest = argv[1], argv[3], argv[5:]
    session = rest[rest.index("--session") + 1]
    password = secrets.token_urlsafe(32)
    try:
        env = {**os.environ, ENV: merged(os.environ.get(ENV), model), "OPENCODE_PASSWORD": password}
    except Refused as e:
        print(f"bosun: opencode was not started: {e}", file=sys.stderr)
        return 1
    try:
        saved = termios.tcgetattr(sys.stdin.fileno())
    except (termios.error, OSError, ValueError, AttributeError):
        saved = None

    def end(number, _frame):
        ignore_stops()
        raise SystemExit(128 + number)

    signal.signal(signal.SIGTERM, end)
    signal.signal(signal.SIGHUP, end)
    signal.signal(signal.SIGINT, end)  # these two until the interface is there
    signal.signal(signal.SIGQUIT, end)
    server = child = None
    unverified = []

    def give_up():
        unverified.append(True)
        leave_trace(Path(__file__))

    say = threading.Timer(SAY_WAIT, print, (f"bosun: waiting for opencode to offer {model}",), {"flush": True})
    say.daemon = True
    try:
        server, first = start_server(program, env)
        say.start()
        try:
            url = wait_for_model(server, first, password, model)
        finally:
            say.cancel()
            say.join()  # so that it never prints over the interface
        # The terminal sends these to opencode too; it decides. A handler, not SIG_IGN, which it would inherit.
        signal.signal(signal.SIGINT, lambda *_: None)
        signal.signal(signal.SIGQUIT, lambda *_: None)
        child = subprocess.Popen([program, "--server", url, *rest], env=env)
        wrong = watch(child, session, model, give_up, first_look=FIRST_LOOK)
    except Refused as e:
        print(f"{FAILED}bosun: opencode was not started: {e}", flush=True)
        return 3
    except OSError as e:
        print(f"bosun: could not start opencode: {e}", file=sys.stderr)
        return 127
    finally:
        if child is not None:
            stop(child)
        if server is not None:
            stop(server, group=True)
    if wrong is None:
        if unverified:
            print(f"bosun: {UNVERIFIED}", file=sys.stderr)
        code = child.returncode
        return code if code >= 0 else 128 - code
    restore(saved)
    print(f"{FAILED}bosun: stopped this lane: opencode ran {wrong}, not the "
          f"lane's model {model}. Open the lane again; if it happens every time, an agent in your or the "
          f"project's opencode config (`default_agent`) names its own model.", flush=True)
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
