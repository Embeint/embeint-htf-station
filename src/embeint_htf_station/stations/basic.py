from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from http.client import HTTPException
from typing import Protocol
from urllib.error import HTTPError
from urllib.request import Request
from uuid import UUID

import structlog
import aiomqtt

from embeint_htf_station.config import (
    ConfigError, Settings, StageSettings,
    parse_runtime_plans_from_yaml_text,
)
from embeint_htf_station.contracts.mqtt import Command, Heartbeat, HeartbeatActiveLanesItem
from embeint_htf_station.firmware import FirmwareCache
from embeint_htf_station.http_client import open_no_redirect as urlopen
from embeint_htf_station.messaging.client import connect
from embeint_htf_station.messaging.inbox import MessageInbox
from embeint_htf_station.messaging.renewal import CertificateRenewer, CertificateRenewed, renewing_messages
from embeint_htf_station.stages import StageFactory, default_stage_factories
from embeint_htf_station.stages.hardware_id import HardwareIdStage
from embeint_htf_station.stages.infuse_provisioning import InfuseProvisioningStage
from embeint_htf_station.stages.id_pool import AllocateVariablesStage, CommitVariablesStage
from embeint_htf_station.stages.http_request import HttpRequestStage
from embeint_htf_station.stages.infuse_validation import InfuseValidationHook, InfuseValidationStage
from embeint_htf_station.stages.nrfutil import FirmwareFlashStage, NrfutilDeviceRecoverStage, NrfutilDeviceResetStage
from embeint_htf_station.stages.simulated_programmer import SimulatedProgrammerStage
from embeint_htf_station.stations.scheduler import (
    ActiveRun as _ActiveRun,
    LaneActivity as _LaneActivity,
    LaneScheduler,
    QueuedRun as _QueuedRun,
    RunPlan as _RunPlan,
    abort_queued_run,
    active_run_state,
    complete_run_futures,
    find_active_run_by_id,
    run_lane_worker,
)
from embeint_htf_station.stations.command_receipts import CommandConflict, CommandReceiptStore, is_canonical_run_id
from embeint_htf_station.messaging.report_outbox import ReportOutbox
from embeint_htf_station.stations.stage_runner import StageRunner, StageScopedLogger as _StageScopedLogger, TestResult

log = structlog.get_logger(__name__)

StageScopedLogger = _StageScopedLogger

class _Publisher(Protocol):
    async def publish(self, topic: str, payload: str, qos: int = 0) -> None: ...


@dataclass(frozen=True)
class RuntimeConfiguration:
    revision: int
    yaml: str


class BasicStation:
    """Minimal station used to validate the server-to-station pipeline."""

    def __init__(
        self,
        settings: Settings,
        stage_factories: Mapping[str, StageFactory] | None = None,
        infuse_validation_hooks: Sequence[InfuseValidationHook] = (),
    ) -> None:
        self._settings = settings
        self._certificate_renewer = CertificateRenewer(settings)
        self._command_inbox = MessageInbox()
        self._stages = list(settings.stages)
        self._plans = {
            plan.lane: _RunPlan(lane=plan.lane, stages=plan.stages)
            for plan in settings.plans
        } or {
            "default": _RunPlan(lane="default", stages=tuple(settings.stages)),
        }
        self._runtime_config_revision: int | None = None
        self._stage_locks: dict[str, asyncio.Lock] = {}
        self._programmers = {programmer.name: programmer for programmer in settings.programmers}
        self._firmware_cache = FirmwareCache(settings)
        self._command_receipts = CommandReceiptStore(settings)
        self._report_outbox = ReportOutbox(settings)
        self._stage_factories = default_stage_factories()
        self._stage_factories.update({
            "nrfutil_device_recover": lambda stage: NrfutilDeviceRecoverStage(stage, self._programmers),
            "nrfutil_reset": lambda stage: NrfutilDeviceResetStage(stage, self._programmers),
            "firmware_flash": lambda stage: FirmwareFlashStage(stage, self._programmers, self._firmware_cache),
            "hardware_id": lambda stage: HardwareIdStage(stage, self._programmers),
            "infuse_validation": lambda stage: InfuseValidationStage(stage, self._programmers, infuse_validation_hooks),
            "infuse_validation_rtt": lambda stage: InfuseValidationStage(stage, self._programmers, infuse_validation_hooks),
            "reserve_variables": lambda stage: AllocateVariablesStage(stage, self._settings),
            "commit_variables": lambda stage: CommitVariablesStage(stage, self._settings),
            "http_request": HttpRequestStage,
            "allocate_variables": lambda stage: AllocateVariablesStage(stage, self._settings),
            "infuse_provisioning": lambda stage: InfuseProvisioningStage(stage, self._programmers, self._settings),
            "simulated_programmer": lambda stage: SimulatedProgrammerStage(stage, self._programmers),
        })
        from embeint_htf_station.stages.nordic_guided import guided_stage_factories
        self._stage_factories.update(guided_stage_factories(settings, self._programmers, self._firmware_cache))
        if stage_factories:
            self._stage_factories.update(stage_factories)
        self._stage_runner = StageRunner(
            settings,
            self._stage_factories,
            self._stage_locks,
            lambda: self._runtime_config_revision,
            self._publish_heartbeat,
            self._report_outbox,
        )

    async def run_once(self, dut_id: str) -> TestResult:
        await asyncio.to_thread(self._certificate_renewer.check)
        await self._load_runtime_configuration()
        await self._load_station_secrets()
        if self._settings.operator_runtime.operator and self._settings.operator_runtime.operator.transport == "web":
            raise ConfigError("Web plans require a server-bound run; direct hardware execution is unavailable")
        plan = self._default_run_plan()
        async with connect(self._settings) as client:
            self._certificate_renewer.connected()
            return await self._run_test(client, dut_id, run_id=None, stages=plan.stages, lane=plan.lane)

    async def serve_forever(self) -> None:
        while True:
            await asyncio.to_thread(self._certificate_renewer.check)
            try:
                await self._serve_session()
                return
            except CertificateRenewed:
                continue
            except aiomqtt.MqttError:
                log.warning("basic_station.reconnecting", retry_seconds=5)
                await asyncio.sleep(5)

    async def _serve_session(self) -> None:
        await self._load_runtime_configuration()
        secrets_loaded = await self._load_station_secrets()
        if self._settings.operator_runtime.operator and self._settings.operator_runtime.operator.transport == "web":
            from embeint_htf_station.stations.operator_runtime import WebOperatorRuntime
            await WebOperatorRuntime(self).run()
            return
        async with connect(self._settings, inbox=self._command_inbox) as client:
            self._certificate_renewer.connected()
            await self._recover_interrupted_commands(client)
            await client.subscribe(f"{self._settings.topic_prefix}/cmd", qos=1)
            log.info("basic_station.subscribed", topic=f"{self._settings.topic_prefix}/cmd")

            scheduler = LaneScheduler(
                client,
                self._plans,
                self._run_queued_test,
                self._publish_aborted_without_stages,
                self._complete_queued_command,
            )
            scheduler.start()
            heartbeat_task = asyncio.create_task(
                self._serve_heartbeat_loop(
                    client,
                    scheduler.state,
                ),
            )
            report_task = asyncio.create_task(self._report_outbox.serve(client))
            secrets_task = None if secrets_loaded else asyncio.create_task(self._retry_station_secrets())
            try:
                async for message in renewing_messages(client, self._certificate_renewer,
                    lambda: not scheduler.active_lanes and all(q.empty() for q in scheduler.queues.values()),
                    inbox=self._command_inbox):
                    command = self._parse_command(message.payload)
                    if command is None:
                        continue

                    payload = command.payload
                    if not isinstance(payload, dict):
                        log.warning("basic_station.command_missing_payload")
                        continue
                    if command.kind == "ack-report":
                        self._report_outbox.acknowledge(str(payload.get("deliveryId", "")),
                            status=payload.get("status", "accepted"), reason=payload.get("reason"))
                        continue
                    try:
                        claimed = self._command_receipts.claim(command)
                    except CommandConflict:
                        log.error("basic_station.conflicting_command_ignored", command_id=str(command.id))
                        continue
                    if not claimed:
                        log.info("basic_station.command_duplicate", command_id=str(command.id))
                        continue

                    if command.kind == "abort-run":
                        run_id = payload.get("runId")
                        if scheduler.find_active(run_id) is not None:
                            log.info("basic_station.abort_requested", run_id=run_id)
                        await scheduler.abort(run_id)
                        self._command_receipts.complete(command.id)
                        continue

                    if command.kind == "run-batch":
                        queued = await self._enqueue_batch(client, payload, scheduler.queues, command.id)
                        if queued == 0:
                            self._command_receipts.complete(command.id)
                        continue

                    if command.kind != "run-plan":
                        log.info("basic_station.command_ignored", kind=command.kind)
                        self._command_receipts.complete(command.id)
                        continue

                    if not is_canonical_run_id(payload.get("runId")):
                        log.warning("basic_station.command_invalid_run_id")
                        self._command_receipts.complete(command.id)
                        continue
                    dut_id = payload.get("dutId")
                    if not isinstance(dut_id, str) or not dut_id.strip():
                        log.warning("basic_station.command_missing_dut_id")
                        if isinstance(payload.get("runId"), str):
                            await self._publish_terminal_error(client, payload["runId"], "unknown", "command missing DUT ID")
                            self._command_receipts.complete_run(command.id, payload["runId"])
                        else:
                            self._command_receipts.complete(command.id)
                        continue

                    configuration_error = await self._configuration_error(payload.get("configRevision"))
                    if configuration_error is not None:
                        if isinstance(payload.get("runId"), str):
                            await self._publish_terminal_error(client, payload["runId"], dut_id.strip(), configuration_error)
                            self._command_receipts.complete_run(command.id, payload["runId"])
                        else:
                            self._command_receipts.complete(command.id)
                        continue
                    plan = self._run_plan_from_payload(payload)
                    if plan is None:
                        if isinstance(payload.get("runId"), str):
                            await self._publish_terminal_error(client, payload["runId"], dut_id.strip(), "invalid or stale lane command")
                            self._command_receipts.complete_run(command.id, payload["runId"])
                        else:
                            self._command_receipts.complete(command.id)
                        continue
                    run_id = payload.get("runId")
                    if not isinstance(run_id, str) or not run_id.strip():
                        log.warning("basic_station.command_missing_run_id")
                        self._command_receipts.complete(command.id)
                        continue
                    await scheduler.enqueue(_QueuedRun(run_id, dut_id.strip(), plan, {}, command.id))
            finally:
                if secrets_task is not None:
                    secrets_task.cancel()
                    await asyncio.gather(secrets_task, return_exceptions=True)
                report_task.cancel()
                try:
                    await report_task
                except (asyncio.CancelledError, aiomqtt.MqttError):
                    pass
                heartbeat_task.cancel()
                try:
                    await heartbeat_task
                except asyncio.CancelledError:
                    pass
                finally:
                    # A heartbeat can already have failed when MQTT disconnects.
                    # Stop every lane before the outer loop starts another session.
                    await scheduler.stop()

    async def _recover_interrupted_commands(self, client: _Publisher) -> None:
        for receipt in self._command_receipts.incomplete():
            log.warning(
                "basic_station.command_interrupted",
                command_id=str(receipt.command_id),
                kind=receipt.kind,
                runs=len(receipt.runs),
            )
            for run in receipt.runs:
                await self._publish_terminal_error(
                    client,
                    run.run_id,
                    run.dut_id,
                    "station restarted before command completion; hardware execution state is unknown",
                    run.lane,
                )
            self._command_receipts.complete(receipt.command_id)

    def _complete_queued_command(self, queued: _QueuedRun) -> None:
        if queued.command_id is not None and queued.run_id is not None:
            self._command_receipts.complete_run(queued.command_id, queued.run_id)

    async def _enqueue_batch(
        self,
        client: _Publisher,
        payload: dict[str, object],
        lane_queues: Mapping[str, asyncio.Queue[_QueuedRun]],
        command_id: UUID | None = None,
    ) -> int:
        entries = payload.get("runs")
        if not isinstance(entries, list):
            log.warning("basic_station.batch_invalid", error="runs is required")
            return 0
        if any(not isinstance(item, dict) or not is_canonical_run_id(item.get("runId")) for item in entries):
            log.warning("basic_station.batch_invalid", error="canonical UUID run IDs are required")
            for item in entries:
                if (isinstance(item, dict) and is_canonical_run_id(item.get("runId"))
                    and isinstance(item.get("dutId"), str)):
                    await self._publish_terminal_error(
                        client, item.get("runId"), item["dutId"], "batch requires canonical UUID run IDs",
                        str(item.get("lane", "default")),
                    )
            return 0
        command_revision = payload.get("configRevision")
        configuration_error = await self._configuration_error(command_revision)
        if configuration_error is not None:
            log.warning(
                "basic_station.batch_revision_mismatch",
                command_revision=command_revision,
                loaded_revision=self._runtime_config_revision,
            )
            for item in entries:
                if not isinstance(item, dict):
                    continue
                run_id, lane, dut_id = item.get("runId"), item.get("lane"), item.get("dutId")
                if isinstance(run_id, str) and isinstance(dut_id, str):
                    await self._publish_terminal_error(
                        client,
                        run_id,
                        dut_id,
                        configuration_error,
                        lane if isinstance(lane, str) else "default",
                    )
                    if command_id is not None:
                        self._command_receipts.complete_run(command_id, run_id)
            return 0
        futures: dict[tuple[str, str], asyncio.Future[str]] = {}
        parsed: list[tuple[str, str, str]] = []
        for item in entries:
            if not isinstance(item, dict):
                continue
            run_id, lane, dut_id = item.get("runId"), item.get("lane"), item.get("dutId")
            if not all(isinstance(value, str) and value.strip() for value in (run_id, lane, dut_id)) or lane not in self._plans:
                if isinstance(run_id, str) and isinstance(dut_id, str):
                    await self._publish_terminal_error(client, run_id, dut_id, "invalid batch lane or DUT")
                    if command_id is not None:
                        self._command_receipts.complete_run(command_id, run_id)
                continue
            if (lane, "__run__") in futures:
                await self._publish_terminal_error(client, run_id, dut_id, "duplicate lane in batch")
                if command_id is not None:
                    self._command_receipts.complete_run(command_id, run_id)
                continue
            futures[(lane, "__run__")] = asyncio.get_running_loop().create_future()
            for stage in self._plans[lane].stages:
                futures[(lane, stage.name)] = asyncio.get_running_loop().create_future()
            parsed.append((run_id, lane, dut_id))
        for run_id, lane, dut_id in parsed:
            await lane_queues[lane].put(_QueuedRun(run_id, dut_id, self._plans[lane], futures, command_id))
        return len(parsed)

    async def _lane_worker(
        self,
        client: _Publisher,
        lane: str,
        queue: asyncio.Queue[_QueuedRun],
        active_runs: dict[str, _ActiveRun],
        active_lanes: dict[str, _LaneActivity],
    ) -> None:
        await run_lane_worker(
            client,
            lane,
            queue,
            active_runs,
            active_lanes,
            self._run_test,
            self._publish_aborted_without_stages,
        )

    async def _abort_queued_run(self, client: _Publisher, queues: Mapping[str, asyncio.Queue[_QueuedRun]], run_id: object) -> None:
        await abort_queued_run(client, queues, run_id, self._publish_aborted_without_stages)

    async def _publish_aborted_without_stages(
        self, client: _Publisher, run_id: str | None, dut_id: str, lane: str,
    ) -> None:
        await self._stage_runner.publish_aborted(client, run_id, dut_id, lane)

    async def _publish_terminal_error(
        self, client: _Publisher, run_id: str | None, dut_id: str, reason: str, lane: str = "default",
    ) -> None:
        if run_id is not None and not is_canonical_run_id(run_id):
            # Old receipts may contain IDs accepted by earlier runtimes. Retire
            # them without constructing a UUID-constrained report on reconnect.
            log.warning("basic_station.invalid_run_id_not_reportable")
            return
        await self._stage_runner.publish_terminal_error(client, run_id, dut_id, reason, lane)

    async def _configuration_error(self, command_revision: object) -> str | None:
        loaded = self._runtime_config_revision
        if type(command_revision) is not int or command_revision < 1 or command_revision != loaded:
            return f"configuration revision mismatch: command={command_revision}, loaded={loaded}; restart station"
        try:
            current = await asyncio.to_thread(self._fetch_runtime_configuration)
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            return "cannot verify current server configuration; run rejected"
        if current.revision != loaded:
            return f"server configuration changed: current={current.revision}, loaded={loaded}; restart station"
        return None

    async def _run_queued_test(
        self,
        client: _Publisher,
        dut_id: str,
        run_id: str | None,
        *,
        stages: Sequence[StageSettings] | None = None,
        lane: str = "default",
        publish_idle_on_finish: bool = True,
        batch_results: Mapping[tuple[str, str], asyncio.Future[str]] | None = None,
        activity: _LaneActivity | None = None,
    ) -> TestResult:
        # Recheck after queueing, before touching hardware. Configuration stays
        # immutable for this MQTT session, including while another lane runs.
        reason = await self._configuration_error(self._runtime_config_revision)
        if reason is None:
            return await self._run_test(
                client, dut_id, run_id, stages=stages, lane=lane,
                publish_idle_on_finish=publish_idle_on_finish,
                batch_results=batch_results, activity=activity,
            )
        for (result_lane, _), future in (batch_results or {}).items():
            if result_lane == lane and not future.done():
                future.set_result("error")
        await self._publish_terminal_error(client, run_id, dut_id, reason, lane)
        now = datetime.now(UTC)
        return TestResult(run_id, dut_id, "error", self._runtime_config_revision, now, now, (), lane=lane)

    async def _run_test(
        self,
        client: _Publisher,
        dut_id: str,
        run_id: str | None,
        *,
        stages: Sequence[StageSettings] | None = None,
        lane: str = "default",
        publish_idle_on_finish: bool = True,
        batch_results: Mapping[tuple[str, str], asyncio.Future[str]] | None = None,
        activity: _LaneActivity | None = None,
    ) -> TestResult:
        run_stages = tuple(stages) if stages is not None else tuple(self._stages)
        return await self._stage_runner.run(
            client,
            dut_id,
            run_id,
            stages=run_stages,
            lane=lane,
            publish_idle_on_finish=publish_idle_on_finish,
            batch_results=batch_results,
            activity=activity,
        )

    def _default_run_plan(self) -> _RunPlan:
        if len(self._plans) == 1:
            return next(iter(self._plans.values()))
        if "default" in self._plans:
            return self._plans["default"]
        raise ConfigError("multiple station lanes are configured; run command requires a lane")

    def _run_plan_from_payload(self, payload: dict[str, object]) -> _RunPlan | None:
        requested_lane = payload.get("lane")
        if requested_lane is None or requested_lane == "":
            try:
                return self._default_run_plan()
            except ConfigError as exc:
                log.warning("basic_station.command_missing_lane", error=str(exc))
                return None
        if not isinstance(requested_lane, str):
            log.warning("basic_station.command_invalid_lane", lane=requested_lane)
            return None

        plan = self._plans.get(requested_lane.strip())
        if plan is None:
            log.warning("basic_station.command_unknown_lane", lane=requested_lane)
            return None
        return plan

    @staticmethod
    def _active_run_state(
        active_runs: Mapping[str, _ActiveRun],
        active_lanes: Mapping[str, _LaneActivity],
    ) -> tuple[str, str | None, tuple[_LaneActivity, ...]]:
        return active_run_state(active_runs, active_lanes)

    @staticmethod
    def _find_active_run_by_id(
        active_runs: Mapping[str, _ActiveRun],
        run_id: object,
    ) -> asyncio.Task[object] | None:
        return find_active_run_by_id(active_runs, run_id)

    @staticmethod
    def _complete_run_futures(queued: _QueuedRun, outcome: str) -> None:
        complete_run_futures(queued, outcome)

    @staticmethod
    def _parse_command(payload: bytes | bytearray | memoryview) -> Command | None:
        try:
            decoded = bytes(payload).decode("utf-8")
            command = Command.model_validate_json(decoded)
        except (UnicodeDecodeError, ValueError):
            log.warning("basic_station.command_invalid_json")
            return None

        return command

    async def _publish_heartbeat(
        self,
        client: _Publisher,
        status: str,
        run_id: str | None = None,
        active_lanes: Sequence[_LaneActivity] | None = None,
    ) -> None:
        payload = Heartbeat(
            ts=datetime.now(UTC),
            supportsCommandReceipts=True,
            commandReceiptIds=list(self._command_receipts.receipt_ids()),
            status=status,
            currentRunId=run_id,
            activeLanes=[
                HeartbeatActiveLanesItem(
                    lane=activity.lane,
                    runId=activity.run_id,
                    dutId=activity.dut_id,
                    status=activity.status,
                    currentStage=activity.current_stage,
                    waitingReason=activity.waiting_reason,
                )
                for activity in active_lanes or ()
            ],
        ).model_dump_json(by_alias=True)
        await client.publish(f"{self._settings.topic_prefix}/heartbeat", payload=payload, qos=1)

    async def _serve_heartbeat_loop(
        self,
        client: _Publisher,
        get_state: Callable[[], tuple[str, str | None, Sequence[_LaneActivity]]],
        interval_s: float = 5.0,
    ) -> None:
        while True:
            status, run_id, active_lanes = get_state()
            await self._publish_heartbeat(client, status, run_id=run_id, active_lanes=active_lanes)
            await asyncio.sleep(interval_s)

    async def _publish_stage_update(
        self,
        client: _Publisher,
        lane: str,
        run_id: str | None,
        index: int,
        name: str,
        status: str,
    ) -> None:
        await self._stage_runner.publish_stage_update(client, lane, run_id, index, name, status)

    async def _publish_result(self, client: _Publisher, result: TestResult, lane: str) -> None:
        await self._stage_runner.publish_result(client, result, lane)

    async def _load_runtime_configuration(self) -> RuntimeConfiguration:
        # A failed fetch must not retain either a local fallback or an earlier session.
        self._runtime_config_revision = None
        self._plans = {}
        self._stages = []
        try:
            config = await asyncio.to_thread(self._fetch_runtime_configuration)
            if type(config.revision) is not int or config.revision < 1:
                raise ConfigError("configuration revision must be a positive integer")
            _, plans = parse_runtime_plans_from_yaml_text(config.yaml, self._settings.programmers)
            from pathlib import Path
            from embeint_htf_station.config import _parse_yaml_text
            from embeint_htf_station.operator_config import parse_operator_runtime
            runtime = parse_operator_runtime(_parse_yaml_text(config.yaml, Path("<runtime-yaml>")))
        except (OSError, HTTPException, ValueError, KeyError, TypeError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            log.error("basic_station.configuration_unavailable", error=type(exc).__name__)
            raise ConfigError("valid server configuration is required; station cannot run") from None
        self._settings.operator_runtime = runtime
        self._plans = {plan.lane: _RunPlan(plan.lane, plan.stages) for plan in plans}
        self._stages = list(next(iter(self._plans.values())).stages)
        self._runtime_config_revision = config.revision
        log.info("basic_station.configuration_loaded", revision=config.revision, stages=len(self._stages))
        return config

    def _fetch_runtime_configuration(self, run_id: str | None = None) -> RuntimeConfiguration:
        url = f"{self._settings.api_base_url.rstrip('/')}/api/v1/stations/{self._settings.station_id}/configuration"
        if run_id is not None:
            url += f"?runId={UUID(run_id)}"
        headers = {"Accept": "application/json"}
        if self._settings.station_key:
            headers["X-Station-Key"] = self._settings.station_key

        request = Request(url, headers=headers, method="GET")
        with urlopen(request, timeout=5) as response:
            body = response.read().decode("utf-8")

        payload = json.loads(body)
        revision, runtime_yaml = payload["revision"], payload["runtimeYaml"]
        if type(revision) is not int or revision < 1 or not isinstance(runtime_yaml, str):
            raise ValueError("invalid runtime configuration response")
        return RuntimeConfiguration(revision=revision, yaml=runtime_yaml)

    async def _load_station_secrets(self) -> bool:
        if not self._settings.station_key:
            self._settings.station_secrets = {}
            return True
        # Fail closed on an unsuccessful pull. A station should never continue
        # with a stale credential after an operator has rotated or deleted it.
        self._settings.station_secrets = {}
        try:
            values = await asyncio.to_thread(self._fetch_station_secrets)
        except (OSError, HTTPException, ValueError, KeyError) as exc:
            if isinstance(exc, HTTPError):
                exc.close()
            # Runs snapshot only fresh values; require_secret rejects an absent
            # credential while stages without secrets can still use MQTT.
            log.warning("basic_station.secrets_pull_failed", error=type(exc).__name__, retry_seconds=5)
            return False
        self._settings.station_secrets = values
        log.info("basic_station.secrets_loaded", count=len(values))
        return True

    async def _retry_station_secrets(self, retry_seconds: float = 5) -> None:
        while True:
            await asyncio.sleep(retry_seconds)
            if await self._load_station_secrets():
                return

    def _fetch_station_secrets(self) -> dict[str, str]:
        url = f"{self._settings.api_base_url.rstrip('/')}/api/v1/stations/{self._settings.station_id}/secrets/values"
        request = Request(url, headers={
            "Accept": "application/json",
            "X-Station-Key": self._settings.station_key or "",
        }, method="GET")
        with urlopen(request, timeout=5) as response:
            body = response.read(1_048_577)
        if len(body) > 1_048_576:
            raise ValueError("station secret response is too large")
        payload = json.loads(body)
        if not isinstance(payload, dict):
            raise ValueError("invalid station secret response")
        values = payload["secrets"]
        if not isinstance(values, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in values.items()):
            raise ValueError("invalid station secret response")
        return values
