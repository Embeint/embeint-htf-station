"""Explicit backend selection.

``programmer.backend`` names the backend. For compatibility, a programmer with
``kind: jlink`` and no backend selects Nordic nrfutil, and a stage with no
programmer uses nrfutil's default device selection, as before. No other
backend is ever inferred from a probe kind or target name.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping

from embeint_htf_station.config import ProgrammerSettings
from embeint_htf_station.programming.backends.espressif import EsptoolBackend
from embeint_htf_station.programming.backends.nordic import NrfutilBackend
from embeint_htf_station.programming.backends.nxp import BlhostBackend
from embeint_htf_station.programming.backends.openocd import OpenOcdBackend
from embeint_htf_station.programming.backends.stm32 import Stm32CubeProgrammerBackend
from embeint_htf_station.programming.interface import Capabilities, ProgrammingBackend, ProgrammingError
from embeint_htf_station.programming.runner import CommandRunner

BackendFactory = Callable[[ProgrammerSettings | None, CommandRunner | None], ProgrammingBackend]

_BUILTIN: dict[str, BackendFactory] = {
    NrfutilBackend.name: NrfutilBackend,
    Stm32CubeProgrammerBackend.name: Stm32CubeProgrammerBackend,
    EsptoolBackend.name: EsptoolBackend,
    BlhostBackend.name: BlhostBackend,
    OpenOcdBackend.name: OpenOcdBackend,
}
_REGISTERED: dict[str, BackendFactory] = {}


class InvalidBackendError(ProgrammingError, ValueError):
    """Station-supplied backends collide with a built-in name (also a ValueError)."""
LEGACY_BACKEND = NrfutilBackend.name


def register_backend(name: str, factory: BackendFactory) -> None:
    """Register a station-specific backend (another vendor tool or family)."""
    key = name.strip().lower()
    if not key or key in _BUILTIN:
        raise InvalidBackendError(f"cannot register programming backend {name!r}")
    _REGISTERED[key] = factory


def available_backends(extra: Mapping[str, BackendFactory] | None = None) -> dict[str, BackendFactory]:
    added = {key.strip().lower(): value for key, value in (extra or {}).items()}
    reserved = sorted(key for key in added if not key or key in _BUILTIN)
    if reserved:
        raise InvalidBackendError(
            f"programming backends cannot replace built-in backends: {', '.join(map(repr, reserved))}",
        )
    registered = sorted(key for key in added if key in _REGISTERED and added[key] is not _REGISTERED[key])
    if registered:
        raise InvalidBackendError(
            f"programming backends conflict with registered backends: {', '.join(map(repr, registered))}",
        )
    return {**_BUILTIN, **_REGISTERED, **added}


def builtin_capabilities() -> tuple[Capabilities, ...]:
    return tuple(factory.capabilities for factory in _BUILTIN.values())  # type: ignore[attr-defined]


def backend_name(programmer: ProgrammerSettings | None) -> str:
    if programmer is None:
        return LEGACY_BACKEND
    if programmer.backend:
        return programmer.backend.strip().lower()
    if programmer.kind.strip().lower() == "jlink":
        return LEGACY_BACKEND
    raise ProgrammingError(
        f"unsupported programmer kind for nrfutil: {programmer.kind}; "
        "set programmer backend to select a programming backend",
    )


def create_backend(
    programmer: ProgrammerSettings | None,
    runner: CommandRunner | None = None,
    backends: Mapping[str, BackendFactory] | None = None,
) -> ProgrammingBackend:
    name = backend_name(programmer)
    factories = available_backends(backends)
    factory = factories.get(name)
    if factory is None:
        raise ProgrammingError(f"unknown programming backend {name}; available: {', '.join(sorted(factories))}")
    return factory(programmer, runner)
