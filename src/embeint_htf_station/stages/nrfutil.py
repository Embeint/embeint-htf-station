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


_run_command = run_command
_required_value = required_value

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
    return resolve_programmer(settings, programmers)


def _describe_programmer(programmer: ProgrammerSettings | None) -> str:
    return NrfutilBackend(programmer).describe()


def _nrfutil_device_command(args: Sequence[str], programmer: ProgrammerSettings | None) -> tuple[str, ...]:
    return NrfutilBackend(programmer).device_command(args)


def _nrfutil_program_command(
    firmware_path: Path, settings: StageSettings, programmer: ProgrammerSettings | None,
) -> tuple[str, ...]:
    backend = NrfutilBackend(programmer)
    return backend.program_command(program_request(settings, firmware_path, backend))
