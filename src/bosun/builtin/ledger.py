"""Hook: one JSON line per merged or closed lane, in <state root>/<project>/ledger.jsonl.

The line also says what ran the lane, as its `lane.started` event recorded it, and how many review
rounds the ratchet gave it (`review_rounds`); a field bosun does not know is left out."""

from __future__ import annotations

import json
import os
import sys

from ..model import Event
from ..state import StateStore, check_name

KINDS = ("lane.merged", "lane.closed")
RAN = ("role", "tier", "model", "persona_sha")  # copied from the lane's lane.started


class Ledger:
    def __init__(self, store: StateStore, project: str | None = None) -> None:
        self.store = store
        self.project = project  # fallback for events without data["project"]

    def on_event(self, event: Event) -> None:
        if event.kind not in KINDS:
            return
        try:
            project = event.data.get("project") or self.project
            if not project:
                raise ValueError(f"{event.kind} for {event.lane_id} names no project")
            d = self.store.root / check_name("project", str(project))
            d.mkdir(parents=True, exist_ok=True)
            data = dict(event.data)
            try:
                data.update(self._ran(str(project), event.lane_id))
            except Exception as e:  # an unreadable event log must not cost the line
                print(f"bosun ledger: {event.lane_id}: cannot read what ran it: {e}", file=sys.stderr)
            line = json.dumps({"kind": event.kind, "lane_id": event.lane_id, "at": event.at,
                               "data": data}, separators=(",", ":"), default=str) + "\n"
            fd = os.open(d / "ledger.jsonl", os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)
        except Exception as e:  # hooks must not raise
            print(f"bosun ledger: {e}", file=sys.stderr)

    def _ran(self, project: str, lane_id: str | None) -> dict[str, object]:
        found: dict[str, object] = {}
        for e, _ in self.store.read_events():
            if e.data.get("project") != project:
                continue
            if e.kind == "lane.started" and e.lane_id == lane_id:
                found = {k: e.data[k] for k in RAN if k in e.data}  # a reused lane id starts over
            elif e.kind == "ratchet.cycle" and e.data.get("lane") == lane_id:
                rounds = e.data.get("round")
                if isinstance(rounds, int) and rounds > found.get("review_rounds", 0):
                    found["review_rounds"] = rounds
        return found
