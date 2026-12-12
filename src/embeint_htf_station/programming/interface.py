"""Vendor-neutral MCU programming interface.

Stages orchestrate firmware resolution, logging and context outputs. Backends
translate one explicit operation into vendor tool invocations. Each operation is
separate: programming never implies an erase, and an erase never implies
recovery or unlocking.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol, runtime_checkable

from embeint_htf_station.stages.base import StageLogger


class Operation(StrEnum):
    PROGRAM = "program"
    ERASE = "erase"
    RECOVER = "recover"
    RESET = "reset"
    READ_MEMORY = "read_memory"
    #: Read the chip's factory hardware identity (e.g. ESP32 factory MAC).
    READ_IDENTITY = "read_identity"
    VERIFY = "verify"


class EraseMode(StrEnum):
    """Generic erase request attached to a programming operation.

    ``NONE`` is the default everywhere. Any erase must be requested explicitly.
    """

    NONE = "none"
    TOUCHED_RANGES = "touched_ranges"
    ALL = "all"


#: Erase unit assumed when neither the tool nor the programmer states one. It is
#: at least the largest flash sector of the supported families (STM32F7 256 KiB
#: sectors), so rounding to it over-approximates what a tool may erase.
CONSERVATIVE_ERASE_UNIT = 256 * 1024


class ProgrammingError(RuntimeError):
    """A programming operation failed or could not be prepared."""


class InvalidRegionError(ProgrammingError, ValueError):
    """A memory region is empty or negative (also a ValueError for existing callers)."""


class UnsupportedOperationError(ProgrammingError):
    """The selected backend cannot perform the requested operation."""


class EraseRequiredError(ProgrammingError):
    """The backend cannot honour a no-erase request without erasing."""


class ProgrammingTimeoutError(ProgrammingError):
    """A vendor tool did not finish within the configured timeout."""


@dataclass(frozen=True)
class MemoryRegion:
    """A half-open address range ``[start, end)``."""

    start: int
    end: int
    name: str = ""

    def __post_init__(self) -> None:
        if self.start < 0 or self.end <= self.start:
            span = f"{'-' if self.start < 0 else ''}0x{abs(self.start):X}-{'-' if self.end < 0 else ''}0x{abs(self.end):X}"
            raise InvalidRegionError(f"invalid memory region {self.name} {span}".replace("  ", " "))

    @property
    def size(self) -> int:
        return self.end - self.start

    def overlaps(self, other: MemoryRegion) -> bool:
        return self.start < other.end and other.start < self.end

    def aligned(self, granularity: int) -> MemoryRegion:
        start = self.start - self.start % granularity
        end = -(-self.end // granularity) * granularity
        return MemoryRegion(start, end, self.name)

    def describe(self) -> str:
        label = f"{self.name} " if self.name else ""
        return f"{label}0x{self.start:08X}-0x{self.end:08X}"


@dataclass(frozen=True)
class Capabilities:
    """What a backend implements. Stages check this before running a tool."""

    backend: str
    vendor: str
    tool: str
    probe_kinds: frozenset[str]
    operations: frozenset[Operation]
    program_erase_modes: frozenset[EraseMode]
    standalone_erase_modes: frozenset[EraseMode]
    image_suffixes: frozenset[str]
    families: tuple[str, ...]
    #: Fixed erase granularity used by the tool for ``touched_ranges``.
    #: ``None`` means the tool chooses pages itself or the size is queried.
    erase_granularity: int | None = None
    notes: tuple[str, ...] = ()

    def supports(self, operation: Operation) -> bool:
        return operation in self.operations


@dataclass(frozen=True)
class ImageFile:
    """A file a vendor tool consumes, with a load address when it is raw binary."""

    path: Path
    address: int | None = None


@dataclass(frozen=True)
class ProgramRequest:
    image: Path
    erase: EraseMode = EraseMode.NONE
    verify: bool = True
    reset_after: bool = False
    load_address: int | None = None
    #: Configured ranges: the image must be readable so every write can be checked.
    protected_regions: tuple[MemoryRegion, ...] = ()
    #: Vendor-specific erase override, e.g. Nordic ``ERASE_CTRL_AP``.
    vendor_erase_mode: str | None = None
    #: Ranges written earlier in this run (e.g. by ``infuse_provisioning``). They
    #: are checked whenever the image layout can be read. An image whose layout
    #: cannot be read (an nRF91 modem or DFU ``.zip``) is still allowed with no
    #: erase, because nothing outside what the tool writes is erased.
    recorded_regions: tuple[MemoryRegion, ...] = ()

    @property
    def guarded_regions(self) -> tuple[MemoryRegion, ...]:
        return self.protected_regions + self.recorded_regions


@dataclass(frozen=True)
class CommandOutput:
    stdout: str = ""


@runtime_checkable
class ProgrammingBackend(Protocol):
    name: str
    capabilities: Capabilities

    def describe(self) -> str: ...
    async def program(self, request: ProgramRequest, logger: StageLogger) -> None: ...
    async def erase(self, mode: EraseMode, logger: StageLogger) -> None: ...
    async def recover(self, logger: StageLogger) -> None: ...
    async def reset(self, logger: StageLogger) -> None: ...
    async def read_memory(self, address: int, length: int, logger: StageLogger) -> bytes: ...
    async def read_identity(self, logger: StageLogger) -> str: ...


def require_operation(capabilities: Capabilities, operation: Operation) -> None:
    if not capabilities.supports(operation):
        supported = ", ".join(sorted(op.value for op in capabilities.operations))
        raise UnsupportedOperationError(
            f"backend {capabilities.backend} does not support {operation.value}; supported operations: {supported}",
        )


def check_protected_regions(
    image_regions: Sequence[MemoryRegion],
    protected: Sequence[MemoryRegion],
    erase: EraseMode,
    granularity: int | None,
    backend: str,
) -> None:
    """Reject programming that would write or erase a protected region.

    Called before any tool runs. ``granularity`` is the erase unit used for
    ``touched_ranges``; when unknown, :data:`CONSERVATIVE_ERASE_UNIT` is assumed.
    """
    if not protected:
        return
    if erase is EraseMode.ALL:
        names = ", ".join(region.describe() for region in protected)
        raise ProgrammingError(f"erase_mode all would erase protected regions: {names}")
    for region in image_regions:
        for guarded in protected:
            if region.overlaps(guarded):
                raise ProgrammingError(
                    f"firmware image writes {region.describe()}, overlapping protected region {guarded.describe()}",
                )
    if erase is EraseMode.TOUCHED_RANGES:
        # Tools that choose erase pages themselves may erase whole sectors around
        # each written range. Without a stated size, assume the conservative unit.
        unit = granularity or CONSERVATIVE_ERASE_UNIT
        source = f"{unit}-byte sectors" if granularity else (
            f"assumed {unit}-byte erase unit; set programmer flash_sector_size to the largest sector size for "
            f"backend {backend} to narrow this"
        )
        for region in image_regions:
            erased = region.aligned(unit)
            for guarded in protected:
                if erased.overlaps(guarded):
                    raise ProgrammingError(
                        f"touched-range erase of {erased.describe()} ({source}) "
                        f"would erase protected region {guarded.describe()}",
                    )
