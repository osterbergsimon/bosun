"""bosun's launcher for an opencode lane: what runs in the lane terminal. Standard library only, one file, so
it can be copied to where the lane runs.

    opencode_launcher.py --model <provider/model> [--first-look S] [--grace S] --
        opencode ... --session <id> ... [--prompt <message>]

The interface takes no `--model`, so the model goes in `OPENCODE_CONFIG_CONTENT`, the config document that
outranks the user's global and project files. The launcher takes the one it inherited, if any, adds the model
(`model`, and the model of the `build` agent and, when the document defines it, of its `default_agent`), keeps
every other key and starts opencode with it. The document may hold the user's secrets: it stays in the environment, never
on a command line or in a message.

OpenCode has been seen to start a session on another model all the same, so the launcher then looks at what
the session runs (`opencode session export`, until its first answer) and stops opencode when it is not the
lane's model. When it never sees a model (another OpenCode's `export` may answer differently) it stops
looking after some minutes and says so.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import termios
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


def stop(child: subprocess.Popen, grace: float = GRACE) -> None:
    ignore_stops()  # a second one must not cut this short and leave opencode running
    if child.poll() is not None:
        return
    child.terminate()
    try:
        child.wait(grace)
    except subprocess.TimeoutExpired:
        child.kill()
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


def parse(argv: list[str]) -> tuple[str, list[str], float, float] | None:
    """Parse `--model M [--first-look S] [--grace S] -- command...`; None when it does not fit."""
    if len(argv) < 4 or argv[0] != "--model":
        return None
    model, first_look, grace, i = argv[1], FIRST_LOOK, GRACE, 2
    while i < len(argv) and argv[i] != "--":
        if i + 1 >= len(argv) or argv[i] not in ("--first-look", "--grace"):
            return None
        try:
            seconds = float(argv[i + 1])
        except ValueError:
            return None
        if argv[i] == "--first-look":
            first_look = seconds
        else:
            grace = seconds
        i += 2
    if i >= len(argv) or "--session" not in argv[i + 1:-1]:
        return None
    return model, argv[i + 1:], first_look, grace


def main(argv: list[str]) -> int:
    parsed = parse(argv)
    if parsed is None:
        print("usage: opencode_launcher.py --model <provider/model> [--first-look S] [--grace S] -- opencode ... "
              "--session <id> ...", file=sys.stderr)
        return 2
    model, command, first_look, grace = parsed
    session = command[command.index("--session") + 1]
    try:
        env = {**os.environ, ENV: merged(os.environ.get(ENV), model)}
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
    # The terminal sends these to opencode too; it decides. A handler, not SIG_IGN, which it would inherit.
    signal.signal(signal.SIGINT, lambda *_: None)
    signal.signal(signal.SIGQUIT, lambda *_: None)
    try:
        child = subprocess.Popen(command, env=env)
    except OSError as e:
        print(f"bosun: could not start opencode: {e}", file=sys.stderr)
        return 127
    unverified = []

    def give_up():
        unverified.append(True)
        leave_trace(Path(__file__))

    try:
        wrong = watch(child, session, model, give_up, first_look=first_look)
    finally:
        stop(child, grace)
    if wrong is None:
        if unverified:
            print(f"bosun: {UNVERIFIED}", file=sys.stderr)
        code = child.returncode
        return code if code >= 0 else 128 - code
    restore(saved)
    print(f"\x1b]7501;state=error:app=opencode\x1b\\bosun: stopped this lane: opencode ran {wrong}, not the "
          f"lane's model {model}. Open the lane again; if it happens every time, an agent in your or the "
          f"project's opencode config (`default_agent`) names its own model.", flush=True)
    return 3


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
