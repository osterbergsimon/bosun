"""The `lane-scope` Wrapper: each lane's agent in a systemd scope of its own, stopped at close (README.md)."""

from __future__ import annotations

import os
import subprocess
import sys
from dataclasses import replace

from bosun.errors import PortError
from bosun.model import LaneRequest, LaunchSpec, Workspace

API = {"Wrapper": 1}

STOP_TIME = 10  # seconds a lane's processes get between SIGTERM and SIGKILL
WAIT = 120  # seconds for one systemd command: a unit the lane made in its slice may take systemd's own 90 to stop
# Since systemd 254. Without the first it expands `$` in the agent's command; without the second the kernel
# killing one process for memory ends the whole lane.
MODERN = ("--expand-environment=no", "-p", "OOMPolicy=continue")


def _problem(*argv: str) -> str | None:
    """Run it; None when it worked, else why not."""
    try:
        done = subprocess.run(argv, stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=WAIT)
    except subprocess.TimeoutExpired:
        return f"{' '.join(argv)} did not finish in {WAIT} s"
    except OSError as e:
        return str(e)
    if done.returncode == 0:
        return None
    return " ".join(done.stderr.split()) or f"{' '.join(argv)} exited {done.returncode}"


class LaneScope:
    def __init__(self, project: str) -> None:
        self._project = project
        # Where the user manager's socket is, also for a caller or an orchestrator started without it.
        self._runtime = "XDG_RUNTIME_DIR=" + (os.environ.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}")
        self._unscoped: str | None = None  # why the lane being launched gets no scope
        self._said = False

    def prepare(self, request: LaneRequest, workspace: Workspace) -> None:
        """End what an earlier run of this lane left (its scope's name is used again), then try a scope."""
        if workspace.machine is None:
            self._unscoped = self._stop(request.lane_id) or _problem(*self._scope(request.lane_id, "-probe"), "true")

    def wrap(self, spec: LaunchSpec, request: LaneRequest, workspace: Workspace) -> LaunchSpec:
        why = f"it runs on {spec.machine}" if spec.machine else self._unscoped
        if why:
            self._warn(request.lane_id, why)
            return spec
        return replace(spec, argv=(*self._scope(request.lane_id), *spec.argv))

    def teardown(self, lane_id: str) -> None:
        why = self._stop(lane_id)
        if why and self._systemctl("show", "-p", "Version"):  # no user manager here, so the lane had no scope
            self._warn(lane_id, why)
        elif why:
            raise PortError(f"lane-scope: {self._unit(lane_id)}.slice may still run: {why}")

    def _unit(self, lane_id: str) -> str:
        """`-` nests slices (stopping a-b.slice stops a-b-c.slice), so within a name it becomes `:`, which
        neither a project's name nor a lane id can hold."""
        return "-".join(("bosun", self._project.replace("-", ":"), lane_id.replace("-", ":")))

    def _systemctl(self, *args: str) -> str | None:
        return _problem("env", self._runtime, "systemctl", "--user", *args)

    def _stop(self, lane_id: str) -> str | None:
        return self._systemctl("stop", f"{self._unit(lane_id)}.slice")

    def _scope(self, lane_id: str, suffix: str = "") -> tuple[str, ...]:
        """The command that becomes the program after it, in the lane's scope."""
        unit = self._unit(lane_id)
        modern = () if _problem("systemd-run", MODERN[0], "--version") else MODERN
        return ("env", self._runtime, "systemd-run", "--user", "--scope", "--collect", "--quiet", *modern,
                "-p", f"TimeoutStopSec={STOP_TIME}", f"--description=bosun lane {lane_id} of {self._project}",
                f"--unit={unit}{suffix}.scope", f"--slice={unit}.slice", "--")

    def _warn(self, lane_id: str, why: str) -> None:
        if not self._said:
            print(f"bosun: warning: lane-scope: no scope for lane {lane_id} ({why}): closing it ends "
                  "only its terminal", file=sys.stderr)
        self._said = True


def register(registry) -> None:
    registry.add_wrapper("lane-scope", LaneScope)
