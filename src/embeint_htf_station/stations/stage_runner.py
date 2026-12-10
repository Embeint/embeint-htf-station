from __future__ import annotations

import asyncio
from contextvars import ContextVar
import re
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Protocol
from uuid import UUID, uuid4

import structlog

from embeint_htf_station.config import Settings, StageSettings
from embeint_htf_station.contracts.mqtt import ProductionCompletionFacts, RunObservation, Stage, TestResult as MqttTestResult, TestResultStagesItem
from embeint_htf_station.messaging.batch_logger import BatchLogger
from embeint_htf_station.messaging.report_outbox import ReportOutbox
from embeint_htf_station.stages import StageContext, StageFactory, StageObservation, StageResult, create_stage
from embeint_htf_station.stations.scheduler import LaneActivity

log = structlog.get_logger(__name__)
_execution: ContextVar[dict | None] = ContextVar("stage_execution", default=None)

_ANSI_ESCAPE_RE = re.compile(r"\x1b(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")


class Publisher(Protocol):
    async def publish(self, topic: str, payload: str, qos: int = 0) -> None: ...


@dataclass(frozen=True)
class TestResult:
    run_id: str | None
    dut_id: str
    outcome: str
    config_revision: int | None
    started_at: datetime
    finished_at: datetime
    stages: tuple[StageResult, ...]
    lane: str = "default"
    execution_id: str | None = None
    epoch_id: str | None = None
    completion_facts: dict | None = None

    def report(self) -> dict[str, object]:
        """Return a JSON-ready DUT test report without console logs."""
        return _report_model(self).model_dump(mode="json", by_alias=True, exclude_none=True)

    @property
    def observations(self) -> tuple[StageObservation, ...]:
        """All captured observations, with their original stage provenance."""
        return tuple(item for stage in self.stages for item in stage.observations)

    @property
    def captured_values(self) -> dict[str, str]:
        """Latest successful values in this run; full history remains in observations."""
        return {item.key: item.value for item in self.observations if item.verified}


class StageScopedLogger:
    def __init__(
        self,
        logger: BatchLogger,
        stage_name: str,
        *,
        dut_id: str | None = None,
        run_id: str | None = None,
    ) -> None:
        self._logger = logger
        self._stage_name = stage_name
        self.dut_id = dut_id
        self.run_id = run_id

    async def start(self) -> None:
        formatted = f"======={self._stage_name}======="
        print(formatted)
        await self._logger.log("info", formatted)

    async def log(self, level: str, msg: str) -> None:
        timestamp = datetime.now(UTC).isoformat(timespec="milliseconds")
        msg = sanitize_log_text(msg)
        formatted = f"[{timestamp}][{self._stage_name}] - {msg}"
        print(formatted)
        await self._logger.log(level, formatted)


def sanitize_log_text(value: str) -> str:
    return _ANSI_ESCAPE_RE.sub("", value).replace("\x00", "")


HeartbeatPublisher = Callable[
    [Publisher, str, str | None, Sequence[LaneActivity] | None],
    Awaitable[None],
]


class StageRunner:
    def __init__(
        self,
        settings: Settings,
        stage_factories: Mapping[str, StageFactory],
        stage_locks: dict[str, asyncio.Lock],
        get_config_revision: Callable[[], int | None],
        publish_heartbeat: HeartbeatPublisher,
        outbox: ReportOutbox | None = None,
    ) -> None:
        self._settings = settings
        self._stage_factories = stage_factories
        self._stage_locks = stage_locks
        self._get_config_revision = get_config_revision
        self._publish_heartbeat = publish_heartbeat
        self._outbox = outbox

    async def run(
        self,
        client: Publisher,
        dut_id: str,
        run_id: str | None,
        *,
        stages: Sequence[StageSettings],
        lane: str = "default",
        publish_idle_on_finish: bool = True,
        batch_results: Mapping[tuple[str, str], asyncio.Future[str]] | None = None,
        activity: LaneActivity | None = None,
        operator_service=None,
        execution_id: str | None = None,
        epoch_id: str | None = None,
        config_revision: int | None = None,
    ) -> TestResult:
        execution: dict = {"execution_id": execution_id, "epoch_id": epoch_id, "revision": config_revision,
                           "stage_execution_id": None}
        token = _execution.set(execution)
        started_at = datetime.now(UTC)
        logger = BatchLogger(client, f"{self._settings.topic_prefix}/log", run_id=run_id, lane=lane)
        run_stages = tuple(stages)
        reservation_workflow = any(
            stage.kind in {"reserve_variables", "allocate_variables", "commit_variables"}
            or (stage.kind == "infuse_provisioning" and stage.provisioning_source == "id_pool")
            for stage in run_stages
        )
        stop_on_failure = self._settings.operator_runtime.failure_policy == "stop"
        check_dependencies = batch_results is not None or reservation_workflow or stop_on_failure
        completed_stages: list[StageResult] = []
        current_index = 0
        run_context = StageContext(dut_id=dut_id, run_id=run_id, secrets=self._settings.station_secrets)
        operator_settings = self._settings.operator_runtime.operator
        run_context.operator_transport = operator_settings.transport if operator_settings else "desktop"
        active_started_at: datetime | None = None
        await logger.start()
        try:
            from embeint_htf_station.operator import OperatorAborted, OperatorConfigurationError
            if self._settings.operator_runtime.operator and self._settings.operator_runtime.operator.transport == "web":
                if operator_service is None or not execution_id or epoch_id != operator_service.epoch_id:
                    raise OperatorConfigurationError("Web interactions require a live server-bound execution")
                if set(self._settings.operator_runtime.required_capabilities) - set(self._settings.capabilities):
                    raise OperatorConfigurationError("Required station/plugin capabilities are unavailable")
            # Check all declared dependencies before any stage can touch hardware
            # or an external service. This run keeps its immutable secret snapshot.
            for stage_settings in run_stages:
                for name in stage_settings.required_secrets:
                    run_context.require_secret(name)
            await self._publish_heartbeat(client, "running", run_id, [activity] if activity else None)
            await logger.log("info", f"starting basic test for DUT {dut_id} on lane {lane}")
            if not run_stages:
                raise ValueError("run plan must contain at least one stage")
            for index, stage in enumerate(run_stages):
                await self.publish_stage_update(client, lane, run_id, index, stage.name, "pending")

            for index, stage_settings in enumerate(run_stages):
                current_index = index
                dependency_failure = await self._wait_for_dependencies(
                    client,
                    logger,
                    lane,
                    run_id,
                    index,
                    stage_settings,
                    run_stages,
                    batch_results,
                    check_dependencies,
                    reservation_workflow,
                    activity,
                    completed_stages,
                    started_at,
                    dut_id,
                )
                if dependency_failure is not None:
                    return dependency_failure

                if activity is not None:
                    activity.status = "running"
                    activity.current_stage = stage_settings.name
                    activity.waiting_reason = None
                run_context.begin_stage(index, stage_settings.name)
                execution["stage_execution_id"] = run_context.stage_execution_id
                if operator_service is not None:
                    run_context.operator = operator_service.for_stage({
                        "orgId": str(UUID(self._settings.org_id)), "stationId": str(UUID(self._settings.station_id)),
                        "runId": run_id, "lane": lane, "configRevision": self._revision(), "executionId": execution_id,
                        "stageExecutionId": run_context.stage_execution_id, "stageIndex": index,
                    }, stage_settings.prompt, activity)
                await self.publish_stage_update(client, lane, run_id, index, stage_settings.name, "running")
                active_started_at = datetime.now(UTC)
                stage_result = await self._execute_stage(
                    client,
                    logger,
                    run_context,
                    lane,
                    run_id,
                    index,
                    stage_settings,
                    activity,
                )
                observations, issues = run_context.finish_captures(stage_result.outcome, stage_settings.capture)
                stage_result = replace(stage_result, observations=observations, capture_issues=issues)
                for issue in issues:
                    await logger.log("warning", issue)
                completed_stages.append(stage_result)
                execution["completion_facts"] = run_context.completion_facts
                active_started_at = None
                run_context.prerequisites_passed &= stage_result.outcome == "passed"
                complete_stage_future(batch_results, lane, stage_result.name, stage_result.outcome)
                await self.publish_stage_update(
                    client, lane, run_id, index, stage_result.name, stage_result.outcome,
                    dut_id=dut_id, observations=stage_result.observations, capture_issues=stage_result.capture_issues,
                )
                if stage_result.outcome != "passed" and (stop_on_failure or any(s.kind == "commit_variables" for s in run_stages)):
                    await self._abort_remaining(client, lane, run_id, run_stages, index + 1, batch_results)
                    result = self._result(run_id, dut_id, stage_result.outcome if stop_on_failure else "failed", started_at, completed_stages, lane=lane)
                    await self.publish_result(client, result, lane)
                    return result

            outcome = "passed" if all(stage.outcome == "passed" for stage in completed_stages) else "failed"
            result = self._result(run_id, dut_id, outcome, started_at, completed_stages, lane=lane)
            await logger.log("info", f"basic test {outcome} for DUT {dut_id}")
            await self.publish_result(client, result, lane)
            log.info("stage_runner.finished", dut_id=dut_id, outcome=outcome)
            return result
        except (asyncio.CancelledError, OperatorAborted):
            if active_started_at is not None:
                settings = run_stages[current_index]
                observations, issues = run_context.finish_captures("aborted", settings.capture)
                completed_stages.append(StageResult(
                    settings.name, "aborted", active_started_at, datetime.now(UTC), observations, issues,
                ))
            return await self._finish_interrupted(
                client,
                logger,
                run_id,
                dut_id,
                lane,
                run_stages,
                current_index,
                completed_stages,
                batch_results,
                started_at,
                "aborted",
                "basic test aborted",
            )
        except Exception as exception:
            if active_started_at is not None:
                settings = run_stages[current_index]
                observations, issues = run_context.finish_captures("error", settings.capture)
                completed_stages.append(StageResult(
                    settings.name, "error", active_started_at, datetime.now(UTC), observations, issues,
                ))
            log.exception("stage_runner.failed", run_id=run_id, dut_id=dut_id)
            return await self._finish_interrupted(
                client,
                logger,
                run_id,
                dut_id,
                lane,
                run_stages,
                current_index,
                completed_stages,
                batch_results,
                started_at,
                "error",
                f"basic test failed: {exception}",
            )
        finally:
            await logger.stop()
            if publish_idle_on_finish:
                await self._publish_heartbeat(client, "idle", None, None)
            _execution.reset(token)

    def _revision(self) -> int | None:
        execution = _execution.get()
        return execution["revision"] if execution and execution["revision"] is not None else self._get_config_revision()

    async def _wait_for_dependencies(
        self,
        client: Publisher,
        logger: BatchLogger,
        lane: str,
        run_id: str | None,
        index: int,
        stage_settings: StageSettings,
        run_stages: tuple[StageSettings, ...],
        batch_results: Mapping[tuple[str, str], asyncio.Future[str]] | None,
        check_dependencies: bool,
        reservation_workflow: bool,
        activity: LaneActivity | None,
        completed_stages: list[StageResult],
        started_at: datetime,
        dut_id: str,
    ) -> TestResult | None:
        dependencies = stage_settings.after if check_dependencies else ()
        for dependency in dependencies:
            if activity is not None:
                activity.status = "blocked"
                activity.current_stage = stage_settings.name
                activity.waiting_reason = f"Waiting for {dependency.lane}.{dependency.stage}"
            await self.publish_stage_update(client, lane, run_id, index, stage_settings.name, "blocked")
            if dependency.lane == lane:
                # This lane runs sequentially, including outside a batch. Only an
                # already completed stage can satisfy one of its prerequisites.
                prerequisite_outcome = next(
                    (stage.outcome for stage in completed_stages if stage.name == dependency.stage), None,
                )
            else:
                prerequisite = batch_results.get((dependency.lane, dependency.stage)) if batch_results is not None else None
                prerequisite_outcome = await asyncio.shield(prerequisite) if prerequisite is not None else None
            if activity is not None:
                activity.status = "running"
                activity.waiting_reason = None
            required_outcome = "passed" if reservation_workflow else dependency.outcome
            if dependency.outcome == required_outcome and prerequisite_outcome == required_outcome:
                continue

            now = datetime.now(UTC)
            failed = StageResult(stage_settings.name, "failed", now, now)
            completed_stages.append(failed)
            complete_stage_future(batch_results, lane, failed.name, "failed")
            await self.publish_stage_update(client, lane, run_id, index, failed.name, "failed")
            await self._abort_remaining(client, lane, run_id, run_stages, index + 1, batch_results)
            result = self._result(run_id, dut_id, "failed", started_at, completed_stages, now, lane=lane)
            await logger.log(
                "error",
                f"dependency {dependency.lane}.{dependency.stage} did not satisfy required {required_outcome} outcome",
            )
            await self.publish_result(client, result, lane)
            return result
        return None

    async def _execute_stage(
        self,
        client: Publisher,
        logger: BatchLogger,
        run_context: StageContext,
        lane: str,
        run_id: str | None,
        index: int,
        stage_settings: StageSettings,
        activity: LaneActivity | None,
    ) -> StageResult:
        stage_logger = StageScopedLogger(logger, stage_settings.name, dut_id=run_context.dut_id, run_id=run_id)
        await stage_logger.start()
        lock_names = sorted(stage_settings.locks)
        locks = [self._stage_locks.setdefault(name, asyncio.Lock()) for name in lock_names]
        acquired_locks: list[asyncio.Lock] = []
        try:
            for lock_name, lock in zip(lock_names, locks, strict=True):
                if lock.locked():
                    if activity is not None:
                        activity.status = "blocked"
                        activity.waiting_reason = f"Waiting for resource lock {lock_name}"
                    await self.publish_stage_update(client, lane, run_id, index, stage_settings.name, "blocked")
                await lock.acquire()
                acquired_locks.append(lock)
            if activity is not None:
                activity.status = "running"
                activity.waiting_reason = None
            if acquired_locks and (_execution.get() or {}).get("execution_id"):
                await self.publish_stage_update(client, lane, run_id, index, stage_settings.name, "running")
            return await create_stage(stage_settings, self._stage_factories).run(stage_logger, run_context)
        finally:
            for lock in reversed(acquired_locks):
                lock.release()

    async def _finish_interrupted(
        self,
        client: Publisher,
        logger: BatchLogger,
        run_id: str | None,
        dut_id: str,
        lane: str,
        run_stages: tuple[StageSettings, ...],
        current_index: int,
        completed_stages: list[StageResult],
        batch_results: Mapping[tuple[str, str], asyncio.Future[str]] | None,
        started_at: datetime,
        outcome: str,
        message: str,
    ) -> TestResult:
        status = "aborted" if outcome == "aborted" else "error"
        await self._mark_remaining(client, lane, run_id, run_stages, current_index, batch_results, status)
        result = self._result(run_id, dut_id, outcome, started_at, completed_stages, lane=lane)
        await logger.log("warning" if outcome == "aborted" else "error", f"{message} for DUT {dut_id}")
        await self.publish_result(client, result, lane)
        log.info("stage_runner.finished", dut_id=dut_id, outcome=outcome)
        return result

    async def _mark_remaining(
        self,
        client: Publisher,
        lane: str,
        run_id: str | None,
        run_stages: tuple[StageSettings, ...],
        start_index: int,
        batch_results: Mapping[tuple[str, str], asyncio.Future[str]] | None,
        first_status: str,
    ) -> None:
        for index, stage in enumerate(run_stages[start_index:], start_index):
            status = first_status if index == start_index else "aborted"
            complete_stage_future(batch_results, lane, stage.name, status)
            await self.publish_stage_update(client, lane, run_id, index, stage.name, status)

    async def _abort_remaining(
        self,
        client: Publisher,
        lane: str,
        run_id: str | None,
        run_stages: tuple[StageSettings, ...],
        start_index: int,
        batch_results: Mapping[tuple[str, str], asyncio.Future[str]] | None,
    ) -> None:
        await self._mark_remaining(client, lane, run_id, run_stages, start_index, batch_results, "aborted")

    def _result(
        self,
        run_id: str | None,
        dut_id: str,
        outcome: str,
        started_at: datetime,
        stages: Sequence[StageResult],
        finished_at: datetime | None = None,
        *,
        lane: str = "default",
    ) -> TestResult:
        return TestResult(
            run_id,
            dut_id,
            outcome,
            self._revision(),
            started_at,
            finished_at or datetime.now(UTC),
            tuple(stages),
            lane,
            (_execution.get() or {}).get("execution_id"),
            (_execution.get() or {}).get("epoch_id"),
            (_execution.get() or {}).get("completion_facts") if outcome == "passed" else None,
        )

    async def publish_aborted(self, client: Publisher, run_id: str | None, dut_id: str, lane: str) -> None:
        now = datetime.now(UTC)
        await self.publish_result(
            client,
            TestResult(run_id, dut_id, "aborted", self._revision(), now, now, ()),
            lane,
        )

    async def publish_terminal_error(
        self,
        client: Publisher,
        run_id: str | None,
        dut_id: str,
        reason: str,
        lane: str = "default",
    ) -> None:
        now = datetime.now(UTC)
        logger = BatchLogger(client, f"{self._settings.topic_prefix}/log", run_id=run_id, lane=lane)
        await logger.start()
        try:
            await logger.log("error", reason)
        finally:
            await logger.stop()
        await self.publish_result(
            client,
            TestResult(run_id, dut_id, "error", self._revision(), now, now, ()),
            lane,
        )

    async def publish_stage_update(
        self,
        client: Publisher,
        lane: str,
        run_id: str | None,
        index: int,
        name: str,
        status: str,
        *,
        dut_id: str | None = None,
        observations: Sequence[StageObservation] = (),
        capture_issues: Sequence[str] = (),
    ) -> None:
        execution = _execution.get() or {}
        delivery_id = uuid4() if run_id and (observations or capture_issues or execution.get("execution_id")) else None
        payload = Stage(
            deliveryId=delivery_id,
            dutId=dut_id,
            configRevision=self._revision(),
            executionId=execution.get("execution_id"),
            epochId=execution.get("epoch_id"),
            stageExecutionId=execution.get("stage_execution_id"),
            observations=[_wire_observation(item) for item in observations] if run_id else [],
            captureIssues=list(capture_issues),
            ts=datetime.now(UTC),
            runId=run_id,
            lane=lane,
            index=index,
            name=name,
            status=status,
        ).model_dump_json(by_alias=True)
        await self._publish_report(client, "stage", payload, delivery_id)
        if status == "running" and delivery_id and execution.get("execution_id") and self._outbox:
            await self._outbox.wait_accepted(str(delivery_id))

    async def publish_result(self, client: Publisher, result: TestResult, lane: str) -> None:
        observations = [item for stage in result.stages for item in stage.observations]
        issues = [f"{stage.name}: {issue}" for stage in result.stages for issue in stage.capture_issues]
        delivery_id = uuid4() if result.run_id and (observations or issues or result.execution_id) else None
        payload = _report_model(replace(result, lane=lane)).model_copy(
            update={"delivery_id": delivery_id, "observations": [_wire_observation(item) for item in observations] if result.run_id else []},
        ).model_dump_json(by_alias=True)
        await self._publish_report(client, "result", payload, delivery_id)

    async def _publish_report(self, client: Publisher, kind: str, payload: str, delivery_id: UUID | None) -> None:
        topic = f"{self._settings.topic_prefix}/{kind}"
        stored = False
        if delivery_id is not None and self._outbox is not None:
            try:
                self._outbox.store(str(delivery_id), topic, payload)
                stored = True
            except (OSError, RuntimeError):
                log.error("stage_runner.report_storage_failed", delivery_id=delivery_id, exc_info=True)
                if (_execution.get() or {}).get("execution_id"):
                    raise RuntimeError("Durable execution report storage is unavailable") from None
        try:
            await client.publish(topic, payload=payload, qos=1)
        except Exception:
            if delivery_id is None or self._outbox is None:
                raise
            if stored:
                log.warning("stage_runner.report_pending", delivery_id=delivery_id)
            else:
                log.error("stage_runner.report_not_delivered", delivery_id=delivery_id, exc_info=True)


def _report_model(result: TestResult) -> MqttTestResult:
    return MqttTestResult(
        ts=result.finished_at, runId=result.run_id, lane=result.lane, dutId=result.dut_id,
        executionId=result.execution_id, epochId=result.epoch_id,
        completionFacts=ProductionCompletionFacts.model_validate(result.completion_facts) if result.completion_facts else None,
        outcome=result.outcome, configRevision=result.config_revision,
        startedAt=result.started_at, finishedAt=result.finished_at,
        observations=[_wire_observation(item) for item in result.observations],
        captureIssues=[f"{stage.name}: {issue}" for stage in result.stages for issue in stage.capture_issues],
        stages=[TestResultStagesItem(
            name=stage.name, outcome=stage.outcome, startedAt=stage.started_at, finishedAt=stage.finished_at,
        ) for stage in result.stages],
    )


def _wire_observation(item: StageObservation) -> RunObservation:
    return RunObservation(
        id=UUID(item.id), key=item.key, value=item.value, stageIndex=item.stage_index, stageName=item.stage_name,
        sequence=item.sequence, observedAt=item.observed_at, verified=bool(item.verified), subtest=item.subtest,
    )


def complete_stage_future(
    results: Mapping[tuple[str, str], asyncio.Future[str]] | None,
    lane: str,
    stage: str,
    outcome: str,
) -> None:
    if results is None:
        return
    future = results.get((lane, stage))
    if future is not None and not future.done():
        future.set_result(outcome)
