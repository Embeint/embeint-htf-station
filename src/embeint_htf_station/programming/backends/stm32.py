"""ST STM32 backend using STM32CubeProgrammer CLI over ST-LINK SWD/JTAG.

Source: ST UM2237 (Rev 31). ``-w`` "is preceded by the erase operation" of the
sectors it programs, so a no-erase request adds ``--skipErase`` (UM2237 section
3.2.42, added in Rev 24 / STM32CubeProgrammer 2.16). Older CLIs without that
option are not supported for no-erase programming. Spelling and position follow
the UM2237 example (``-c port=swd --skipErase -d file``) and ST community
reports of it working; ST's 2.23 online docs print it lowercase. It is placed
before ``-w`` because the CLI runs commands in order.

Defence in depth: the option is not bench-verified yet, and a CLI that ignored
it would erase the sectors it writes. So with protected regions set, an
``erase_mode: none`` image is also checked as if its sectors were erased.

Scope: internal flash of STM32 MCUs supported by STM32CubeProgrammer through
ST-LINK. STM32MP MPUs, external loaders, bootloader (UART/USB DFU) interfaces
and option-byte provisioning are not part of this backend.
"""
from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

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

CAPABILITIES = Capabilities(
    backend="stm32cubeprogrammer",
    vendor="STMicroelectronics",
    tool="STM32_Programmer_CLI (STM32CubeProgrammer >= 2.16)",
    probe_kinds=frozenset({"stlink"}),
    operations=frozenset({
        Operation.PROGRAM, Operation.ERASE, Operation.RECOVER, Operation.RESET,
        Operation.READ_MEMORY, Operation.VERIFY,
    }),
    program_erase_modes=frozenset(EraseMode),
    standalone_erase_modes=frozenset({EraseMode.ALL}),
    image_suffixes=frozenset({".hex", ".bin", ".elf", ".srec", ".s19"}),
    families=("STM32 Cortex-M MCUs supported by STM32CubeProgrammer over ST-LINK (not STM32MP)",),
    notes=(
        "erase_mode none uses --skipErase; touched_ranges uses the tool's own pre-download sector erase.",
        "recover runs -rdu (RDP level 1 -> 0), which mass-erases flash on the device.",
        "serial_number (ST-LINK sn=) is required so multi-probe stations cannot select the wrong probe.",
    ),
)


class Stm32CubeProgrammerBackend(CliBackend):
    name = "stm32cubeprogrammer"
    capabilities = CAPABILITIES
    supports_connect_under_reset = True  # mode=UR
    default_executable = "STM32_Programmer_CLI"

    def validate_settings(self) -> None:
        if self.programmer is None:
            raise ProgrammingError("backend stm32cubeprogrammer requires a named programmer")
        super().validate_settings()
        if self.programmer.serial_number in (None, ""):
            raise ProgrammingError("backend stm32cubeprogrammer requires the ST-LINK serial_number")
        target = (self.programmer.target_device or "").strip().lower()
        if not target.startswith("stm32") or target.startswith("stm32mp"):
            raise ProgrammingError(
                "backend stm32cubeprogrammer requires target_device naming an STM32 MCU (e.g. stm32l476rg); "
                "STM32MP MPUs are not supported",
            )
        transport = (self.programmer.transport or "swd").lower()
        if transport not in {"swd", "jtag"}:
            raise ProgrammingError(f"backend stm32cubeprogrammer supports transport swd or jtag, not {transport}")

    def connect_args(self) -> list[str]:
        assert self.programmer is not None
        args = [f"port={(self.programmer.transport or 'swd').upper()}", f"sn={self.programmer.serial_number}"]
        if self.programmer.speed_khz is not None:
            args.append(f"freq={self.programmer.speed_khz}")
        if self.programmer.connect_under_reset:
            args.append("mode=UR")
        return [self.executable, "-c", *args]

    def program_command(self, request: ProgramRequest) -> tuple[str, ...]:
        command = self.connect_args()
        if request.erase is EraseMode.ALL:
            command.extend(("-e", "all"))
        elif request.erase is EraseMode.NONE:
            command.append("--skipErase")
        command.extend(("-w", str(request.image)))
        if request.load_address is not None:
            command.append(f"0x{request.load_address:08X}")
        if request.verify:
            command.append("-v")
        if request.reset_after:
            command.append("-rst")
        return tuple(command)

    def check_written_regions(
        self, regions: Sequence[MemoryRegion], guarded: Sequence[MemoryRegion], erase: EraseMode,
    ) -> None:
        super().check_written_regions(regions, guarded, erase)
        if erase is EraseMode.NONE and guarded:
            try:
                check_protected_regions(regions, guarded, EraseMode.TOUCHED_RANGES, self.erase_granularity(), self.name)
            except ProgrammingError as exc:
                raise ProgrammingError(
                    f"erase_mode none shares an erase sector with a protected region, and --skipErase is not "
                    f"bench-verified, so this is refused: {exc}",
                ) from None

    async def program(self, request: ProgramRequest, logger: StageLogger) -> None:
        await self._prepare(request, logger)
        await self._run(self.program_command(request), logger)

    async def erase(self, mode: EraseMode, logger: StageLogger) -> None:
        self._require_standalone_erase(mode)
        await self._run((*self.connect_args(), "-e", "all"), logger)

    async def recover(self, logger: StageLogger) -> None:
        self._require(Operation.RECOVER)
        await self._run((*self.connect_args(), "-rdu"), logger)

    async def reset(self, logger: StageLogger) -> None:
        self._require(Operation.RESET)
        await self._run((*self.connect_args(), "-rst"), logger)

    async def read_memory(self, address: int, length: int, logger: StageLogger) -> bytes:
        def command(path: Path) -> Sequence[str]:
            return (*self.connect_args(), "--upload", f"0x{address:08X}", str(length), str(path))

        return await self._read_to_file(command, address, length, logger)

