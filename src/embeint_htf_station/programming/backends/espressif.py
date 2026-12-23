"""Espressif ESP32 backend using esptool (v5 command names) over the serial ROM bootloader.

Source: esptool documentation (basic commands, advanced options). Before
writing, "all 4096-byte memory sectors ... affected by the operation have to be
erased first", and esptool does this automatically. esptool therefore cannot
honour a no-erase request: ``erase_mode: none`` is rejected before any command
runs, and ``touched_ranges`` must be requested explicitly.

Scope: ESP32, ESP32-S2, ESP32-S3, ESP32-C2, ESP32-C3, ESP32-C6 and ESP32-H2 over
a serial port (USB-UART bridge or USB-Serial/JTAG). Addresses are SPI flash
offsets. read_identity returns the factory MAC from ``espefuse summary``.
Permanent Infuse ID storage in eFuse lives in :mod:`.esp_efuse`; flash
encryption, secure boot and other eFuse programming are out of scope.
"""
from __future__ import annotations

import tempfile
from collections.abc import Sequence
from pathlib import Path

from embeint_htf_station.programming import image as images
from embeint_htf_station.programming.backends.base import CliBackend
from embeint_htf_station.programming.interface import (
    Capabilities,
    EraseMode,
    ImageFile,
    Operation,
    ProgramRequest,
    ProgrammingError,
)
from embeint_htf_station.stages.base import StageLogger

SUPPORTED_CHIPS = ("esp32", "esp32c2", "esp32c3", "esp32c6", "esp32h2", "esp32s2", "esp32s3")
SECTOR_SIZE = 0x1000

CAPABILITIES = Capabilities(
    backend="esptool",
    vendor="Espressif",
    tool="esptool >= 5.0",
    probe_kinds=frozenset({"serial"}),
    operations=frozenset({
        Operation.PROGRAM, Operation.ERASE, Operation.RESET, Operation.READ_MEMORY, Operation.VERIFY,
        Operation.READ_IDENTITY,
    }),
    program_erase_modes=frozenset({EraseMode.TOUCHED_RANGES, EraseMode.ALL}),
    standalone_erase_modes=frozenset({EraseMode.ALL}),
    image_suffixes=frozenset({".bin", ".hex"}),
    families=tuple(SUPPORTED_CHIPS),
    erase_granularity=SECTOR_SIZE,
    notes=(
        "write-flash always erases the 4 KiB sectors it writes, so erase_mode none is rejected.",
        "Images are written with --flash-mode/--flash-freq/--flash-size keep so bytes match the image.",
        "read_memory reads SPI flash offsets (read-flash).",
        "read_identity returns the factory MAC (espefuse summary) as 12 lowercase hex digits.",
    ),
)


class EsptoolBackend(CliBackend):
    name = "esptool"
    capabilities = CAPABILITIES
    requires_segments = True
    default_executable = "esptool"

    def validate_settings(self) -> None:
        if self.programmer is None:
            raise ProgrammingError("backend esptool requires a named programmer")
        super().validate_settings()
        if not self.programmer.port:
            raise ProgrammingError("backend esptool requires programmer port (e.g. /dev/ttyUSB0); autodetect is disabled")
        if self.chip not in SUPPORTED_CHIPS:
            raise ProgrammingError(
                f"backend esptool requires target_device to be one of: {', '.join(SUPPORTED_CHIPS)}",
            )

    @property
    def chip(self) -> str:
        raw = (self.programmer.target_device or "") if self.programmer else ""
        return raw.strip().lower().replace("-", "").replace("_", "")

    def no_erase_message(self) -> str:
        return (
            "esptool erases every 4 KiB flash sector it writes and cannot program without erasing; "
            "set erase_mode: touched_ranges (or all) to request that erase explicitly"
        )

    def base_args(self, after: str) -> list[str]:
        assert self.programmer is not None
        args = [self.executable, "--chip", self.chip, "--port", str(self.programmer.port)]
        if self.programmer.baud_rate is not None:
            args.extend(("--baud", str(self.programmer.baud_rate)))
        args.extend(("--before", "default-reset", "--after", after))
        return args

    @staticmethod
    def _file_args(files: Sequence[ImageFile]) -> list[str]:
        args: list[str] = []
        for item in files:
            args.extend((f"0x{item.address:X}", str(item.path)))
        return args

    def write_command(self, files: Sequence[ImageFile], erase: EraseMode, after: str) -> tuple[str, ...]:
        command = [*self.base_args(after), "write-flash", "--flash-mode", "keep", "--flash-freq", "keep",
                   "--flash-size", "keep"]
        if erase is EraseMode.ALL:
            command.append("--erase-all")
        return tuple(command + self._file_args(files))

    def verify_command(self, files: Sequence[ImageFile], after: str) -> tuple[str, ...]:
        return tuple([*self.base_args(after), "verify-flash", *self._file_args(files)])

    async def program(self, request: ProgramRequest, logger: StageLogger) -> None:
        segments = await self._prepare(request, logger)
        assert segments is not None  # .bin and .hex are both parseable
        final_after = "hard-reset" if request.reset_after else "no-reset"
        with tempfile.TemporaryDirectory(prefix="htf-esptool-") as directory:
            if images.suffix(request.image) in images.BIN_SUFFIXES:
                files: tuple[ImageFile, ...] = (ImageFile(request.image, request.load_address),)
            else:
                # esptool rejects files whose 4 KiB sectors overlap, so segments
                # sharing a sector become one file (gap filled with erased 0xFF).
                files = images.write_segment_files(images.coalesce(segments, SECTOR_SIZE), Path(directory))
            await self._run(
                self.write_command(files, request.erase, "no-reset" if request.verify else final_after), logger,
            )
            if request.verify:
                await self._run(self.verify_command(files, final_after), logger)

    async def erase(self, mode: EraseMode, logger: StageLogger) -> None:
        self._require_standalone_erase(mode)
        await self._run((*self.base_args("no-reset"), "erase-flash"), logger)

    async def reset(self, logger: StageLogger) -> None:
        self._require(Operation.RESET)
        # esptool has no standalone reset command; a read-only command with
        # --after hard-reset restarts the chip into its normal boot sequence.
        await self._run((*self.base_args("hard-reset"), "read-mac"), logger)

    async def read_memory(self, address: int, length: int, logger: StageLogger) -> bytes:
        def command(path: Path) -> Sequence[str]:
            # --after hard-reset: leave the chip running its firmware, not the ROM bootloader.
            return (*self.base_args("hard-reset"), "read-flash", f"0x{address:X}", str(length), str(path))

        return await self._read_to_file(command, address, length, logger)


    async def read_identity(self, logger: StageLogger) -> str:
        from embeint_htf_station.programming.backends.esp_efuse import (
            PrivateToolLog, espefuse_args, parse_factory_mac, summary_json,
        )

        # espefuse (5.x) has --before but no --after: it leaves the chip in the
        # ROM bootloader, so restart it into its firmware on success or error.
        # Not on cancellation: an aborted stage starts no further tools.
        try:
            output = await self._run((*espefuse_args(self), "summary", "--format", "json", "MAC"), PrivateToolLog())
            mac = parse_factory_mac(summary_json(output.stdout))
        except Exception:
            await self.restart_after_espefuse(logger)
            raise
        await self.restart_after_espefuse(logger)
        return mac

    async def restart_after_espefuse(self, logger: StageLogger) -> None:
        """Best effort: a failed restart is logged, never raised over the real outcome."""
        try:
            await self.reset(logger)
        except (ProgrammingError, OSError) as exc:
            await logger.log("warning", f"could not restart the chip into its firmware: {exc}")
