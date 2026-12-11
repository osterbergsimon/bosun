"""Where implementations of the ports are registered by name, and extensions are loaded."""

from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Callable

from .errors import ApiMismatch
from .ports import API, PORTS


class Registry:
    def __init__(self) -> None:
        self._impls: dict[str, dict[str, Callable[..., object]]] = {port: {} for port in PORTS}

    def add(self, port: str, name: str, factory: Callable[..., object]) -> None:
        if port not in PORTS:
            raise KeyError(f"unknown port {port!r}; one of {', '.join(PORTS)}")
        if name in self._impls[port]:
            raise ValueError(f"{port} {name!r} is already registered")
        self._impls[port][name] = factory

    def add_wrapper(self, name: str, factory: Callable[..., object]) -> None:
        self.add("Wrapper", name, factory)

    def add_gate(self, name: str, factory: Callable[..., object]) -> None:
        self.add("Gate", name, factory)

    def add_hook(self, name: str, factory: Callable[..., object]) -> None:
        self.add("Hook", name, factory)

    def names(self, port: str) -> list[str]:
        return sorted(self._impls[port])

    def factory(self, port: str, name: str) -> Callable[..., object]:
        """The registered factory, uncalled (KeyError naming the known ones when missing)."""
        try:
            return self._impls[port][name]
        except KeyError:
            known = ", ".join(self.names(port)) or "none"
            raise KeyError(f"no {port} named {name!r} (registered: {known})") from None

    def create(self, port: str, name: str, **config: object) -> object:
        try:
            factory = self._impls[port][name]
        except KeyError:
            known = ", ".join(self.names(port)) or "none"
            raise KeyError(f"no {port} named {name!r} (registered: {known})") from None
        impl = factory(**config)
        if not isinstance(impl, PORTS[port]):
            raise TypeError(f"{port} {name!r} does not implement the {port} port")
        return impl

    def load_extension(self, module: str, path: str | Path | None = None) -> None:
        """Import an extension module and call its register(registry). Its API dict must match ours."""
        if path is not None:
            p = str(Path(path).expanduser())
            if p not in sys.path:
                sys.path.insert(0, p)
        mod = importlib.import_module(module)
        declared = getattr(mod, "API", None)
        if not isinstance(declared, dict) or not declared:
            raise ApiMismatch(f"extension {module!r} declares no API dict")
        for port, version in declared.items():
            if API.get(port) != version:
                raise ApiMismatch(
                    f"extension {module!r} implements {port} v{version}; bosun speaks v{API.get(port)}"
                )
        register = getattr(mod, "register", None)
        if not callable(register):
            raise ApiMismatch(f"extension {module!r} has no register(registry)")
        register(self)
