"""OpenOCD backend for SEGGER J-Link and CMSIS-DAP probes.

Source: OpenOCD user guide (Flash Commands, General Commands, Debug Adapter
Configuration) and ``src/flash/startup.tcl``. The ``program`` helper always
runs ``flash write_image erase``, so this backend never uses it. It issues
explicit commands instead:

* ``erase_mode: none``           -> ``flash write_image <file>`` (no erase)
* ``erase_mode: touched_ranges`` -> ``flash write_image erase <file>``
* ``erase_mode: all``            -> ``flash erase_sector <bank> 0 last`` for every main flash bank, then write

"Main flash bank" means a bank named ``*.flash`` (``$_CHIPNAME.flash``,
``$_CHIPNAME.bank2.flash``), the naming used by OpenOCD's target scripts. Other
banks such as STM32 ``.otp`` or Nordic ``.uicr`` are never erased; erasing OTP
fails and UICR is not generic flash. A target script without a ``*.flash`` bank
makes the erase fail before anything is erased.

``reset_after: true`` ends with ``reset run``. Otherwise the core stays halted
as ``reset init`` left it for flashing: resuming would continue from the entry
point the *previous* image's vector table supplied, so the new image is only
started by a reset (``reset_after: true`` or a later ``mcu_reset``).

The probe is selected with ``adapter serial`` (required). The MCU is described
by an OpenOCD target script given as ``target_config`` (e.g.
``target/stm32f4x.cfg``), so any target with an OpenOCD flash driver can be
used. Device recovery/unlock is target-specific in OpenOCD and not offered.
"""
from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import replace
from pathlib import Path

from embeint_htf_station.programming import image as images
from embeint_htf_station.programming.backends.base import CliBackend
from embeint_htf_station.programming.interface import (
    Capabilities,
    EraseMode,
    EraseRequiredError,
    Operation,
    ProgramRequest,
    ProgrammingError,
)
from embeint_htf_station.stages.base import StageLogger

ADAPTER_CONFIGS = {"jlink": "interface/jlink.cfg", "cmsis-dap": "interface/cmsis-dap.cfg"}
_IMAGE_TYPES = {".hex": "ihex", ".ihex": "ihex", ".bin": "bin", ".elf": "elf", ".s19": "s19", ".srec": "s19"}
# OpenOCD 0.12 src/flash/nor: these write handlers program without an
# erase. Other drivers (e.g. at91sam3) issue erase-and-write internally.
_NO_ERASE_DRIVERS = {
    "target/stm32f4x.cfg": "stm32f2x",
    "target/stm32l4x.cfg": "stm32l4x",
    "target/nrf52.cfg": "nrf5",
}


def _require_driver(driver: str) -> str:
    # Check the actual banks in the same invocation. A local script can
    # shadow the stock script or enable additional, unaudited flash banks.
    return (
        "set htf_banks [flash list]; "
        "if {![llength $htf_banks]} {error {no flash banks for no-erase programming}}; "
        "foreach htf_bank $htf_banks {"
        f"if {{[dict get $htf_bank driver] ne {{{driver}}}}} "
        "{error {unexpected flash driver for no-erase programming}}}"
    )


_ERASE_ALL_BANKS = (
    "set htf_banks {}; set htf_i 0; "
    "foreach htf_bank [flash list] {"
    "if {[string match {*.flash} [dict get $htf_bank name]]} {lappend htf_banks $htf_i}; incr htf_i}; "
    "if {[llength $htf_banks] == 0} {error {no main flash bank (*.flash) in target_config; nothing erased}}; "
    "foreach htf_i $htf_banks {flash erase_sector $htf_i 0 last}"
)

CAPABILITIES = Capabilities(
    backend="openocd",
    vendor="OpenOCD (multi-vendor)",
    tool="openocd >= 0.12",
    probe_kinds=frozenset(ADAPTER_CONFIGS),
    operations=frozenset({
        Operation.PROGRAM, Operation.ERASE, Operation.RESET, Operation.READ_MEMORY, Operation.VERIFY,
    }),
    program_erase_modes=frozenset(EraseMode),
    standalone_erase_modes=frozenset({EraseMode.ALL}),
    image_suffixes=frozenset(_IMAGE_TYPES),
    families=("Targets with an OpenOCD target script and flash driver (target_config)",),
    notes=(
        "No erase requires a reviewed target script and matching drivers on every flash bank.",
        "touched_ranges lets the flash driver erase the sectors the image covers.",
        "erase all covers main flash banks (*.flash) only, never OTP/UICR/info banks.",
        "adapter serial is required; target_config names the OpenOCD target script.",
    ),
)


def _tcl_path(path: Path) -> str:
    # Forward slashes work for OpenOCD on every platform (and turn Windows
    # separators into something a braced Tcl word can hold).
    text = path.as_posix()
    if any(char in text for char in "{}\\\n\r"):
        raise ProgrammingError(f"path {text!r} cannot be passed to OpenOCD safely")
    return "{" + text + "}"


class OpenOcdBackend(CliBackend):
    name = "openocd"
    capabilities = CAPABILITIES
    default_executable = "openocd"

    def validate_settings(self) -> None:
        if self.programmer is None:
            raise ProgrammingError("backend openocd requires a named programmer")
        normalized = self.programmer.kind.strip().lower().replace("_", "-")
        if normalized != self.programmer.kind:
            self.programmer = self.programmer.model_copy(update={"kind": normalized})
        super().validate_settings()
        if self.programmer.serial_number in (None, ""):
            raise ProgrammingError("backend openocd requires the probe serial_number (adapter serial)")
        if not re.fullmatch(r"[A-Za-z0-9._:-]+", str(self.programmer.serial_number)):
            # It is passed inside a Tcl command; never let it split or evaluate.
            raise ProgrammingError(
                f"probe serial_number {self.programmer.serial_number!r} contains characters OpenOCD's Tcl would "
                "interpret; only letters, digits and . _ : - are accepted",
            )
        if not self.programmer.target_config:
            raise ProgrammingError("backend openocd requires target_config (e.g. target/stm32f4x.cfg)")
        if self.programmer.target_config not in _NO_ERASE_DRIVERS:
            self.capabilities = replace(
                CAPABILITIES, program_erase_modes=CAPABILITIES.program_erase_modes - {EraseMode.NONE},
            )
        transport = (self.programmer.transport or "swd").lower()
        if transport not in {"swd", "jtag"}:
            raise ProgrammingError(f"backend openocd supports transport swd or jtag, not {transport}")

    def _base(self) -> list[str]:
        programmer = self.programmer
        assert programmer is not None and programmer.target_config is not None
        args = [
            self.executable,
            "-f", ADAPTER_CONFIGS[programmer.kind],
            "-c", f"adapter serial {programmer.serial_number}",
            "-c", f"transport select {(programmer.transport or 'swd').lower()}",
        ]
        # Target scripts set their own adapter speed when loaded and again in
        # reset-init handlers, so speed_khz is applied after the script and
        # re-applied after every "reset init".
        args.extend(("-f", programmer.target_config, *self._speed(), "-c", "init"))
        return args

    def _speed(self) -> tuple[str, ...]:
        speed = self.programmer.speed_khz if self.programmer is not None else None
        return ("-c", f"adapter speed {speed}") if speed is not None else ()

    def command(self, *tcl: str) -> tuple[str, ...]:
        args = self._base()
        for item in tcl:
            args.extend(("-c", item))
            if item == "reset init":
                args.extend(self._speed())
        args.extend(("-c", "shutdown"))
        return tuple(args)

    def _image_args(self, request: ProgramRequest) -> str:
        kind = _IMAGE_TYPES[images.suffix(request.image)]
        offset = f"0x{request.load_address:08X}" if request.load_address is not None else "0"
        return f"{_tcl_path(request.image)} {offset} {kind}"

    def no_erase_message(self) -> str:
        return (
            "OpenOCD cannot guarantee programming without erasing for this target_config; "
            f"use one of {', '.join(_NO_ERASE_DRIVERS)} or explicitly set erase_mode: touched_ranges or all"
        )

    def program_command(self, request: ProgramRequest) -> tuple[str, ...]:
        image = self._image_args(request)
        steps = ["reset init"]
        if request.erase is EraseMode.NONE:
            driver = _NO_ERASE_DRIVERS.get(self.programmer.target_config or "") if self.programmer else None
            if driver is None:
                raise EraseRequiredError(self.no_erase_message())
            steps.append(_require_driver(driver))
        elif request.erase is EraseMode.ALL:
            steps.append(_ERASE_ALL_BANKS)
        steps.append(f"flash write_image erase {image}" if request.erase is EraseMode.TOUCHED_RANGES
                     else f"flash write_image {image}")
        if request.verify:
            steps.append(f"verify_image {image}")
        if request.reset_after:
            steps.append("reset run")  # otherwise stay halted; see the module docstring
        return self.command(*steps)

    async def program(self, request: ProgramRequest, logger: StageLogger) -> None:
        await self._prepare(request, logger)
        await self._run(self.program_command(request), logger)

    async def erase(self, mode: EraseMode, logger: StageLogger) -> None:
        # The core stays halted on purpose: after a full erase there is no
        # firmware to run, and resuming would only fault on erased flash.
        self._require_standalone_erase(mode)
        await self._run(self.command("reset init", _ERASE_ALL_BANKS), logger)

    async def reset(self, logger: StageLogger) -> None:
        self._require(Operation.RESET)
        await self._run(self.command("reset run"), logger)

    async def read_memory(self, address: int, length: int, logger: StageLogger) -> bytes:
        def command(path: Path) -> Sequence[str]:
            # Resume only a core that was running: one left halted after flashing
            # or erasing must stay halted (see the module docstring).
            return self.command(
                "set htf_state [[target current] curstate]", "halt",
                f"dump_image {_tcl_path(path)} 0x{address:08X} {length}",
                "if {$htf_state eq {running}} {resume}",
            )

        return await self._read_to_file(command, address, length, logger)
