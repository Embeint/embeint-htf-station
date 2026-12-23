"""Generic programming stages.

Stages own orchestration: programmer lookup, firmware archive resolution,
erase-policy resolution and logging. Backends own vendor commands.
"""
from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime
from pathlib import Path

from embeint_htf_station.config import ProgrammerSettings, StageSettings
from embeint_htf_station.firmware import FirmwareCache, FirmwareError
from embeint_htf_station.programming.backends.nordic import NORDIC_TO_GENERIC
from embeint_htf_station.programming.interface import (
    EraseMode,
    EraseRequiredError,
    Operation,
    MemoryRegion,
    ProgramRequest,
    ProgrammingBackend,
    ProgrammingError,
    require_operation,
)
from embeint_htf_station.programming.registry import BackendFactory, create_backend
from embeint_htf_station.programming.runner import CommandRunner
from embeint_htf_station.stages.base import StageContext, StageLogger, StageResult


class ProgrammingStageError(ProgrammingError):
    """A programming stage is not configured correctly."""


def resolve_programmer(
    settings: StageSettings, programmers: Mapping[str, ProgrammerSettings],
) -> ProgrammerSettings | None:
    if settings.programmer is None:
        return None
    programmer = programmers.get(settings.programmer)
    if programmer is None:
        raise ProgrammingStageError(f"unknown programmer: {settings.programmer}")
    return programmer


def resolve_erase(settings: StageSettings, backend: ProgrammingBackend) -> tuple[EraseMode, str | None]:
    """Return the generic erase mode and an optional vendor-specific override.

    Both ``erase_mode`` and the Nordic ``chip_erase_mode`` default to no erase.
    """
    chip = settings.chip_erase_mode
    if settings.erase_mode is not None:
        erase = EraseMode(settings.erase_mode)
        if "chip_erase_mode" in settings.model_fields_set and NORDIC_TO_GENERIC.get(chip) is not erase:
            raise ProgrammingStageError(
                f"erase_mode {erase.value} conflicts with chip_erase_mode {chip}; set only one",
            )
        if chip != "ERASE_NONE" and backend.name != "nrfutil":
            return erase, chip
        return erase, None
    if chip == "ERASE_NONE":
        return EraseMode.NONE, None
    if backend.name == "nrfutil" and chip in NORDIC_TO_GENERIC:
        return NORDIC_TO_GENERIC[chip], None
    # ERASE_CTRL_AP (Nordic only), or a Nordic mode sent to another backend,
    # which rejects it with guidance to use erase_mode.
    return NORDIC_TO_GENERIC.get(chip, EraseMode.ALL), chip


def preflight_program(settings: StageSettings, backend: ProgrammingBackend) -> tuple[EraseMode, str | None]:
    """Reject an erase policy the backend cannot honour before any download, reservation or command."""
    erase, vendor = resolve_erase(settings, backend)
    capabilities = backend.capabilities
    require_operation(capabilities, Operation.PROGRAM)
    if vendor is not None and backend.name != "nrfutil":
        raise ProgrammingStageError(
            f"chip_erase_mode is a Nordic nrfutil setting and is not supported by backend {backend.name}; "
            "use erase_mode: none, touched_ranges or all",
        )
    if erase not in capabilities.program_erase_modes:
        supported = ", ".join(sorted(mode.value for mode in capabilities.program_erase_modes))
        if erase is EraseMode.NONE:
            message = getattr(backend, "no_erase_message", None)
            raise EraseRequiredError(
                message() if callable(message)
                else f"backend {backend.name} cannot program without erasing; set erase_mode explicitly ({supported})",
            )
        raise ProgrammingStageError(f"backend {backend.name} does not support erase_mode {erase.value}; "
                                    f"supported: {supported}")
    return erase, vendor


def protected_regions(settings: StageSettings, context: StageContext | None = None) -> tuple[MemoryRegion, ...]:
    """Configured protected regions plus regions recorded earlier in this run (e.g. by provisioning)."""
    regions = [MemoryRegion(region.address, region.address + region.size, region.name)
               for region in settings.protected_regions]
    if context is not None:
        regions.extend(MemoryRegion(start, end, name) for name, start, end in context.protected_regions)
    return tuple(regions)


def program_request(
    settings: StageSettings, image: Path, backend: ProgrammingBackend, context: StageContext | None = None,
) -> ProgramRequest:
    erase, vendor = resolve_erase(settings, backend)
    return ProgramRequest(
        image=image,
        erase=erase,
        verify=settings.verify,
        reset_after=settings.reset_after,
        load_address=settings.load_address,
        protected_regions=protected_regions(settings),
        vendor_erase_mode=vendor,
        recorded_regions=protected_regions(settings, context)[len(settings.protected_regions):],
    )


def reject_destructive_with_protected(settings: StageSettings, context: StageContext, operation: str) -> None:
    """Whole-device erase/recover cannot preserve protected data, so refuse instead of ignoring it."""
    regions = protected_regions(settings, context)
    if regions:
        names = ", ".join(region.describe() for region in regions)
        raise ProgrammingStageError(f"{operation} would erase protected regions: {names}")


def required_value(value: str | None, field_name: str) -> str:
    if value is None or not value.strip():
        raise ProgrammingStageError(f"firmware flash stage requires {field_name}")
    return value.strip()


class _BackendStage:
    #: When set, the stage only accepts this backend (legacy vendor-named kinds).
    required_backend: str | None = None

    def __init__(
        self,
        settings: StageSettings,
        programmers: Mapping[str, ProgrammerSettings],
        command_runner: CommandRunner | None = None,
        backends: Mapping[str, BackendFactory] | None = None,
    ) -> None:
        self._settings = settings
        self._programmers = programmers
        self._command_runner = command_runner
        self._backends = backends

    def _backend(self) -> ProgrammingBackend:
        programmer = resolve_programmer(self._settings, self._programmers)
        backend = create_backend(programmer, self._command_runner, self._backends)
        if self.required_backend is not None and backend.name != self.required_backend:
            raise ProgrammingStageError(
                f"stage kind {self._settings.kind} requires backend {self.required_backend}, not {backend.name}",
            )
        return backend

    async def _operate(self, logger: StageLogger, context: StageContext) -> None:
        raise NotImplementedError

    async def run(self, logger: StageLogger, context: StageContext) -> StageResult:
        started_at = datetime.now(UTC)
        await logger.log("info", "stage started")
        try:
            await self._operate(logger, context)
            outcome = "passed"
            await logger.log("info", "stage passed")
        except (ProgrammingError, FirmwareError, OSError) as exc:
            outcome = "failed"
            await logger.log("error", str(exc))
        return StageResult(self._settings.name, outcome, started_at, datetime.now(UTC))


class FirmwareFlashStage(_BackendStage):
    """Resolve a firmware file from the cache and program it through the selected backend."""

    def __init__(
        self,
        settings: StageSettings,
        programmers: Mapping[str, ProgrammerSettings],
        firmware_cache: FirmwareCache,
        command_runner: CommandRunner | None = None,
        backends: Mapping[str, BackendFactory] | None = None,
    ) -> None:
        super().__init__(settings, programmers, command_runner, backends)
        self._firmware_cache = firmware_cache

    async def _operate(self, logger: StageLogger, context: StageContext) -> None:
        backend = self._backend()
        firmware_id = required_value(self._settings.firmware_id, "firmware_id")
        path_in_archive = required_value(self._settings.path, "path")
        await logger.log("info", backend.describe())
        # Validate the erase policy before downloading or touching hardware.
        preflight_program(self._settings, backend)
        await logger.log("info", f"resolving firmware {firmware_id} ({self._settings.firmware_version})")
        firmware_path = self._firmware_cache.get_file(firmware_id, self._settings.firmware_version, path_in_archive)
        await logger.log("info", f"using firmware file {firmware_path}")
        request = program_request(self._settings, firmware_path, backend, context)
        await logger.log("info", f"erase_mode={request.vendor_erase_mode or request.erase.value}, verify={request.verify}")
        await backend.program(request, logger)


class McuEraseStage(_BackendStage):
    """Explicit standalone erase. Requires ``erase_mode`` to be set; never defaults."""

    async def _operate(self, logger: StageLogger, context: StageContext) -> None:
        mode = self._settings.erase_mode
        if mode is None or mode == "none":
            raise ProgrammingStageError("mcu_erase requires an explicit erase_mode (all)")
        if "chip_erase_mode" in self._settings.model_fields_set:
            raise ProgrammingStageError("mcu_erase accepts only erase_mode: all; remove chip_erase_mode")
        reject_destructive_with_protected(self._settings, context, "mcu_erase")
        backend = self._backend()
        await logger.log("info", backend.describe())
        await backend.erase(EraseMode(mode), logger)


class McuRecoverStage(_BackendStage):
    async def _operate(self, logger: StageLogger, context: StageContext) -> None:
        reject_destructive_with_protected(self._settings, context, "recover")
        backend = self._backend()
        await logger.log("info", backend.describe())
        await backend.recover(logger)


class McuResetStage(_BackendStage):
    async def _operate(self, logger: StageLogger, context: StageContext) -> None:
        backend = self._backend()
        await logger.log("info", backend.describe())
        await backend.reset(logger)


class NrfutilDeviceRecoverStage(McuRecoverStage):
    required_backend = "nrfutil"


class NrfutilDeviceResetStage(McuResetStage):
    required_backend = "nrfutil"
