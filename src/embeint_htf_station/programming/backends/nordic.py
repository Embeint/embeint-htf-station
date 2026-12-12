"""Nordic nRF backend using ``nrfutil device`` over SEGGER J-Link.

Initial families: nRF52, nRF53, nRF54L and nRF91 Series, as documented for
``nrfutil device`` J-Link programming. UICR, CTRL-AP and recovery firmware are
Nordic concepts and stay in this backend.
"""
from __future__ import annotations

from collections.abc import Sequence
from dataclasses import replace

from embeint_htf_station.programming.backends.base import CliBackend
from embeint_htf_station.programming.interface import (
    Capabilities,
    EraseMode,
    Operation,
    ProgramRequest,
    ProgrammingError,
)
from embeint_htf_station.programming import image as images
from embeint_htf_station.stages.base import StageLogger

NORDIC_ERASE_MODES = ("ERASE_ALL", "ERASE_CTRL_AP", "ERASE_NONE", "ERASE_RANGES_TOUCHED_BY_FIRMWARE")
_GENERIC_TO_NORDIC = {
    EraseMode.NONE: "ERASE_NONE",
    EraseMode.TOUCHED_RANGES: "ERASE_RANGES_TOUCHED_BY_FIRMWARE",
    EraseMode.ALL: "ERASE_ALL",
}
NORDIC_TO_GENERIC = {value: key for key, value in _GENERIC_TO_NORDIC.items()}
# Targets that clearly belong to another vendor. A legacy kind=jlink programmer
# must not silently run nrfutil against them.
FOREIGN_TARGET_PREFIXES = ("stm32", "esp32", "esp8266", "lpc", "mcx", "imxrt", "mimxrt", "rp2", "atsam")

CAPABILITIES = Capabilities(
    backend="nrfutil",
    vendor="Nordic Semiconductor",
    tool="nrfutil device",
    probe_kinds=frozenset({"jlink"}),
    operations=frozenset({Operation.PROGRAM, Operation.ERASE, Operation.RECOVER, Operation.RESET, Operation.VERIFY}),
    program_erase_modes=frozenset(EraseMode),
    standalone_erase_modes=frozenset({EraseMode.ALL}),
    image_suffixes=frozenset({".hex", ".zip"}),
    families=("nRF52", "nRF53", "nRF54L", "nRF91"),
    notes=(
        "Default chip_erase_mode for nrfutil itself is ERASE_ALL; this backend always passes an explicit mode.",
        "recover erases user non-volatile memory and writes Nordic helper firmware that keeps the access port open.",
        "read_memory is not provided; the Nordic hardware_id stage reads through JLinkExe.",
    ),
)


class NrfutilBackend(CliBackend):
    name = "nrfutil"
    capabilities = CAPABILITIES
    default_executable = "nrfutil"

    def validate_settings(self) -> None:
        super().validate_settings()
        target = (self.programmer.target_device or "").strip().lower() if self.programmer else ""
        if target.startswith(FOREIGN_TARGET_PREFIXES):
            raise ProgrammingError(
                f"target_device {self.programmer.target_device} is not a Nordic device; "  # type: ignore[union-attr]
                "set programmer backend explicitly (stm32cubeprogrammer, esptool or blhost)",
            )

    def device_command(self, args: Sequence[str]) -> tuple[str, ...]:
        command = [self.executable, "device", *args]
        if self.programmer is not None and self.programmer.serial_number is not None:
            command.extend(("--serial-number", str(self.programmer.serial_number)))
        return tuple(command)

    def program_command(self, request: ProgramRequest) -> tuple[str, ...]:
        mode = request.vendor_erase_mode or _GENERIC_TO_NORDIC[request.erase]
        options = [f"chip_erase_mode={mode}", f"verify={'VERIFY_READ' if request.verify else 'VERIFY_NONE'}"]
        # `nrfutil device program --help` (nrfutil-device 2.16): "reset=...RESET_DEFAULT...
        # Set post-program reset action. Default: RESET_NONE". Omitting it keeps
        # the pre-#31 command for reset_after: false and works on older versions.
        if request.reset_after:
            options.append("reset=RESET_DEFAULT")
        return self.device_command(("program", "--firmware", str(request.image), "--options", ",".join(options)))

    def _check_program_request(self, request: ProgramRequest) -> tuple[images.Segment, ...] | None:
        vendor = request.vendor_erase_mode
        if vendor is not None and vendor not in NORDIC_ERASE_MODES:
            raise ProgrammingError(f"unsupported nrfutil chip_erase_mode {vendor}")
        # ERASE_CTRL_AP erases everything the core owns; treat it as ALL for checks.
        generic = NORDIC_TO_GENERIC.get(vendor, EraseMode.ALL) if vendor else request.erase
        try:
            return super()._check_program_request(replace(request, erase=generic, vendor_erase_mode=None))
        except ProgrammingError as exc:
            if vendor and vendor not in NORDIC_TO_GENERIC:  # name the setting the operator actually wrote
                raise ProgrammingError(str(exc).replace("erase_mode all", f"chip_erase_mode {vendor}")) from None
            raise

    async def program(self, request: ProgramRequest, logger: StageLogger) -> None:
        await self._prepare(request, logger)
        await self._run(self.program_command(request), logger)

    async def erase(self, mode: EraseMode, logger: StageLogger) -> None:
        self._require_standalone_erase(mode)
        await self._run(self.device_command(("erase", "--all")), logger)

    async def recover(self, logger: StageLogger) -> None:
        self._require(Operation.RECOVER)
        await self._run(self.device_command(("recover",)), logger)

    async def reset(self, logger: StageLogger) -> None:
        self._require(Operation.RESET)
        await self._run(self.device_command(("reset",)), logger)

