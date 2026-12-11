"""Hook: one JSON line per merged or closed lane, in <state root>/<project>/ledger.jsonl."""

from __future__ import annotations

import json
import os
import sys

from ..model import Event
from ..state import StateStore, check_name

KINDS = ("lane.merged", "lane.closed")


class Ledger:
    def __init__(self, store: StateStore, project: str) -> None:
        self.store = store
        self.project = project

    def on_event(self, event: Event) -> None:
        if event.kind not in KINDS:
            return
        try:
            d = self.store.root / check_name("project", self.project)
            d.mkdir(parents=True, exist_ok=True)
            line = json.dumps({"kind": event.kind, "lane_id": event.lane_id, "at": event.at,
                               "data": dict(event.data)}, separators=(",", ":"), default=str) + "\n"
            fd = os.open(d / "ledger.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)
        except Exception as e:  # hooks must not raise
            print(f"bosun ledger: {e}", file=sys.stderr)
