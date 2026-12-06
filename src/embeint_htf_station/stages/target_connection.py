"""Shared operator-controlled Nordic target identification and connection gates."""

from __future__ import annotations

import asyncio
import json
import os
import signal
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime

from embeint_htf_station.config import ProgrammerSettings, StageSettings
from embeint_htf_station.stages.base import Stage, StageContext, StageLogger, StageResult



class TargetUnavailable(RuntimeError):
    """The requested external target cannot currently be identified."""


class ProbeCommandFailed(TargetUnavailable):
    """nrfutil completed but could not perform the requested probe operation."""


class NoDebugTarget(TargetUnavailable):
    """Device detection failed before any target memory was read."""


@dataclass(frozen=True)
class TargetIdentity:
    part: str
    hardware_id: str


# The same FICR locations used by HTF's hardware_id stage.
TARGETS = {
    "nrf54l15_m33": ("nRF54L15", "nrf54l", 0x00FFC304),
    "nrf9151_xxca": ("nRF9151", "nrf91", 0x00FF0204),
}


def normalize_hardware_id(value: str) -> str:
    try:
        number = int(value, 16)
    except (TypeError, ValueError):
        raise TargetUnavailable("hardware ID must be a nonzero 64-bit hexadecimal value") from None
    if not 0 < number < 0xFFFFFFFFFFFFFFFF:
        raise TargetUnavailable("hardware ID must be a nonzero 64-bit hexadecimal value")
    return f"0x{number:016x}"


async def _probe_command(*arguments: str, timeout_seconds: float = 10, require_response: bool = True) -> dict:
    process = await asyncio.create_subprocess_exec(
        "nrfutil", "device", *arguments, "--json", "--skip-overhead",
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout=timeout_seconds)
    except (TimeoutError, asyncio.CancelledError):
        # nrfutil can spawn a child. Do not leave either process holding the DK.
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
        await process.wait()
        raise
    if process.returncode:
        raise ProbeCommandFailed(f"{arguments[0]} failed; check battery power, SWD cable and P19 SELECT")
    if not require_response:
        return {}
    try:
        data = json.loads(stdout)
        if not isinstance(data, dict):
            raise TypeError
        return data
    except (ValueError, TypeError):
        raise TargetUnavailable("nrfutil returned invalid target information") from None


def _selected_device(data: dict, serial: str) -> dict:
    devices = data.get("devices")
    if not isinstance(devices, list) or len(devices) != 1:
        raise TargetUnavailable("expected exactly one programmer response")
    device = devices[0]
    if not isinstance(device, dict) or str(device.get("serialNumber", "")).lstrip("0") != serial.lstrip("0"):
        raise TargetUnavailable("target response belongs to a different programmer")
    return device


class TargetProbe:
    def __init__(self, dk_ble_hardware_id: str | None = None):
        self.dk_ble_hardware_id = dk_ble_hardware_id

    async def recover_nrf91(self, programmer: ProgrammerSettings) -> None:
        """Unlock the DUT before attempting protected memory reads.

        nrfutil's family constraint rejects the DK's nRF54L15 and the BLE port.
        Never force device identification to bypass that family check.
        """
        if (programmer.target_device or "").lower() != "nrf9151_xxca" or programmer.kind != "jlink":
            raise TargetUnavailable("connection recovery requires the configured nRF9151 J-Link target")
        if programmer.serial_number is None:
            raise TargetUnavailable("connection recovery requires an explicit programmer serial number")
        await _probe_command("recover", "--serial-number", str(programmer.serial_number), "--family", "nrf91",
                             timeout_seconds=120, require_response=False)

    async def identify(self, programmer: ProgrammerSettings) -> TargetIdentity:
        target = TARGETS.get((programmer.target_device or "").lower())
        if target is None or programmer.kind != "jlink" or programmer.serial_number is None:
            raise TargetUnavailable("guided programming requires a configured Nordic J-Link target")
        expected, family, address = target
        serial = str(programmer.serial_number)
        try:
            response = await _probe_command("device-info", "--serial-number", serial)
        except ProbeCommandFailed as error:
            raise NoDebugTarget(str(error)) from None
        info = _selected_device(response, serial)
        device_info = info.get("deviceInfo")
        details = device_info.get("jlink") if isinstance(device_info, dict) else None
        if not isinstance(details, dict):
            raise TargetUnavailable("nrfutil returned no J-Link target information")
        part = details.get("deviceName")
        if part != expected:
            raise TargetUnavailable(f"detected {part or 'an unknown target'}; connect the {expected} programmer port")
        data = _selected_device(await _probe_command(
            "read", "--serial-number", serial, "--family", family,
            "--address", hex(address), "--bytes", "8", "--direct",
        ), serial)
        memory = data.get("memoryData")
        try:
            if not isinstance(memory, list) or len(memory) != 1 or int(memory[0]["startAddress"], 16) != address:
                raise ValueError
            values = memory[0]["values"]
            if len(values) != 8 or any(type(value) is not int or not 0 <= value <= 255 for value in values):
                raise ValueError
            hardware_id = normalize_hardware_id(hex(int.from_bytes(bytes(values), "little")))
        except (KeyError, TypeError, ValueError, IndexError):
            raise TargetUnavailable("could not read the target's complete hardware ID") from None
        return TargetIdentity(part, hardware_id)

    async def external(self, programmer: ProgrammerSettings) -> TargetIdentity:
        if programmer.excluded_hardware_id or self.dk_ble_hardware_id:
            excluded = normalize_hardware_id(programmer.excluded_hardware_id or self.dk_ble_hardware_id)
        else:
            excluded = None
        identity = await self.identify(programmer)
        if identity.hardware_id == excluded:
            raise TargetUnavailable("DK onboard chip detected; connect the cable to the external BLE port")
        return identity


def _connection_key(programmer: ProgrammerSettings) -> str:
    return f"connection.{programmer.name}.hardware_id"


class WaitForTargetStage:
    def __init__(self, settings: StageSettings, programmers: Mapping[str, ProgrammerSettings], probe: TargetProbe,
                 ):
        self.settings, self.programmers, self.probe = settings, programmers, probe

    async def run(self, logger: StageLogger, context: StageContext) -> StageResult:
        started = datetime.now(UTC)
        programmer = self.programmers[self.settings.programmer]
        await logger.log("info", f"DUT {context.dut_id}: {self.settings.message}")
        try:
            if not 0 < self.settings.test_timeout_seconds <= 900:
                raise TargetUnavailable("connection attempt requires a timeout <=900s")
            if self.probe.dk_ble_hardware_id:
                normalize_hardware_id(self.probe.dk_ble_hardware_id)
            message = self.settings.message
            recover_first = self.settings.recover_before_identify
            recovery_instruction = ""
            if self.settings.prompt is None or context.operator is None:
                raise TargetUnavailable("Web connection stage requires its declared operator prompt")
            attempt = 0
            while True:
                await logger.log("info", f"Waiting for operator Continue: {message}{recovery_instruction}")
                attempt += 1
                decision = await context.operator.request(prompt_key=self.settings.prompt.key, attempt=attempt)
                approved = decision.choice_id == "continue" and decision.outcome == "passed"
                if decision.outcome == "failed":
                    return StageResult(self.settings.name, "failed", started, datetime.now(UTC))
                if not approved:
                    await logger.log("warning", "operator aborted the connection step")
                    return StageResult(self.settings.name, "aborted", started, datetime.now(UTC))
                try:
                    # Only the probe has a timeout. Time spent connecting the
                    # cable never starts automatic retries or expires the prompt.
                    async with asyncio.timeout(self.settings.test_timeout_seconds):
                        if recover_first:
                            await logger.log("info", "Recovering nRF9151 with the nrf91 family constraint before ID read")
                            await self.probe.recover_nrf91(programmer)
                        identity = await self.probe.external(programmer)
                    break
                except (TargetUnavailable, TimeoutError, OSError) as error:
                    message = str(error) or "connection attempt timed out"
                message += "\nCheck the connection, then click Continue to try again. No release firmware has been flashed."
                await logger.log("info", message)
            context.set_output(self.settings.name, _connection_key(programmer), identity.hardware_id)
            await logger.log("info", f"Connected {identity.part}, hardware ID {identity.hardware_id}")
            return StageResult(self.settings.name, "passed", started, datetime.now(UTC))
        except (TargetUnavailable, TimeoutError, OSError) as error:
            detail = str(error) or "connection wait timed out; no later stage will run"
            await logger.log("error", detail)
            return StageResult(self.settings.name, "failed", started, datetime.now(UTC))


class TargetCheckedStage:
    """Recheck the selected chip before each hardware operation in the guided plan."""

    def __init__(self, stage: Stage, settings: StageSettings,
                 programmers: Mapping[str, ProgrammerSettings], probe: TargetProbe):
        self.stage, self.settings, self.programmers, self.probe = stage, settings, programmers, probe

    async def run(self, logger: StageLogger, context: StageContext) -> StageResult:
        started = datetime.now(UTC)
        try:
            programmer = self.programmers[self.settings.programmer]
            expected = context.get_output_value(_connection_key(programmer))
            if expected is None:
                raise TargetUnavailable("complete the connection step in this run before programming")
            identity = await self.probe.external(programmer)
            if identity.hardware_id != expected:
                raise TargetUnavailable("the connected chip changed during this run; abort and scan the board again")
        except (TargetUnavailable, TimeoutError, OSError) as error:
            await logger.log("error", str(error) or "target check timed out")
            return StageResult(self.settings.name, "failed", started, datetime.now(UTC))
        return await self.stage.run(logger, context)

