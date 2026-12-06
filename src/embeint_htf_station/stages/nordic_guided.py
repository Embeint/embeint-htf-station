"""Shared Nordic guided stages; consumers supply board and firmware YAML."""
import asyncio
from datetime import UTC, datetime

from embeint_htf_station.stages.base import StageResult
from embeint_htf_station.stages.hardware_id import HardwareIdStage
from embeint_htf_station.stages.nrfutil import FirmwareFlashStage, _run_command
from embeint_htf_station.stages.managed_infuse import (
    CheckedValidationStage, GatedRecoverStage, ManagedInfuseReserveStage,
    ManagedInfuseCommitStage, ProductionFlashStage,
)
from embeint_htf_station.stages.target_connection import TargetProbe, TargetCheckedStage, WaitForTargetStage


class ModemFirmwareUpgradeStage:
    def __init__(self, settings, programmers, cache, runner=_run_command):
        self.settings, self.programmers, self.cache, self.runner = settings, programmers, cache, runner

    async def run(self, logger, context):
        started = datetime.now(UTC)
        programmer = self.programmers[self.settings.programmer]
        if programmer.target_device != "nrf9151_xxca" or programmer.serial_number is None or not self.settings.firmware_id:
            raise ValueError("Modem upgrade requires an explicit supported nRF91 target and firmware")
        archive = await asyncio.to_thread(self.cache.get_archive, self.settings.firmware_id, self.settings.firmware_version)
        if archive.suffix.lower() != ".zip":
            raise ValueError("Modem firmware artifact must be a ZIP")
        await self.runner(("nrfutil", "91", "modem-firmware-upgrade", "--firmware", str(archive),
            "--serial-number", str(programmer.serial_number)), logger)
        return StageResult(self.settings.name, "passed", started, datetime.now(UTC))


def guided_stage_factories(settings, programmers, cache, probe=None):
    probe = probe or TargetProbe()
    def checked(stage, implementation):
        return TargetCheckedStage(implementation, stage, programmers, probe)
    return {
        "nordic_wait_for_target": lambda s: WaitForTargetStage(s, programmers, probe),
        "nordic_checked_recover": lambda s: checked(s, GatedRecoverStage(s, programmers)),
        "nordic_checked_firmware_flash": lambda s: checked(s, FirmwareFlashStage(s, programmers, cache)),
        "nordic_checked_modem_upgrade": lambda s: checked(s, ModemFirmwareUpgradeStage(s, programmers, cache)),
        "nordic_checked_validation": lambda s: checked(s, CheckedValidationStage(s, programmers)),
        "nordic_checked_hardware_id": lambda s: checked(s, HardwareIdStage(s, programmers)),
        "nordic_production_flash": lambda s: checked(s, ProductionFlashStage(s, programmers, cache, probe)),
        "infuse_reserve": lambda s: ManagedInfuseReserveStage(s, settings),
        "infuse_commit": lambda s: ManagedInfuseCommitStage(s, settings),
    }
