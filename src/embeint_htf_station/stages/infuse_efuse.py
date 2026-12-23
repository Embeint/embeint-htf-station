"""Permanent ESP32 Infuse ID provisioning in eFuse.

Flow: read the chip's factory MAC and user eFuse block (read-only), confirm it
is the chip whose hardware ID was looked up, obtain the Infuse ID for that
hardware ID (Infuse API or ID pool), then:

* same ID already burned  -> pass without burning (idempotent rework)
* different ID burned      -> fail, never overwrite
* blank                    -> burn once, read back and verify

Flashing firmware cannot reach eFuse, so later release images can never replace
the ID. Burning requires ``efuse_burn: true`` on the stage, and the stage refuses
to run once any earlier stage in the run has failed: an irreversible burn must
not follow a failed test.

Reruns: the Infuse API returns the same ID for the same hardware ID, and the
ID pool returns the row already claimed for the same DUT ID, so a rerun on a
burned board matches. With the ID pool, the DUT ID must stay the same across
reruns; a new DUT ID claims a new row and the stage refuses the mismatch.

Outputs: ``provisioning.infuse_id`` (the API value, or the pool value exactly as
reserved so ``commit_variables`` matches), ``efuse.infuse_id`` (``0x`` + 16 hex
digits) and ``efuse.status`` (``burned`` or ``already_provisioned``).
"""
from __future__ import annotations

import asyncio
from datetime import UTC, datetime

from embeint_htf_station.programming.backends.esp_efuse import EfuseError, EspEfuse, check_burnable
from embeint_htf_station.programming.backends.espressif import EsptoolBackend
from embeint_htf_station.programming.interface import ProgrammingError
from embeint_htf_station.programming.registry import create_backend
from embeint_htf_station.stages.base import StageContext, StageLogger, StageResult
from embeint_htf_station.stages.id_pool import IdPoolError, PoolReservation, allocate_variables, store_reservation
from embeint_htf_station.stages.infuse_provisioning import (
    InfuseProvisioningError,
    InfuseProvisioningStage,
    _try_parse_int,
)
from embeint_htf_station.stages.programming import resolve_programmer

INFUSE_ID_KEY = "infuse_id"
_U64_MAX = (1 << 64) - 1


class InfuseEfuseProvisioningStage(InfuseProvisioningStage):
    async def run(self, logger: StageLogger, context: StageContext) -> StageResult:
        started_at = datetime.now(UTC)
        await logger.log("info", "stage started")
        try:
            await self._provision(logger, context)
            outcome = "passed"
            await logger.log("info", "stage passed")
        except (InfuseProvisioningError, IdPoolError, ProgrammingError, OSError) as exc:
            outcome = "failed"
            await logger.log("error", str(exc))
        return StageResult(self._settings.name, outcome, started_at, datetime.now(UTC))

    async def _provision(self, logger: StageLogger, context: StageContext) -> None:
        settings = self._settings
        programmer = resolve_programmer(settings, self._programmers)
        backend = create_backend(programmer, self._run_command, self._backends)
        if not isinstance(backend, EsptoolBackend):
            raise InfuseProvisioningError(f"infuse_efuse_provisioning requires backend esptool, not {backend.name}")
        if not settings.efuse_burn:
            raise InfuseProvisioningError(
                "infuse_efuse_provisioning burns eFuse permanently; set efuse_burn: true to allow it",
            )
        if not context.prerequisites_passed:
            raise InfuseProvisioningError("an earlier stage failed; refusing to burn eFuse on this board")
        efuse = EspEfuse(backend)
        await logger.log("info", backend.describe())
        await logger.log("info", f"Infuse ID location: {efuse.layout.block} offset {efuse.layout.offset}, 8 bytes LE")
        # espefuse (5.x) has no --after option and leaves the chip in the ROM
        # bootloader, so restart it into its firmware whatever the outcome.
        # Restart on success or error; an aborted (cancelled) stage starts no further tools.
        try:
            await self._provision_chip(logger, context, backend, efuse, programmer)
        except Exception:
            await backend.restart_after_espefuse(logger)
            raise
        await backend.restart_after_espefuse(logger)

    async def _provision_chip(
        self, logger: StageLogger, context: StageContext, backend: EsptoolBackend, efuse: EspEfuse,
        programmer: object,
    ) -> None:
        state = await efuse.read_state(logger)
        expected_hardware_id = context.get_output_value("hardware_id")
        if expected_hardware_id is not None and _normalize(expected_hardware_id) != state.factory_mac:
            raise InfuseProvisioningError(
                f"connected chip MAC {state.factory_mac} does not match hardware_id {expected_hardware_id}; "
                "refusing to burn eFuse on a different board",
            )
        current = state.infuse_id(efuse.layout)
        if current == 0:
            check_burnable(state, efuse.layout, efuse.chip)  # before reserving or allocating an ID

        raw_id, reservation = await self._infuse_id(state.factory_mac, programmer, context)
        if reservation is not None:
            # Until it is recorded below, a claimed row must stay traceable from the run.
            context.set_output(self._settings.name, "efuse.claimed_reservation",
                               reservation.reservation_ids.get(INFUSE_ID_KEY, ""))
        claimed = (
            f"; ID pool reservation {reservation.reservation_ids.get(INFUSE_ID_KEY)} for DUT ID {context.dut_id} "
            "was claimed and must be reconciled" if reservation is not None else ""
        )
        try:
            infuse_id = _parse_infuse_id(raw_id)
        except InfuseProvisioningError as exc:
            raise InfuseProvisioningError(f"{exc}{claimed}") from None

        # Allocation can take seconds. Recheck even on an idempotent rerun.
        if await efuse.read_state(logger) != state:
            raise EfuseError(f"connected chip MAC or eFuse data changed during allocation; refusing to burn{claimed}")
        if current == infuse_id:
            self._record(context, reservation)
            self._publish(context, state.factory_mac, raw_id, infuse_id, "already_provisioned")
            await logger.log("info", f"Infuse ID 0x{infuse_id:016X} already burned; nothing to do")
            return
        if current != 0:
            hint = (
                " (rerun with the DUT ID used when this board was burned: the ID pool returns the row "
                f"already claimed for that DUT ID{claimed})" if reservation is not None else ""
            )
            raise EfuseError(
                f"eFuse already holds Infuse ID 0x{current:016X}, expected 0x{infuse_id:016X}; "
                f"eFuse cannot be rewritten{hint}",
            )

        # Record the reservation before the irreversible burn, so a failed burn
        # still leaves it in the run for reconciliation; a mismatch above never does.
        self._record(context, reservation)
        await logger.log("info", f"burning Infuse ID 0x{infuse_id:016X} into eFuse (irreversible)")
        await efuse.burn_infuse_id(infuse_id, state.factory_mac)
        verified = await efuse.read_state(logger)
        if verified.factory_mac != state.factory_mac:
            raise EfuseError("eFuse readback MAC differs from the original chip; reconcile the burn before retrying")
        readback = verified.infuse_id(efuse.layout)
        if readback != infuse_id:
            raise EfuseError(f"eFuse readback 0x{readback:016X} does not match burned Infuse ID 0x{infuse_id:016X}")
        self._publish(context, state.factory_mac, raw_id, infuse_id, "burned")

    def _publish(self, context: StageContext, mac: str, raw_id: str, infuse_id: int, status: str) -> None:
        """Outputs only once the chip holds the ID (the ID pool reservation is recorded just before burning)."""
        name = self._settings.name
        if self._settings.provisioning_source != "id_pool":
            context.set_output(name, f"provisioning.{INFUSE_ID_KEY}", raw_id)
        context.set_output(name, "hardware_id", mac)
        context.set_output(name, "efuse.infuse_id", f"0x{infuse_id:016X}")
        context.set_output(name, "efuse.status", status)

    def _record(self, context: StageContext, reservation: PoolReservation | None) -> None:
        # store_reservation publishes provisioning.infuse_id exactly as reserved;
        # commit_variables compares against it, so it must not be reformatted.
        if reservation is not None:
            store_reservation(context, self._settings.name, reservation)

    async def _infuse_id(
        self, hardware_id: str, programmer: object, context: StageContext,
    ) -> tuple[str, PoolReservation | None]:
        reservation = None
        if self._settings.provisioning_source == "id_pool":
            reservation = await asyncio.to_thread(
                allocate_variables, self._station_settings, context.dut_id,
                (INFUSE_ID_KEY,), self._settings.record_version,
            )
            values = reservation.values
        else:
            # The Infuse API client is synchronous; keep it off the event loop.
            values = await asyncio.to_thread(
                self._resolve_infuse_values, programmer, hardware_id, (INFUSE_ID_KEY,),  # type: ignore[arg-type]
            )
        value = values.get(INFUSE_ID_KEY)
        if value is None or not str(value).strip():
            raise InfuseProvisioningError("provisioning response did not include infuse_id")
        return str(value), reservation


def _normalize(value: object) -> str:
    text = str(value).strip().lower()
    text = text[2:] if text.startswith("0x") else text
    return text.replace(":", "").replace("-", "")


def _parse_infuse_id(value: str) -> int:
    # Same integer forms infuse_provisioning accepts for UICR values.
    parsed = _try_parse_int(value)
    if parsed is None:
        raise InfuseProvisioningError("infuse_id must be a decimal or 0x/0b/0o-prefixed integer")
    if not 0 < parsed < _U64_MAX:
        raise InfuseProvisioningError("infuse_id must be a non-zero 64-bit value other than all ones")
    return parsed
