"""Compatibility imports for the former nrfutil-only stages.

The implementations now live in :mod:`embeint_htf_station.stages.programming`
and :mod:`embeint_htf_station.programming.backends.nordic`. Existing imports and
the ``firmware_flash``/``nrfutil_device_recover``/``nrfutil_reset`` stage kinds
keep working; ``firmware_flash`` now dispatches on the programmer's backend.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from embeint_htf_station.config import ProgrammerSettings, StageSettings
from embeint_htf_station.programming.backends.nordic import NrfutilBackend
from embeint_htf_station.programming.interface import ProgrammingError
from embeint_htf_station.programming.runner import CommandRunner, run_command
from embeint_htf_station.stages.base import StageLogger
from embeint_htf_station.stages.programming import (
    FirmwareFlashStage,
    NrfutilDeviceRecoverStage,
    NrfutilDeviceResetStage,
    program_request,
    required_value,
    resolve_programmer,
)


class NrfutilError(ProgrammingError):
    """Raised when an nrfutil stage is not configured correctly."""


async def _run_command(args: Sequence[str], logger: StageLogger) -> None:
    """Legacy helper: same streaming and timeout-safe termination, NrfutilError on failure."""
    try:
        await run_command(args, logger)
    except ProgrammingError as exc:
        raise NrfutilError(str(exc)) from exc


def _required_value(value: str | None, field_name: str) -> str:
    try:
        return required_value(value, field_name)
    except ProgrammingError as exc:
        raise NrfutilError(str(exc)) from exc

__all__ = [
    "CommandRunner",
    "FirmwareFlashStage",
    "NrfutilDeviceRecoverStage",
    "NrfutilDeviceResetStage",
    "NrfutilError",
]


def _resolve_programmer(
    settings: StageSettings, programmers: Mapping[str, ProgrammerSettings],
) -> ProgrammerSettings | None:
    """Legacy helper: J-Link programmers only, as before."""
    try:
        programmer = resolve_programmer(settings, programmers)
    except ProgrammingError as exc:
        raise NrfutilError(str(exc)) from exc
    if programmer is not None and programmer.kind != "jlink":
        raise NrfutilError(f"unsupported programmer kind for nrfutil: {programmer.kind}")
    return programmer


# The legacy helpers below only build strings, as before: they never validate
# the programmer (stages do that before anything runs).

def _describe_programmer(programmer: ProgrammerSettings | None) -> str:
    if programmer is None:
        return "using default nrfutil device selection"
    parts = [f"using programmer {programmer.name}", f"kind={programmer.kind}"]
    if programmer.serial_number is not None:
        parts.append(f"serial={programmer.serial_number}")
    if programmer.target_device:
        parts.append(f"target={programmer.target_device}")
    return ", ".join(parts)


def _nrfutil_device_command(args: Sequence[str], programmer: ProgrammerSettings | None) -> tuple[str, ...]:
    return NrfutilBackend(programmer, validate=False).device_command(args)


def _nrfutil_program_command(
    firmware_path: Path, settings: StageSettings, programmer: ProgrammerSettings | None,
) -> tuple[str, ...]:
    backend = NrfutilBackend(programmer, validate=False)
    try:
        return backend.program_command(program_request(settings, firmware_path, backend))
    except ProgrammingError as exc:
        raise NrfutilError(str(exc)) from exc
