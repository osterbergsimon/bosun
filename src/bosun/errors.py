"""Errors a port may raise. The CLI turns them into a clean message and an event."""


class PortError(Exception):
    """A port implementation could not do what was asked. `reason` is shown to the agent."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


class ApiMismatch(Exception):
    """An extension implements a port version the core does not speak."""
