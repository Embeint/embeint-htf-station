"""Cloud-managed ID selection and positively verified Nordic provisioning.

The cloud owns Infuse credentials/registrations and pool mutations. This module
only writes the documented little-endian 64-bit Infuse ID and verifies the chip.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
from datetime import UTC, datetime
from urllib.error import HTTPError, URLError
from urllib.request import Request
from uuid import UUID

from embeint_htf_station.http_client import open_no_redirect
from embeint_htf_station.stages.base import StageResult
from embeint_htf_station.stages.infuse_provisioning import InfuseProvisioningError, UicrWrite
from embeint_htf_station.stages.nrfutil import FirmwareFlashStage, NrfutilDeviceRecoverStage, _run_command
from embeint_htf_station.stages.infuse_validation import InfuseValidationStage
from embeint_htf_station.stages.target_connection import TargetProbe, TargetUnavailable, _probe_command, _selected_device


def canonical_id(value):
    text = str(value)
    number = int(text, 16 if text.lower().startswith("0x") else 10)
    if not 0 < number < 2**64:
        raise InfuseProvisioningError("ID must be a nonzero 64-bit integer")
    return f"0x{number:016x}"


def require_visual(context):
    decision = context.operator_decisions.get("led_observation")
    if (not context.prerequisites_passed or not context.production.get("validation_passed")
        or decision is None or decision.choice_id != "yes" or decision.outcome != "passed"):
        raise InfuseProvisioningError("Automated validation and consumed LED approval are required before production work")


def hardware_id(context):
    value = context.get_output_value("hardware_id")
    if value is None:
        raise InfuseProvisioningError("A hardware ID stage is required before provisioning")
    # The standard SDK hardware_id output is the little-endian integer view
    # of the FICR bytes; Infuse identifies those same bytes as big-endian.
    return canonical_id(int.from_bytes(int(str(value), 16).to_bytes(8, "little"), "big"))


class ManagedInfuseClient:
    def __init__(self, settings):
        self.settings = settings

    async def post(self, operation, context, **values):
        identity = context.operator.identity
        body = {"runId": context.run_id, "executionId": identity["executionId"], **values}
        return await asyncio.to_thread(self._post, operation, body)

    def _post(self, operation, body):
        request = Request(f"{self.settings.api_base_url.rstrip('/')}/api/v1/stations/{self.settings.station_id}/infuse/{operation}",
            data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "Accept": "application/json",
            **({"X-Station-Key": self.settings.station_key} if self.settings.station_key else {})}, method="POST")
        try:
            with open_no_redirect(request, timeout=30) as response:
                raw = response.read(1_048_577)
            if len(raw) > 1_048_576:
                raise ValueError
            result = json.loads(raw)
            if not isinstance(result, dict):
                raise ValueError
            return result
        except HTTPError as e:
            if e.code == 409:
                raise InfuseProvisioningError("Infuse allocation/commit unavailable: check the project ID pool, registration and execution state; retained reservations need reconciliation") from None
            raise InfuseProvisioningError(f"Cloud Infuse request failed (HTTP {e.code})") from None
        except (URLError, TimeoutError, ValueError):
            raise InfuseProvisioningError("Cloud Infuse request failed; do not repeat uncertain hardware work") from None


class ManagedInfuseReserveStage:
    def __init__(self, settings, station_settings, client=None):
        self.settings = settings
        self.client = client or ManagedInfuseClient(station_settings)

    async def run(self, logger, context):
        require_visual(context)
        started = datetime.now(UTC)
        hardware = hardware_id(context)
        board = str(UUID(self.settings.infuse_board_id))
        result = await self.client.post("provision", context, hardwareId=hardware, targetDevice="nrf9151_xxca",
            board=board, boardPool="", requestedKeys=["infuse_id"])
        identifier = canonical_id(result["values"]["infuse_id"])
        reservations = result.get("reservationIds")
        existing = result.get("existing")
        if (result.get("hardwareId") != hardware or result.get("targetDevice") != "nrf9151_xxca"
            or type(existing) is not bool or not isinstance(reservations, dict)
            or (existing and reservations) or (not existing and set(reservations) != {"infuse_id"})):
            raise InfuseProvisioningError("Cloud allocation returned conflicting identity or reservation data")
        for key, value in reservations.items():
            context.set_reservation(self.settings.name, key, str(UUID(value)), identifier)
        context.production.update(selected_id=identifier, hardware_id=hardware, existing=existing, infuse_board_id=board)
        context.set_output(self.settings.name, "provisioning.infuse_id", identifier)
        await logger.log("info", "Existing registration selected" if existing else "Infuse ID reserved from the project pool")
        return StageResult(self.settings.name, "passed", started, datetime.now(UTC))


async def read_memory(programmer, address, count):
    serial = str(programmer.serial_number)
    data = _selected_device(await _probe_command("read", "--serial-number", serial, "--family", "nrf91",
        "--address", hex(address), "--bytes", str(count), "--direct", timeout_seconds=30), serial)
    try:
        memory = data["memoryData"]
        if len(memory) != 1 or int(memory[0]["startAddress"], 16) != address:
            raise ValueError
        values = memory[0]["values"]
        if len(values) != count or any(type(v) is not int or not 0 <= v <= 255 for v in values):
            raise ValueError
        return bytes(values)
    except (KeyError, IndexError, TypeError, ValueError):
        raise TargetUnavailable("Could not verify complete provisioning memory readback") from None


async def provision_managed(stage, logger, context, probe=None, reader=read_memory):
    if stage._settings.chip_erase_mode != "ERASE_NONE":
        raise InfuseProvisioningError("infuse_provisioning requires chip_erase_mode=ERASE_NONE; recover explicitly first")
    require_visual(context)
    context.production["provisioned"] = False
    programmer = stage._programmers[stage._settings.programmer]
    if programmer.target_device != "nrf9151_xxca" or programmer.serial_number is None:
        raise InfuseProvisioningError("Managed provisioning requires an explicit supported Nordic target")
    state = context.production
    identifier = state.get("selected_id")
    if not identifier or state.get("hardware_id") != hardware_id(context):
        raise InfuseProvisioningError("Reserve or validate an existing registration for this MCU in this execution first")
    probe = probe or TargetProbe()
    async def confirm_mcu():
        identity = await probe.external(programmer)
        actual = canonical_id(int.from_bytes(int(identity.hardware_id, 16).to_bytes(8, "little"), "big"))
        if actual != state["hardware_id"]:
            raise InfuseProvisioningError("Connected MCU changed during provisioning")
    await confirm_mcu()
    expected = int(identifier, 16).to_bytes(8, "little")
    current = await reader(programmer, 0xFF8108, 8)
    if current != expected:
        if current != b"\xff" * 8:
            raise InfuseProvisioningError("Chip contains different provisioning data; reconcile and recover explicitly")
        writes = (UicrWrite("infuse_id", 0xFF8108, int(identifier, 16), 64, "little"),)
        path = stage._write_hex_file(writes, context.dut_id)
        from embeint_htf_station.stages.nrfutil import _nrfutil_program_command
        await stage._run_command(_nrfutil_program_command(path, stage._settings, programmer), logger)
    # The CLI's exit status is not used. Match both the MCU and the exact ID
    # read back from the documented Infuse provisioning storage.
    await confirm_mcu()
    if await reader(programmer, 0xFF8108, 8) != expected:
        raise InfuseProvisioningError("Provisioned Infuse ID readback did not match the selected ID")
    context.set_output(stage._settings.name, "infuse.provisioned_id", identifier)
    context.capture("infuse.id", identifier, verified=True)
    context.capture("provisioning.hardware_id", state["hardware_id"], verified=True)
    state.update(provisioned=True, confirmed_id=identifier, provisioning_stage_index=context._stage_index)


class CheckedValidationStage(InfuseValidationStage):
    async def run(self, logger, context):
        if self._settings.validation_policy is None:
            raise InfuseProvisioningError("Guided validation requires an explicit shared validation policy")
        context.production.update(validation_started=True, validation_passed=False)
        context.operator_decisions.pop("led_observation", None)
        result = await super().run(logger, context)
        context.production["validation_passed"] = result.outcome == "passed"
        return result


class GatedRecoverStage(NrfutilDeviceRecoverStage):
    async def run(self, logger, context):
        if context.production.get("validation_started"):
            require_visual(context)
        return await super().run(logger, context)


class ProductionFlashStage:
    def __init__(self, settings, programmers, firmware_cache, probe=None, reader=read_memory, runner=_run_command):
        self.settings, self.programmers, self.cache = settings, programmers, firmware_cache
        self.probe, self.reader, self.runner = probe or TargetProbe(), reader, runner

    async def run(self, logger, context):
        require_visual(context)
        state = context.production
        state["flashed"] = False
        if not state.get("provisioned"):
            raise InfuseProvisioningError("Positive chip confirmation is required before production flash")
        programmer = self.programmers[self.settings.programmer]
        before = await self.reader(programmer, 0xFF8000, 4096)
        if before[0x108:0x110] != int(state["confirmed_id"], 16).to_bytes(8, "little"):
            raise InfuseProvisioningError("Provisioning storage no longer contains the confirmed ID")
        path = await asyncio.to_thread(self.cache.get_file, self.settings.firmware_id, self.settings.firmware_version, self.settings.path)
        firmware_sha = hashlib.sha256(path.read_bytes()).hexdigest()
        class PinnedFile:
            def get_file(self, *_args):
                return path
        result = await FirmwareFlashStage(self.settings, self.programmers, PinnedFile(), self.runner).run(logger, context)
        if result.outcome != "passed":
            return result
        identity = await self.probe.external(programmer)
        if canonical_id(int.from_bytes(int(identity.hardware_id, 16).to_bytes(8, "little"), "big")) != state["hardware_id"]:
            raise TargetUnavailable("MCU changed during production flash")
        after = await self.reader(programmer, 0xFF8000, 4096)
        if before != after:
            raise InfuseProvisioningError("Production flash changed provisioning storage; reconciliation required")
        digest = hashlib.sha256(before).hexdigest()
        for key, value in (("production.flash", firmware_sha), ("production.storage.before", digest), ("production.storage.after", digest)):
            context.capture(key, value, verified=True)
        state.update(flashed=True, firmware_id=self.settings.firmware_id, firmware_sha=firmware_sha,
            storage_sha=digest, flash_stage_index=context._stage_index)
        return result


class ManagedInfuseCommitStage:
    def __init__(self, settings, station_settings, client=None):
        self.settings = settings
        self.client = client or ManagedInfuseClient(station_settings)

    async def run(self, logger, context):
        require_visual(context)
        started = datetime.now(UTC)
        state = context.production
        if not state.get("provisioned") or not state.get("flashed"):
            raise InfuseProvisioningError("Verified provisioning and production flash are required before commit/reuse")
        result = await self.client.post("commit", context, hardwareId=state["hardware_id"], confirmedInfuseId=state["confirmed_id"])
        receipt = result.get("commitReceipt")
        expected = (f"reuse:{state['hardware_id']}:{state['confirmed_id']}" if state["existing"]
            else f"pool:{context.reservations['infuse_id']}")
        if receipt != expected:
            raise InfuseProvisioningError("Cloud commit/reuse receipt does not match this execution")
        context.capture("infuse.commit", receipt, verified=True)
        def reference(key, stage):
            matches = [o for o in context.observations if o.key == key and o.stage_index == stage]
            if len(matches) != 1:
                raise InfuseProvisioningError("Missing or conflicting completion evidence")
            return matches[0].id
        provision, flash = state["provisioning_stage_index"], state["flash_stage_index"]
        context.completion_facts = {
            "confirmedInfuseId": state["confirmed_id"], "hardwareId": state["hardware_id"],
            "provisioningStageIndex": provision, "flashStageIndex": flash, "commitStageIndex": context._stage_index,
            "confirmedIdObservationId": reference("infuse.id", provision), "hardwareObservationId": reference("provisioning.hardware_id", provision),
            "flashObservationId": reference("production.flash", flash), "preFlashObservationId": reference("production.storage.before", flash),
            "postFlashObservationId": reference("production.storage.after", flash), "commitObservationId": reference("infuse.commit", context._stage_index),
            "firmwareId": state["firmware_id"], "firmwareSha256": state["firmware_sha"], "storageSha256": state["storage_sha"],
            "commitReceipt": receipt, "provisioningEvidence": "nordic-uicr-readback",
        }
        return StageResult(self.settings.name, "passed", started, datetime.now(UTC))
