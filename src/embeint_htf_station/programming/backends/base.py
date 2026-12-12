from __future__ import annotations

import asyncio
import tempfile
from collections.abc import Callable, Sequence
from pathlib import Path

from embeint_htf_station.config import ProgrammerSettings
from embeint_htf_station.programming import image as images
from embeint_htf_station.programming.interface import (
    Capabilities,
    CommandOutput,
    EraseMode,
    EraseRequiredError,
    MemoryRegion,
    Operation,
    ProgrammingError,
    ProgramRequest,
    UnsupportedOperationError,
    check_protected_regions,
    require_operation,
)
from embeint_htf_station.programming.runner import CommandRunner, run_command, run_with_timeout
from embeint_htf_station.stages.base import StageLogger


class CliBackend:
    """Shared plumbing for backends that drive a vendor command-line tool."""

    name = "cli"
    capabilities: Capabilities
    default_executable = ""
    #: Backends that write per-segment files parse every image before running.
    requires_segments = False
    #: Backends that implement programmer connect_under_reset (others reject it).
    supports_connect_under_reset = False

    def __init__(
        self, programmer: ProgrammerSettings | None, runner: CommandRunner | None = None, *, validate: bool = True,
    ) -> None:
        self.programmer = programmer
        self._runner = runner or run_command
        if validate:  # validate=False only builds command lines (legacy helpers); nothing runs
            self.validate_settings()

    # -- configuration -------------------------------------------------
    def validate_settings(self) -> None:
        """Reject incomplete probe/target selection before any tool runs."""
        if self.programmer is None:
            return
        if self.programmer.connect_under_reset and not self.supports_connect_under_reset:
            raise ProgrammingError(
                f"backend {self.name} does not implement connect_under_reset; remove it from programmer "
                f"{self.programmer.name}",
            )
        kind = self.programmer.kind.strip().lower()
        if kind not in self.capabilities.probe_kinds:
            kinds = ", ".join(sorted(self.capabilities.probe_kinds))
            raise ProgrammingError(
                f"backend {self.name} does not support programmer kind {self.programmer.kind}; expected: {kinds}",
            )

    @property
    def executable(self) -> str:
        return (self.programmer.executable if self.programmer and self.programmer.executable
                else self.default_executable)

    @property
    def timeout_seconds(self) -> float | None:
        return self.programmer.timeout_seconds if self.programmer is not None else 600.0

    def describe(self) -> str:
        if self.programmer is None:
            return f"using backend {self.name} with default device selection"
        parts = [f"using programmer {self.programmer.name}", f"backend={self.name}", f"kind={self.programmer.kind}"]
        for label, value in (
            ("serial", self.programmer.serial_number),
            ("target", self.programmer.target_device),
            ("port", self.programmer.port),
            ("usb", self.programmer.usb_id),
        ):
            if value not in (None, ""):
                parts.append(f"{label}={value}")
        return ", ".join(parts)

    # -- helpers -------------------------------------------------------
    async def _run(self, args: Sequence[str], logger: StageLogger) -> CommandOutput:
        return await run_with_timeout(self._runner, args, logger, self.timeout_seconds)

    def _check_program_request(self, request: ProgramRequest) -> tuple[images.Segment, ...] | None:
        """Validate a request before any command runs; returns parsed segments when available."""
        require_operation(self.capabilities, Operation.PROGRAM)
        if request.vendor_erase_mode is not None:
            raise ProgrammingError(
                f"chip_erase_mode is a Nordic nrfutil setting and is not supported by backend {self.name}; "
                "use erase_mode: none, touched_ranges or all",
            )
        if request.erase not in self.capabilities.program_erase_modes:
            if request.erase is EraseMode.NONE:
                raise EraseRequiredError(self.no_erase_message())
            supported = ", ".join(sorted(mode.value for mode in self.capabilities.program_erase_modes))
            raise UnsupportedOperationError(
                f"backend {self.name} does not support erase_mode {request.erase.value} while programming; "
                f"supported: {supported}",
            )
        if request.verify and not self.capabilities.supports(Operation.VERIFY):
            raise UnsupportedOperationError(f"backend {self.name} cannot verify; set verify: false explicitly")
        kind = images.suffix(request.image)
        if kind not in self.capabilities.image_suffixes:
            supported = ", ".join(sorted(self.capabilities.image_suffixes))
            raise ProgrammingError(f"backend {self.name} cannot program {request.image.name}; supported: {supported}")
        segments = None
        if request.load_address is not None and kind not in images.BIN_SUFFIXES:
            raise ProgrammingError(f"load_address only applies to raw .bin images, not {request.image.name}")
        if kind in images.BIN_SUFFIXES and request.load_address is None:
            raise ProgrammingError(f"raw binary {request.image.name} requires load_address")
        guarded = request.guarded_regions
        if guarded and request.erase is EraseMode.ALL:
            self.check_written_regions([], guarded, request.erase)  # refused whatever the image holds
        if self.requires_segments or guarded:
            try:
                segments = images.load_segments(request.image, request.load_address)
            except ProgrammingError as exc:
                if not guarded:
                    raise
                if self.requires_segments or request.protected_regions or request.erase is not EraseMode.NONE:
                    cause = ("protected_regions are configured" if request.protected_regions
                             else "ranges written earlier in this run are protected")
                    raise ProgrammingError(
                        f"{cause}, so {request.image.name} must be checked before writing, but it cannot be: {exc}",
                    ) from None
                segments = None  # only run-recorded regions and no erase: see ProgramRequest.recorded_regions
        if guarded and segments is not None:
            self.check_written_regions([segment.region for segment in segments], guarded, request.erase)
        return segments

    def check_written_regions(
        self, regions: Sequence[MemoryRegion], guarded: Sequence[MemoryRegion], erase: EraseMode,
    ) -> None:
        """Reject writes/erases touching ``guarded``; also used by provisioning before it reserves IDs."""
        check_protected_regions(regions, guarded, erase, self.erase_granularity(), self.name)

    async def _prepare(self, request: ProgramRequest, logger: StageLogger) -> tuple[images.Segment, ...] | None:
        """Run the request checks (which may parse a large image) off the event loop."""
        segments = await asyncio.to_thread(self._check_program_request, request)
        if segments is None and request.recorded_regions:
            names = ", ".join(region.describe() for region in request.recorded_regions)
            await logger.log(
                "warning",
                f"cannot read the address layout of {request.image.name}, so it is not checked against ranges "
                f"written earlier in this run ({names}); no erase is requested, so nothing else is erased",
            )
        return segments

    def erase_granularity(self) -> int | None:
        if self.capabilities.erase_granularity is not None:
            return self.capabilities.erase_granularity
        return self.programmer.flash_sector_size if self.programmer is not None else None

    def no_erase_message(self) -> str:
        return f"backend {self.name} cannot program without erasing; set erase_mode explicitly"

    def _require_standalone_erase(self, mode: EraseMode) -> None:
        require_operation(self.capabilities, Operation.ERASE)
        if mode not in self.capabilities.standalone_erase_modes:
            supported = ", ".join(sorted(m.value for m in self.capabilities.standalone_erase_modes)) or "none"
            raise UnsupportedOperationError(
                f"backend {self.name} does not support standalone erase_mode {mode.value}; supported: {supported}",
            )

    # -- default operation implementations ----------------------------
    async def program(self, request: ProgramRequest, logger: StageLogger) -> None:
        raise UnsupportedOperationError(f"backend {self.name} does not support program")

    async def erase(self, mode: EraseMode, logger: StageLogger) -> None:
        raise UnsupportedOperationError(f"backend {self.name} does not support erase")

    # Subclasses that support an operation override the method and call
    # _require() first; the defaults never report success without acting.
    def _require(self, operation: Operation) -> None:
        require_operation(self.capabilities, operation)

    async def recover(self, logger: StageLogger) -> None:
        self._require(Operation.RECOVER)
        raise UnsupportedOperationError(f"backend {self.name} declares recover but does not implement it")

    async def reset(self, logger: StageLogger) -> None:
        self._require(Operation.RESET)
        raise UnsupportedOperationError(f"backend {self.name} declares reset but does not implement it")

    async def read_memory(self, address: int, length: int, logger: StageLogger) -> bytes:
        require_operation(self.capabilities, Operation.READ_MEMORY)
        raise UnsupportedOperationError(f"backend {self.name} does not support read_memory")

    async def read_identity(self, logger: StageLogger) -> str:
        require_operation(self.capabilities, Operation.READ_IDENTITY)
        raise UnsupportedOperationError(f"backend {self.name} does not support read_identity")

    async def _read_to_file(
        self, args_for: Callable[[Path], Sequence[str]], address: int, length: int, logger: StageLogger,
    ) -> bytes:
        """Run a tool that dumps memory to a file and return its contents."""
        if length <= 0 or address < 0:
            raise ProgrammingError("read_memory requires a non-negative address and positive length")
        with tempfile.TemporaryDirectory(prefix="htf-read-") as directory:
            path = Path(directory) / "read.bin"
            await self._run(args_for(path), logger)
            if not path.exists():
                raise ProgrammingError(f"{self.name} did not produce read output")
            data = path.read_bytes()
        if len(data) != length:
            raise ProgrammingError(f"{self.name} returned {len(data)} bytes, expected {length}")
        return data

    async def _verify_by_readback(
        self, segments: Sequence[images.Segment], logger: StageLogger,
    ) -> None:
        for segment in segments:
            actual = await self.read_memory(segment.address, len(segment.data), logger)
            if len(actual) != len(segment.data):
                raise ProgrammingError(
                    f"verify read {len(actual)} bytes at 0x{segment.address:08X}, expected {len(segment.data)}",
                )
            if actual != segment.data:
                mismatch = next(index for index, (a, b) in enumerate(zip(actual, segment.data)) if a != b)
                raise ProgrammingError(
                    f"verify failed at 0x{segment.address + mismatch:08X}: "
                    f"read 0x{actual[mismatch]:02X}, expected 0x{segment.data[mismatch]:02X}",
                )
        await logger.log("info", f"verified {sum(len(s.data) for s in segments)} bytes by readback")

