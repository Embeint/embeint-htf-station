"""A web run outlives an MQTT connection, but never a station process."""
from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from uuid import UUID

import aiomqtt
import structlog

from embeint_htf_station.config import ConfigError, _parse_yaml_text, parse_runtime_plans_from_yaml_text
from embeint_htf_station.messaging.client import connect
from embeint_htf_station.messaging.renewal import CertificateRenewed, renewing_messages
from embeint_htf_station.operator import OperatorService, OperatorUnavailable
from embeint_htf_station.operator_config import parse_operator_runtime
from embeint_htf_station.stations.scheduler import LaneScheduler, QueuedRun, RunPlan
from embeint_htf_station.stations.stage_runner import StageRunner, TestResult
from embeint_htf_station.stations.command_receipts import CommandConflict

log = structlog.get_logger(__name__)


class ReconnectingPublisher:
    def __init__(self) -> None:
        self.client: Any = None
        self.connected = asyncio.Event()
        self.closed = False

    def attach(self, client: Any) -> None:
        self.client = client
        self.connected.set()

    def detach(self) -> None:
        self.client = None
        self.connected.clear()

    def close(self) -> None:
        self.closed = True
        self.connected.set()

    async def publish(self, topic: str, payload: str, qos: int = 0) -> None:
        while True:
            await self.connected.wait()
            if self.closed:
                raise OperatorUnavailable("Station execution stopped")
            client = self.client
            try:
                await client.publish(topic, payload=payload, qos=qos)
                return
            except aiomqtt.MqttError:
                if self.client is client:
                    self.detach()


class WebOperatorRuntime:
    def __init__(self, station: Any) -> None:
        self.station = station
        self.publisher = ReconnectingPublisher()
        self.operator = OperatorService(station._settings, self.publisher, station._report_outbox)
        self.prepared: dict[str, dict[str, Any]] = {}
        self.recovered = False
        self._commands: asyncio.Queue[Any] = asyncio.Queue(maxsize=10000)
        self._aborted: set[str] = set()
        self._processed_commands: set[Any] = set()
        self.scheduler = LaneScheduler(self.publisher, station._plans, self._run,
                                       self._publish_aborted, self._completed)

    async def run(self) -> None:
        self.scheduler.start()
        command_worker = asyncio.create_task(self._prepare_commands())
        try:
            while True:
                try:
                    await asyncio.to_thread(self.station._certificate_renewer.check)
                    async with connect(self.station._settings, inbox=self.station._command_inbox) as client:
                        await client.subscribe(f"{self.station._settings.topic_prefix}/cmd", qos=1)
                        self.publisher.attach(client)
                        self.station._certificate_renewer.connected()
                        tasks = [asyncio.create_task(self._startup()),
                                 asyncio.create_task(self._heartbeats()),
                                 asyncio.create_task(self._reports())]
                        try:
                            async for message in renewing_messages(client, self.station._certificate_renewer,
                                lambda: not self.scheduler.active_lanes and all(q.empty() for q in self.scheduler.queues.values()),
                                inbox=self.station._command_inbox):
                                command = self.station._parse_command(message.payload)
                                if command is None:
                                    continue
                                if command.kind == "ack-report":
                                    p = command.payload or {}
                                    self.station._report_outbox.acknowledge(str(p.get("deliveryId", "")),
                                        status=p.get("status", "accepted"), reason=p.get("reason"))
                                    continue
                                if await self.operator.handle(command):
                                    continue
                                if command.kind == "abort-run":
                                    run_id = (command.payload or {}).get("runId")
                                    if isinstance(run_id, str):
                                        self._aborted.add(run_id)
                                    try:
                                        await self.scheduler.abort(run_id)
                                    except Exception:
                                        log.error("operator_runtime.abort_requires_reconciliation", run_id=run_id, exc_info=True)
                                    continue
                                if command.kind not in {"run-plan", "run-batch"}:
                                    continue
                                try:
                                    self._commands.put_nowait(command)
                                except asyncio.QueueFull:
                                    log.error("operator_runtime.command_queue_full_requires_reconciliation", command_id=str(command.id))
                        finally:
                            self.publisher.detach()
                            for task in tasks:
                                task.cancel()
                            await asyncio.gather(*tasks, return_exceptions=True)
                except CertificateRenewed:
                    continue
                except aiomqtt.MqttError:
                    log.warning("operator_runtime.reconnecting")
                    await asyncio.sleep(5)
        finally:
            command_worker.cancel()
            await asyncio.gather(command_worker, return_exceptions=True)
            self.publisher.close()
            await self.scheduler.stop()

    async def _prepare_commands(self) -> None:
        # Configuration HTTP I/O and report storage must not block the receive
        # loop or cancel unrelated lanes when a single command fails.
        while True:
            command = await self._commands.get()
            try:
                await self.operator.ready.wait()
                await self._accept_command(command)
            except CommandConflict:
                log.error("operator_runtime.conflicting_command_ignored", command_id=str(command.id))
            except Exception:
                log.error("operator_runtime.command_requires_reconciliation", command_id=str(command.id), exc_info=True)
                try:
                    await self._fail_command(command)
                except Exception:
                    log.error("operator_runtime.command_failure_report_pending", command_id=str(command.id), exc_info=True)
            finally:
                self._commands.task_done()

    async def _accept_command(self, command: Any) -> None:
        payload = command.payload or {}
        entries = payload.get("runs") if command.kind == "run-batch" else [payload]
        if not isinstance(entries, list) or not entries or len(entries) > 64:
            raise ConfigError("Invalid run command")
        # A delayed command from a previous process must not acquire a receipt
        # or start hardware in the new epoch.
        if any(not isinstance(item, dict) or item.get("epochId") != self.operator.epoch_id for item in entries):
            raise ConfigError("Run command belongs to another process epoch")
        claimed = self.station._command_receipts.claim(command)
        receipt_id = await self.operator.emit("run-command-received", commandId=str(command.id),
            configRevision=payload.get("configRevision"), runs=[{
                "runId": item.get("runId"), "executionId": item.get("executionId"),
                "lane": self._command_lane(item),
            } for item in entries])
        async with asyncio.timeout(30):
            await self.station._report_outbox.wait_accepted(receipt_id)
        if claimed:
            await self._enqueue(command)
            self._processed_commands.add(command.id)
        elif command.id not in self._processed_commands:
            # A prior failed durable write/preparation never authorizes a later
            # hardware retry. Finish the claimed command as interrupted instead.
            await self._fail_command(command)

    async def _fail_command(self, command: Any) -> None:
        payload = command.payload or {}
        entries = payload.get("runs") if command.kind == "run-batch" else [payload]
        if not isinstance(entries, list):
            return
        for item in entries:
            if isinstance(item, dict) and isinstance(item.get("runId"), str) and item.get("epochId") == self.operator.epoch_id:
                now = datetime.now(UTC)
                result = TestResult(item["runId"], item.get("dutId", "unknown"), "error", payload.get("configRevision"),
                    now, now, (), self._command_lane(item), item.get("executionId"), item.get("epochId"))
                await self.station._stage_runner.publish_result(self.publisher, result, result.lane)
                self.station._command_receipts.complete_run(command.id, item["runId"])
        self._processed_commands.add(command.id)

    def _command_lane(self, item: dict) -> str:
        return item.get("lane") or (next(iter(self.scheduler.queues)) if len(self.scheduler.queues) == 1 else "default")

    async def _publish_aborted(self, client: Any, run_id: str | None, dut_id: str, lane: str) -> None:
        metadata = self.prepared.get(run_id or "")
        if metadata is None:
            raise ConfigError("Aborted web run has no pinned execution metadata")
        now = datetime.now(UTC)
        result = TestResult(run_id, dut_id, "aborted", metadata["revision"], now, now, (), lane,
                            metadata["execution_id"], self.operator.epoch_id)
        await self.station._stage_runner.publish_result(client, result, lane)

    async def _startup(self) -> None:
        if not self.recovered:
            # A durable final report means the hardware operation finished before
            # the crash. Commit it before fencing uncertain old executions. These
            # are data deliveries only; no old waiter or hardware stage is restored.
            terminals = [json.loads(payload) for topic, payload in self.station._report_outbox.pending()
                         if topic.endswith("/result")]
            await self.station._report_outbox.replay(self.publisher, force=True)
            accepted_runs = set()
            for terminal in terminals:
                delivery = terminal["deliveryId"]
                try:
                    await self.station._report_outbox.wait_accepted(delivery)
                    accepted_runs.add(terminal.get("runId"))
                except RuntimeError:
                    log.error("operator_runtime.terminal_report_requires_reconciliation", delivery_id=delivery)
            for receipt in self.station._command_receipts.incomplete():
                for run in receipt.runs:
                    if run.run_id in accepted_runs:
                        self.station._command_receipts.complete_run(receipt.command_id, run.run_id)
        await self.operator.register()
        if not self.recovered:
            await self.station._recover_interrupted_commands(self.publisher)
            self.recovered = True

    async def _reports(self) -> None:
        # Reconnection should not wait for the data outbox's longest backoff.
        await self.station._report_outbox.replay(self.publisher, force=True)
        await self.station._report_outbox.serve(self.publisher)

    async def _heartbeats(self) -> None:
        await self.operator.ready.wait()
        while True:
            await self.operator.emit("epoch-heartbeat", waiting=[w.identity for w in self.operator._waiters.values()])
            status, run_id, lanes = self.scheduler.state()
            await self.station._publish_heartbeat(self.publisher, status, run_id, lanes)
            await asyncio.sleep(5)

    async def _enqueue(self, command: Any) -> None:
        payload = command.payload or {}
        entries = payload.get("runs") if command.kind == "run-batch" else [payload]
        if not isinstance(entries, list) or not entries or len(entries) > 64:
            self.station._command_receipts.complete(command.id)
            return
        prepared = []
        try:
            for item in entries:
                run_id = str(UUID(item["runId"]))
                execution_id = str(UUID(item["executionId"]))
                if str(UUID(item["epochId"])) != self.operator.epoch_id:
                    raise ConfigError("Run belongs to another station process epoch")
                config = await asyncio.to_thread(self.station._fetch_runtime_configuration, run_id)
                if config.revision != payload.get("configRevision"):
                    raise ConfigError("Pinned configuration revision mismatch")
                _, plans = parse_runtime_plans_from_yaml_text(config.yaml, self.station._settings.programmers)
                runtime = parse_operator_runtime(_parse_yaml_text(config.yaml, Path("<pinned-runtime>")))
                if runtime.operator is None or runtime.operator.transport != "web":
                    raise ConfigError("Transport changes require restarting the idle station; active web execution never falls back")
                if set(runtime.required_capabilities) - set(self.station._settings.capabilities):
                    raise ConfigError("Unsupported required station/plugin capability")
                plan = next((p for p in plans if p.lane == item.get("lane", plans[0].lane if len(plans) == 1 else None)), None)
                if plan is None or plan.lane not in self.scheduler.queues:
                    raise ConfigError("Unknown lane; restart the idle station to load changed lanes")
                if any(s.kind not in self.station._stage_factories for s in plan.stages):
                    raise ConfigError("Installed plugin does not support a required stage kind")
                supported = self.station._settings.web_stage_kinds
                if supported is not None and any(s.kind not in supported for s in plan.stages):
                    raise ConfigError("Installed plugin does not support a required stage with web transport")
                dut_id = item.get("dutId")
                if not isinstance(dut_id, str) or not dut_id.strip():
                    raise ConfigError("Missing scanned DUT identity")
                settings = self.station._settings.model_copy(update={"operator_runtime": runtime,
                    "station_secrets": dict(self.station._settings.station_secrets)})
                prepared.append((run_id, dut_id, plan, {"settings": settings, "revision": config.revision,
                                                        "execution_id": execution_id, "command_id": command.id}))
            if len({p[2].lane for p in prepared}) != len(prepared):
                raise ConfigError("Duplicate batch lane")
        except Exception:
            for item in entries:
                if isinstance(item, dict) and isinstance(item.get("runId"), str):
                    now = datetime.now(UTC)
                    result = TestResult(item["runId"], item.get("dutId", "unknown"), "error", payload.get("configRevision"),
                        now, now, (), self._command_lane(item), item.get("executionId"), item.get("epochId"))
                    await self.station._stage_runner.publish_result(self.publisher, result, result.lane)
                    self.station._command_receipts.complete_run(command.id, item["runId"])
            return
        futures = {(p.lane, s.name): asyncio.get_running_loop().create_future() for _, _, p, _ in prepared for s in p.stages}
        for _, _, plan, _ in prepared:
            futures[(plan.lane, "__run__")] = asyncio.get_running_loop().create_future()
        for run_id, dut_id, plan, metadata in prepared:
            self.prepared[run_id] = metadata
            if run_id in self._aborted:
                await self._publish_aborted(self.publisher, run_id, dut_id, plan.lane)
                for (future_lane, _), future in futures.items():
                    if future_lane == plan.lane and not future.done():
                        future.set_result("aborted")
                self._completed(QueuedRun(run_id, dut_id, RunPlan(plan.lane, plan.stages), futures, command.id))
                continue
            await self.scheduler.enqueue(QueuedRun(run_id, dut_id, RunPlan(plan.lane, plan.stages), futures, command.id))

    async def _run(self, client: Any, dut_id: str, run_id: str, **kwargs: Any) -> TestResult:
        metadata = self.prepared[run_id]
        runner = StageRunner(metadata["settings"], self.station._stage_factories, self.station._stage_locks,
            lambda: metadata["revision"], self.station._publish_heartbeat, self.station._report_outbox)
        return await runner.run(client, dut_id, run_id, **kwargs, operator_service=self.operator,
            execution_id=metadata["execution_id"], epoch_id=self.operator.epoch_id, config_revision=metadata["revision"])

    def _completed(self, queued: QueuedRun) -> None:
        self.station._complete_queued_command(queued)
        if queued.run_id:
            self.prepared.pop(queued.run_id, None)
            self._aborted.discard(queued.run_id)
