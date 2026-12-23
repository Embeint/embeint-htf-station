"""NXP backend using SPSDK ``blhost`` against the MCU ROM bootloader (ISP).

Source: SPSDK blhost documentation. ``write-memory`` treats files as binary and
"any flash sector written to must be previously erased"; it never erases. This
backend therefore honours ``erase_mode: none`` exactly (writing non-erased flash
fails), and only erases through explicit ``flash-erase-region`` or
``flash-erase-all`` commands.

Scope: internal flash (memory ID 0) of LPC55S0x/S1x/S2x/S6x and MCX N94x/N54x
through the ROM bootloader over UART (``kind: serial``) or USB-HID
(``kind: usb``). i.MX RT FlexSPI boot devices, MCX A/W and KW families (which
use different property tags), LinkServer/pyOCD debug-probe flows and secure
provisioning (SB files, keys, PFR/CMPA) are not covered. Other NXP tools can be
added as separate backends through the registry.
"""
from __future__ import annotations

import json
import tempfile
from dataclasses import replace
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from embeint_htf_station.programming import image as images
from embeint_htf_station.programming.backends.base import CliBackend
from embeint_htf_station.programming.interface import (
    Capabilities,
    EraseMode,
    MemoryRegion,
    Operation,
    ProgramRequest,
    ProgrammingError,
    check_protected_regions,
)
from embeint_htf_station.stages.base import StageLogger

SUPPORTED_FAMILY_PREFIXES = ("lpc55s0", "lpc55s1", "lpc55s2", "lpc55s6", "mcxn94", "mcxn54")
FLASH_SECTOR_SIZE_TAG = 5
#: Flash program unit per family: LPC55Sxx programs 512-byte pages, MCX N
#: 128-byte pages, each once per erase (ECC). Writes are padded to whole pages
#: with erased 0xFF and segments sharing a page become one write. Bench-check.
FLASH_PAGE_SIZES = {"lpc55s": 512, "mcxn": 128}

CAPABILITIES = Capabilities(
    backend="blhost",
    vendor="NXP",
    tool="blhost (SPSDK)",
    probe_kinds=frozenset({"serial", "usb"}),
    operations=frozenset({
        Operation.PROGRAM, Operation.ERASE, Operation.RESET, Operation.READ_MEMORY, Operation.VERIFY,
    }),
    program_erase_modes=frozenset(EraseMode),
    standalone_erase_modes=frozenset({EraseMode.ALL}),
    image_suffixes=frozenset({".bin", ".hex"}),
    families=("LPC55S0x", "LPC55S1x", "LPC55S2x", "LPC55S6x", "MCX N94x", "MCX N54x"),
    notes=(
        "write-memory never erases; touched_ranges erases sector-aligned regions with flash-erase-region.",
        "Sector size comes from programmer flash_sector_size or get-property 5 (flash-sector-size).",
        "verify reads each written segment back with read-memory and compares it.",
    ),
)


class BlhostBackend(CliBackend):
    name = "blhost"
    capabilities = CAPABILITIES
    requires_segments = True
    default_executable = "blhost"

    def check_written_regions(
        self, regions: Sequence[MemoryRegion], guarded: Sequence[MemoryRegion], erase: EraseMode,
    ) -> None:
        # program() writes whole pages, so check what it will really write.
        super().check_written_regions([region.aligned(self.page_size) for region in regions], guarded, erase)

    @property
    def page_size(self) -> int:
        target = (self.programmer.target_device or "").strip().lower() if self.programmer else ""
        return next(size for prefix, size in FLASH_PAGE_SIZES.items() if target.startswith(prefix))

    def validate_settings(self) -> None:
        if self.programmer is None:
            raise ProgrammingError("backend blhost requires a named programmer")
        super().validate_settings()
        kind = self.programmer.kind.strip().lower()
        if kind == "serial" and (not self.programmer.port or self.programmer.usb_id):
            raise ProgrammingError("backend blhost with kind serial requires port and no usb_id")
        if kind == "usb" and (not self.programmer.usb_id or self.programmer.port):
            raise ProgrammingError("backend blhost with kind usb requires usb_id (VID:PID or device path) and no port")
        target = (self.programmer.target_device or "").strip().lower()
        if not target.startswith(SUPPORTED_FAMILY_PREFIXES):
            raise ProgrammingError(
                "backend blhost requires target_device in a supported family: " + ", ".join(CAPABILITIES.families),
            )

    def base_args(self) -> list[str]:
        assert self.programmer is not None
        if self.programmer.kind.strip().lower() == "serial":
            link = ["-p", f"{self.programmer.port},{self.programmer.baud_rate or 57600}"]
        else:
            link = ["-u", str(self.programmer.usb_id)]
        return [self.executable, *link, "-j"]

    async def _command(self, args: Sequence[str], logger: StageLogger) -> dict[str, Any]:
        output = await self._run((*self.base_args(), *args), logger)
        return _parse_json(output.stdout, args[0])

    async def sector_size(self, logger: StageLogger) -> int:
        if self.programmer is not None and self.programmer.flash_sector_size:
            return self.programmer.flash_sector_size
        response = await self._command(("get-property", str(FLASH_SECTOR_SIZE_TAG), "0"), logger)
        values = response.get("response")
        if not isinstance(values, list) or not values or not isinstance(values[0], int) or values[0] <= 0 or values[0] & (values[0] - 1):
            raise ProgrammingError("blhost did not report a valid flash sector size")
        return values[0]

    async def program(self, request: ProgramRequest, logger: StageLogger) -> None:
        # Protected regions are checked below against the queried sector size;
        # every other field (including vendor_erase_mode) goes through the base checks.
        parsed = await self._prepare(replace(request, protected_regions=(), recorded_regions=()), logger)
        assert parsed is not None
        segments = images.align(parsed, self.page_size)
        regions = [segment.region for segment in segments]  # includes the 0xFF page padding
        granularity = None
        if request.erase is EraseMode.TOUCHED_RANGES:
            granularity = await self.sector_size(logger)  # read-only query
        check_protected_regions(regions, request.guarded_regions, request.erase, granularity, self.name)

        if request.erase is EraseMode.ALL:
            await self._command(("flash-erase-all",), logger)
        elif request.erase is EraseMode.TOUCHED_RANGES:
            assert granularity is not None
            for region in _merge([region.aligned(granularity) for region in regions]):
                await self._command(("flash-erase-region", f"0x{region.start:08X}", str(region.size)), logger)

        with tempfile.TemporaryDirectory(prefix="htf-blhost-") as directory:
            for item in images.write_segment_files(segments, Path(directory)):
                await self._command(("write-memory", f"0x{item.address:08X}", str(item.path)), logger)
        if request.verify:
            await self._verify_by_readback(segments, logger)
        if request.reset_after:
            await self._command(("reset",), logger)

    async def erase(self, mode: EraseMode, logger: StageLogger) -> None:
        self._require_standalone_erase(mode)
        await self._command(("flash-erase-all",), logger)

    async def reset(self, logger: StageLogger) -> None:
        self._require(Operation.RESET)
        await self._command(("reset",), logger)

    async def read_memory(self, address: int, length: int, logger: StageLogger) -> bytes:
        def command(path: Path) -> Sequence[str]:
            return (*self.base_args(), "read-memory", f"0x{address:08X}", str(length), str(path))

        return await self._read_to_file(command, address, length, logger)


def _merge(regions: list[MemoryRegion]) -> list[MemoryRegion]:
    merged: list[MemoryRegion] = []
    for region in sorted(regions, key=lambda item: item.start):
        if merged and region.start <= merged[-1].end:
            merged[-1] = MemoryRegion(merged[-1].start, max(merged[-1].end, region.end))
        else:
            merged.append(region)
    return merged


def _parse_json(stdout: str, command: str) -> dict[str, Any]:
    start, end = stdout.find("{"), stdout.rfind("}")
    if start < 0 or end < start:
        raise ProgrammingError(f"blhost {command} did not return JSON output")
    try:
        data = json.loads(stdout[start:end + 1])
    except json.JSONDecodeError:
        raise ProgrammingError(f"blhost {command} returned invalid JSON output") from None
    status = data.get("status", {}) if isinstance(data, dict) else {}
    if not isinstance(status, dict) or status.get("value") != 0:
        description = status.get("description", "unknown status") if isinstance(status, dict) else "unknown status"
        raise ProgrammingError(f"blhost {command} failed: {description}")
    return data
