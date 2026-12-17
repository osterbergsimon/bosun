"""The `bosun` command: one module per area, each with its own `register` for its subcommands.

`core` holds what they share. This module builds the parser, runs `main`, and re-exports the names
tests and the rest of bosun reach as `bosun.cli.<name>`.
"""
from __future__ import annotations

import argparse
import os
import shutil  # noqa: F401 - tests patch `cli.shutil.which`
import sys
import traceback
from typing import Sequence

from ..config import ConfigError
from ..errors import ApiMismatch, PortError
from . import coordinator, doctor, lane, lessons, project, ratchet, status, tick
from .brief import fill_brief  # noqa: F401
from .coordinator import caller_handle, cmd_coordinator_start  # noqa: F401
from .core import (EXIT_ERROR, EXIT_OK, ROOT, CliError, Orchestrators, Registry, StateStore, Workspace,  # noqa: F401
                   adapter_registry, build_ports, create, default_orchestrator,
                   lane_config, load, machine_defaults, optional, persona_loader,
                   projects_path, pull_base, read_projects, run_tool, warn)
from .lane import away_refusal, check_problems, derive_lane_id  # noqa: F401
from .ratchet import flush_owner_notices, settled  # noqa: F401
from .status import build_status, checks_of, pr_of, with_url  # noqa: F401
from .tick import tick_project  # noqa: F401


def parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="bosun", description="Run software projects with coding agents.")
    sub = ap.add_subparsers(dest="cmd", required=True, metavar="COMMAND")
    doctor.register(sub)
    status.register(sub)
    project.register(sub)
    coordinator.register(sub)
    lane.register(sub)
    lessons.register(sub)
    tick.register(ratchet.register(sub))
    return ap


def main(argv: Sequence[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        return args.fn(args)
    except PortError as e:
        return _fail(e.reason)
    except (ConfigError, ApiMismatch, CliError) as e:
        return _fail(str(e))
    except KeyboardInterrupt:
        return 130
    except Exception as e:  # noqa: BLE001 - agents get one line, never a traceback
        return _fail(f"internal error: {type(e).__name__}: {e} (BOSUN_DEBUG=1 shows the traceback)")


def _fail(message: str) -> int:
    if os.environ.get("BOSUN_DEBUG"):
        traceback.print_exc()
    print(f"bosun: {message}", file=sys.stderr)
    return EXIT_ERROR
