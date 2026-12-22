"""`bosun-budget --tell` (README.md): at the stop step, tell the running lanes to push and stop.

Everything goes through `bosun` commands. Each lane and coordinator is told once per usage window."""

from __future__ import annotations

import json
import subprocess
import sys
from contextlib import nullcontext

from bosun.cli import core
from bosun.config import ConfigError
from bosun.errors import ApiMismatch, PortError
from bosun.fsutil import atomic_write, locked
from bosun.model import split_model
from bosun.state import StateStore, default_root

from . import RESET_JITTER, Reading, Settings

LANE_MESSAGE = (
    "Automatic message from bosun-budget: weekly usage is at the stop step. Commit and push your work in "
    "progress, write your report with status blocked and this as the reason, then stop. Do not start new work. "
    "If you had already written your final report, write that same report again, unchanged, and stop.")
COORDINATOR_MESSAGE = (
    "Automatic message from bosun-budget: the budget is at the stop step. Lanes were told to push and stop. "
    "Write your handover, open no lanes, and wait.")


def _bosun(*args: str) -> str:
    """Run one bosun command and give its output; RuntimeError with one line when it fails."""
    try:
        r = subprocess.run(["bosun", *args], capture_output=True, text=True, timeout=600)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise RuntimeError(str(e)) from None
    if r.returncode != 0:
        lines = r.stderr.strip().splitlines()
        raise RuntimeError(lines[-1] if lines else f"bosun exit {r.returncode}")
    return r.stdout


def _budget_applies(name: str, settings: Settings):
    """A test for project `name`'s `lane list` rows: does the budget apply to the lane's harness? The gate's
    rule: its model's, else its tier's; a harness that cannot be told counts."""
    repo, store = core.read_projects()[name], StateStore()
    try:
        cfg = core.load(repo)
        tiers = core.context(name, repo, cfg, store, core.make_registry(cfg), lenient=True)["tiers"]
    except (ConfigError, ApiMismatch, PortError, ValueError):
        tiers = {}
    default = core.default_harness_of(name, repo, store)

    def applies(row: dict) -> bool:
        if model := row.get("model"):  # `lane list` leaves the project's default harness off
            harness = split_model(model)[0] or default
        else:
            harness = split_model(tiers.get(row.get("tier")))[0]
        return not harness or harness in settings.harnesses

    return applies


def tell(settings: Settings, reading: Reading, project: str | None, dry_run: bool) -> int:
    try:
        projects = [core.resolve_project(project)[0]] if project else sorted(core.read_projects())
    except (core.CliError, ConfigError) as e:
        print(f"bosun-budget: {e}", file=sys.stderr)
        return 1
    stopped = [p for p in projects if settings.step(p, reading.weekly) == 4]
    if not stopped:
        print(f"weekly usage {reading.weekly}% is below the stop step: nothing to tell")
        return 0
    path = default_root() / "budget-tell.json"
    window = [reading.weekly_reset, reading.session_reset]
    failed = told = 0

    def fail(what: str, why: object) -> None:
        nonlocal failed
        failed += 1
        print(f"bosun-budget: {what}: {why}", file=sys.stderr)

    with nullcontext() if dry_run else locked(path):
        try:
            # target -> the window it was told in; entries of an earlier window are dropped
            sent = {k: v for k, v in json.loads(path.read_text()).items()
                    if all(abs(a - b) <= RESET_JITTER for a, b in zip(v, window, strict=True))}
        except (FileNotFoundError, ValueError, TypeError, AttributeError):
            sent = {}
        for name in stopped:
            try:
                rows = json.loads(_bosun("lane", "list", "--project", name, "--json"))
            except (RuntimeError, ValueError) as e:
                fail(f"cannot list the lanes of {name}", e)
                continue
            applies = _budget_applies(name, settings)
            for row in sorted(rows, key=lambda r: r["role"] == "coordinator"):  # the coordinator last
                lane_id = row["lane_id"]
                if row["role"] == "coordinator":
                    what, message = f"coordinator of {name}", COORDINATOR_MESSAGE
                    command = ("coordinator", "send", name, message)
                elif row["address"] and applies(row):
                    what, message = lane_id, LANE_MESSAGE
                    command = ("lane", "send", lane_id, message, "--project", name)
                else:
                    continue
                # the address is in the key: a new terminal under the same lane id has not been told
                key = f"{name}/{lane_id}@{row['address']}"
                if key in sent:
                    continue
                told += 1
                if dry_run:
                    print(f"would tell {what}: {message}")
                    continue
                try:
                    _bosun(*command)
                except RuntimeError as e:
                    fail(what, e)
                    continue
                print(f"told {what}")
                sent[key] = window
                atomic_write(path, json.dumps(sent))  # at once: a killed run must not send twice
    if not told and not failed:
        print("at the stop step: nothing new to tell")
    return 1 if failed else 0
