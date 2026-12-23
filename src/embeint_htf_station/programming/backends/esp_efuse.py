"""ESP32 eFuse identity and permanent Infuse ID storage through ``espefuse``.

Burning eFuse is irreversible. This module only reads the summary, and burns
exactly one 8-byte Infuse ID into the user-data block when that location is
blank. It never re-burns, never writes other eFuses and never write-protects.

Storage contract (firmware must read the same location; blank eFuse reads 0):

==============================  ================  ======  =============================
Chip                            espefuse block    Offset  Constraint
==============================  ================  ======  =============================
ESP32-S2/S3, ESP32-C3/C6, H2    BLOCK_USR_DATA    0       RS-coded: block burned once,
                                                          so it must be entirely blank
ESP32 (classic)                 BLOCK3            24      CODING_SCHEME must be NONE;
                                                          custom MAC (bytes 0-6),
                                                          ADC cal, secure version and
                                                          MAC version are untouched
ESP32-C2                        unsupported       -       user eFuse too small
==============================  ================  ======  =============================

The ID is a little-endian uint64, matching the Nordic UICR and STM32 OTP
layouts read by Infuse firmware. Offsets come from ESP-IDF
``components/efuse/<chip>/esp_efuse_table.csv``. Command and JSON formats were
checked against ``espefuse`` 5.1 in ``--virt`` mode (no hardware).
"""
from __future__ import annotations

import json
import re
import sys
from dataclasses import dataclass
from typing import Any

from embeint_htf_station.programming.interface import ProgrammingError
from embeint_htf_station.programming.runner import CommandFailedError
from embeint_htf_station.stages.base import StageLogger

BLOCK_SIZE = 32
ID_SIZE = 8
_MAC = re.compile(r"^([0-9a-fA-F]{2}(?::[0-9a-fA-F]{2}){5})\b")


@dataclass(frozen=True)
class InfuseIdLayout:
    block: str
    offset: int
    rs_coded: bool
    requires_coding_scheme_none: bool = False


INFUSE_ID_LAYOUTS: dict[str, InfuseIdLayout] = {
    "esp32": InfuseIdLayout("BLOCK3", 24, rs_coded=False, requires_coding_scheme_none=True),
    **{chip: InfuseIdLayout("BLOCK_USR_DATA", 0, rs_coded=True)
       for chip in ("esp32s2", "esp32s3", "esp32c3", "esp32c6", "esp32h2")},
}


class EfuseError(ProgrammingError):
    """eFuse state prevents a safe read or burn."""


def layout_for(chip: str) -> InfuseIdLayout:
    layout = INFUSE_ID_LAYOUTS.get(chip)
    if layout is None:
        raise EfuseError(
            f"permanent Infuse ID storage is not supported on {chip}; supported: {', '.join(sorted(INFUSE_ID_LAYOUTS))}",
        )
    return layout


@dataclass(frozen=True)
class EfuseState:
    factory_mac: str
    block: bytes
    coding_scheme: str | None

    def infuse_id(self, layout: InfuseIdLayout) -> int:
        return int.from_bytes(self.block[layout.offset:layout.offset + ID_SIZE], "little")

    def other_bytes_blank(self, layout: InfuseIdLayout) -> bool:
        rest = self.block[:layout.offset] + self.block[layout.offset + ID_SIZE:]
        return not any(rest)


def summary_json(stdout: str) -> dict[str, Any]:
    start = stdout.find("{")
    if start < 0:
        raise EfuseError("espefuse summary did not return JSON")
    try:
        data = json.loads(stdout[start:stdout.rfind("}") + 1])
    except json.JSONDecodeError:
        raise EfuseError("espefuse summary returned invalid JSON") from None
    if not isinstance(data, dict):
        raise EfuseError("espefuse summary returned invalid JSON")
    return data


def _field(data: dict[str, Any], name: str) -> str | None:
    """``value`` of one summary field; espefuse reports each as an object."""
    field = data.get(name)
    if field is None:
        return None
    if not isinstance(field, dict):
        raise EfuseError(f"espefuse summary field {name} has an unexpected format")
    value = field.get("value")
    return None if value is None else str(value)


def parse_factory_mac(data: dict[str, Any]) -> str:
    """Factory MAC as 12 lowercase hex digits; espefuse appends a CRC/OK status."""
    value = _field(data, "MAC") or ""
    match = _MAC.match(value)
    if match is None or "OK" not in value:
        raise EfuseError("espefuse did not report a valid factory MAC")
    return match.group(1).replace(":", "").lower()


def parse_summary(stdout: str, layout: InfuseIdLayout) -> EfuseState:
    data = summary_json(stdout)
    coding = _field(data, "CODING_SCHEME")
    if layout.requires_coding_scheme_none and not (coding or "").upper().startswith("NONE"):
        # 3/4 or RS coding also shortens the block espefuse reports; name the real cause.
        raise EfuseError(f"{layout.block} requires eFuse coding scheme NONE, found {coding}")
    tokens = (_field(data, layout.block) or "").split()
    if len(tokens) != BLOCK_SIZE or not all(re.fullmatch(r"[0-9a-fA-F]{2}", token) for token in tokens):
        raise EfuseError(f"espefuse did not report {layout.block} as {BLOCK_SIZE} bytes")
    return EfuseState(
        factory_mac=parse_factory_mac(data),
        block=bytes(int(token, 16) for token in tokens),
        coding_scheme=coding,
    )


def espefuse_executable(esptool: str | None) -> str:
    """espefuse installed next to the configured esptool.

    ``/opt/esptool/esptool.py`` -> ``/opt/esptool/espefuse.py``,
    ``C:\\tools\\esptool.exe`` -> ``C:\\tools\\espefuse.exe``. An executable not named
    ``esptool*`` (for example a wrapper script) falls back to ``espefuse`` on PATH.
    """
    if not esptool:
        return "espefuse"
    cut = max(esptool.rfind("/"), esptool.rfind("\\")) + 1
    directory, name = esptool[:cut], esptool[cut:]
    if not name.lower().startswith("esptool"):
        return "espefuse"
    return f"{directory}espefuse{name[len('esptool'):]}"


def espefuse_args(backend: Any) -> list[str]:
    """Connection arguments for espefuse, matching the esptool backend's port and chip."""
    programmer = backend.programmer
    args = [espefuse_executable(programmer.executable), "--chip", backend.chip, "--port", str(programmer.port)]
    if programmer.baud_rate is not None:
        args.extend(("--baud", str(programmer.baud_rate)))
    args.extend(("--before", "default-reset"))
    return args


def check_burnable(state: EfuseState, layout: InfuseIdLayout, chip: str) -> None:
    """Reject eFuse states where burning the ID could fail or touch other data."""
    if layout.requires_coding_scheme_none and not (state.coding_scheme or "").upper().startswith("NONE"):
        raise EfuseError(f"{chip} {layout.block} requires eFuse coding scheme NONE, found {state.coding_scheme}")
    if layout.rs_coded and not state.other_bytes_blank(layout):
        raise EfuseError(
            f"{chip} {layout.block} already contains other data; RS-coded eFuse blocks can only be burned once",
        )


def block_image(infuse_id: int, layout: InfuseIdLayout) -> bytes:
    data = bytearray(BLOCK_SIZE)  # zero bits are left unburned
    data[layout.offset:layout.offset + ID_SIZE] = infuse_id.to_bytes(ID_SIZE, "little")
    return bytes(data)


class PrivateToolLog:
    """Keep raw eFuse stdout and stderr out of station logs, including on error."""

    async def log(self, level: str, msg: str) -> None:
        pass


class EspEfuse:
    """espefuse invocations for one programmer, sharing the esptool backend's runner and timeout."""

    def __init__(self, backend: Any) -> None:
        self._backend = backend
        self.chip: str = backend.chip
        self.layout = layout_for(self.chip)

    async def _invoke(self, *args: str) -> str:
        programmer = self._backend.programmer
        command = (
            sys.executable, "-m", "embeint_htf_station.programming.backends.efuse_worker",
            "--chip", self.chip, "--port", str(programmer.port), "--baud", str(programmer.baud_rate or 115200),
            *args,
        )
        try:
            output = await self._backend._run(command, PrivateToolLog())
        except CommandFailedError as exc:
            if exc.exit_code == 10:
                raise EfuseError("install embeint-htf-station[esp-efuse] in the station environment") from None
            if exc.exit_code == 11:
                raise EfuseError("device identity or eFuse state changed before burn; refusing to write") from None
            raise EfuseError(f"eFuse {args[0]} failed (exit {exc.exit_code}); check the device before retrying") from None
        return str(output.stdout)

    async def read_state(self, logger: StageLogger) -> EfuseState:
        return parse_summary(await self._invoke("summary"), self.layout)

    async def burn_infuse_id(self, infuse_id: int, expected_mac: str) -> None:
        await self._invoke("burn", "--expected-mac", expected_mac, "--infuse-id", str(infuse_id))
