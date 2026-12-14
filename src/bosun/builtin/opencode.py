"""Harness for opencode: its full interactive TUI (`opencode`), never `run`, never `--auto`. That does
not make it ask: opencode's own permission config applies, and its default runs shell commands unprompted.

The full TUI reports working, idle and blocked through OpenCode's program status (OSC 7501) and its TUI
plugin host, which status-reporting orchestrators hook. `--standalone` gives the session its own server:
with the shared background service the agent's commands would run outside the lane's terminal, without its
environment or any wrapper. The root command has no `--model` flag in OpenCode 2.2.1, so the model is in a
per-lane config file named by `OPENCODE_CONFIG` (layered over the user's config, which stays intact; the
lane file's `model` key sets it).

There is no default model: it comes only from a tier's "opencode:<provider>/<model>". There is no
system prompt flag, so a persona leads the first message. The launch's `bosun.prompt_flag` label names
`--prompt`, the flag that takes that message in argv and submits it as the session opens.

A lane in a worktree of this machine reads its inbox: the session gets an id made here, and
`opencode_inbox.js`, placed in the worktree's `.opencode/plugins/`, queues each message in that session: the
agent sees it when its current turn ends, and the plugin then writes the message's seen marker
(`inbox_queues`). git is told to ignore that file in the repo's `info/exclude`. The id
is in argv, so an orchestrator with persona templates keeps one template per launch."""

from __future__ import annotations

import json
import subprocess
import uuid
from pathlib import Path
from typing import Mapping, Sequence

from ..errors import PortError
from ..model import LaneHandle, LaneRequest, LaunchSpec, Workspace
from ..ports import PROMPT_FLAG

INBOX_PLUGIN = Path(__file__).with_name("opencode_inbox.js")
EXCLUDE = ".opencode/plugins/bosun-inbox-*.js"
CONFIG_EXCLUDE = ".bosun/lanes/*/opencode.json"


def _plugin_path(lane_id: str) -> str:
    return EXCLUDE.replace("*", lane_id)


def _config_path(lane_id: str) -> str:
    return (Path(".bosun") / "lanes" / lane_id / "opencode.json").as_posix()


def _git(cwd: Path, *args: str) -> str | None:
    """git's output, or None when it cannot run there or says no."""
    try:
        done = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    return done.stdout.strip() if done.returncode == 0 else None


def _hide(worktree: Path, lane_id: str) -> bool:
    """Make git ignore the lane's plugin and config, through the repo's own `info/exclude` (never committed,
    shared by its worktrees): an untracked file would stop the close, or be committed. False when the plugin
    would still show, as under a `.gitignore` that re-includes it."""
    found = _git(worktree, "rev-parse", "--git-path", "info/exclude")
    if found is None:
        return False
    exclude = worktree / found
    try:
        text = exclude.read_bytes() if exclude.exists() else b""
        lines = text.splitlines()
        for pattern in (EXCLUDE, CONFIG_EXCLUDE):
            if pattern.encode() not in lines:
                exclude.parent.mkdir(parents=True, exist_ok=True)
                gap = b"\n" if text and not text.endswith(b"\n") else b""
                with exclude.open("ab") as out:
                    out.write(gap + pattern.encode() + b"\n")
                text = exclude.read_bytes()
                lines = text.splitlines()
    except OSError:
        return False
    return _git(worktree, "check-ignore", "-q", _plugin_path(lane_id)) is not None


class OpencodeHarness:
    # Its reader queues: a claimed message waits for the end of the agent's turn, and the plugin marks it
    # handed when queued, seen when OpenCode hands it to the agent, cancelled when it is taken off the queue.
    inbox_queues = True

    def __init__(self, tiers: Mapping[str, str] | None = None, extra_args: Sequence[str] = ()) -> None:
        self._table = dict(tiers or {})
        self._extra = tuple(extra_args)

    def requires(self) -> list[str]:
        """Optional: the programs `bosun doctor` checks for."""
        return ["opencode"]

    def tiers(self) -> dict[str, str]:
        out = {}
        for tier, entry in self._table.items():
            harness, _, model = entry.partition(":")
            if harness == "opencode" and model:
                out[tier] = model
        return out

    def inbox(self, request: LaneRequest, workspace: Workspace) -> bool:
        """Optional: whether the lane reads its inbox. The plugin that does is one of `launch`'s files, and
        none are placed in a main checkout: not for a lane without a worktree, nor for the coordinator. Nor
        where git could not be told to ignore it: on another machine, or see `_hide`."""
        if workspace.mode == "none" or request.role == "coordinator" or workspace.machine is not None:
            return False
        return _hide(workspace.path, request.lane_id)

    def launch(self, request: LaneRequest, persona: str, task: str, workspace: Workspace) -> LaunchSpec:
        if request.model is not None:
            harness, _, model = request.model.partition(":")
            if harness != "opencode" or not model:
                raise PortError(f"opencode: {request.model!r} is not an opencode model")
            provider, _, name = model.partition("/")
            if not (provider and name):
                raise PortError(f"opencode: {request.model!r} does not name a provider/model")
        else:
            entry = self._table.get(request.tier, "none")
            model = self.tiers().get(request.tier)
            if model is None:
                raise PortError(f"opencode: tier {request.tier!r} is mapped to {entry!r}, not an opencode model")
            provider, _, name = model.partition("/")
            if not (provider and name):
                raise PortError(f"opencode: tier {request.tier!r} is mapped to {entry!r}; "
                                f'name the model as "opencode:<provider>/<model>"')
        first = f"Read {request.brief} and do what it says." if request.brief else task
        if persona.strip():
            first = f"{persona.rstrip()}\n\n{first}"
        argv = ["opencode", "--standalone"]
        config_path = _config_path(request.lane_id)
        config = json.dumps({"model": model})
        files = {} if workspace.mode == "none" else {config_path: config}
        if self.inbox(request, workspace):
            session = f"ses_bosun_{uuid.uuid4().hex}"
            argv += ["--session", session]  # created if it does not exist
            inbox_config = json.dumps({"lane": request.lane_id, "session": session, "every": 1000,
                                       "patience": 30000})
            files[_plugin_path(request.lane_id)] = (
                INBOX_PLUGIN.read_text().replace("__BOSUN_CONFIG__", inbox_config))
        if workspace.machine is None and workspace.path.is_dir() and (
                workspace.mode == "none" or request.role == "coordinator"):
            # These launches do not place spec.files: the pipeline refuses them for the main checkout, and
            # coordinator start spawns directly. Write the lane's small, non-secret config here instead.
            try:
                target = workspace.path / config_path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(config)
            except OSError as e:
                raise PortError(f"opencode: cannot write lane config {config_path}: {e}") from None
            _hide(workspace.path, request.lane_id)
        env = {"OPENCODE_CONFIG": config_path}
        return LaunchSpec(argv=(*argv, *self._extra), cwd=workspace.path, env=env, name=request.lane_id,
                          files=files, machine=workspace.machine, task=first, parent=request.parent,
                          labels={PROMPT_FLAG: "--prompt"})

    def resume(self, handle: LaneHandle) -> LaunchSpec | None:
        # Not supported: the session id made at launch is not in the handle, and bosun records it nowhere else.
        return None
