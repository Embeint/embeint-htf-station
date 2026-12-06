import asyncio
from datetime import UTC, datetime
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from embeint_htf_station.config import Settings, parse_stage_settings_from_yaml_text
from embeint_htf_station.contracts.mqtt import Command
from embeint_htf_station.operator_config import OperatorRuntimeSettings
from embeint_htf_station.stages.base import StageResult
from embeint_htf_station.stations.basic import BasicStation, RuntimeConfiguration
from embeint_htf_station.stations.operator_runtime import ReconnectingPublisher, WebOperatorRuntime


YAML = """
runtime_schema: 2
required_capabilities: [operator-prompts-v1]
operator: {transport: web}
failure_policy: stop
stages:
  - name: LED check
    kind: operator_prompt
    prompt:
      key: led_observation
      title: LED check
      message: Did the LEDs blink?
      choices:
        - {id: yes, label: Yes, outcome: passed}
        - {id: no, label: No, outcome: failed}
  - name: Production operation
    kind: fake_hardware
    after: [{lane: default, stage: LED check, outcome: passed}]
"""


class Hardware:
    def __init__(self, calls):
        self.calls = calls

    async def run(self, logger, context):
        self.calls.append(context.dut_id)
        now = datetime.now(UTC)
        return StageResult("Production operation", "passed", now, now)


class FakeServer:
    def __init__(self):
        self.runtime = None
        self.questions = asyncio.Queue()
        self.results = []
        self.events = []

    async def publish(self, topic, payload, qos=0):
        event = json.loads(payload)
        self.events.append(event.get("kind", "result" if topic.endswith("/result") else "other"))
        if topic.endswith("/interaction"):
            if event["kind"] == "operator-prompt-opened":
                await self.questions.put(event["identity"])
            elif event["kind"] == "operator-prompt-consume-requested":
                await self.runtime.operator.handle(Command(id=event["deliveryId"], kind="operator-prompt-consume-result", payload={
                    "identity": event["identity"], "responseId": event["responseId"], "controlVersion": event["controlVersion"],
                    "choiceId": self.choice, "granted": True,
                }))
                return
            await self.runtime.operator.handle(Command(id=event["deliveryId"], kind="operator-event-ack", payload={
                "deliveryId": event["deliveryId"], "epochId": event["epochId"], "accepted": True,
            }))
        elif topic.endswith("/stage") or topic.endswith("/result"):
            if topic.endswith("/result"):
                self.results.append(event)
            if event.get("deliveryId"):
                self.runtime.station._report_outbox.acknowledge(event["deliveryId"])

    async def answer(self, identity, choice):
        self.choice = choice
        await self.runtime.operator.handle(Command(id=uuid4(), kind="operator-prompt-response", payload={
            "identity": identity, "responseId": str(uuid4()), "choiceId": choice, "controlVersion": 0,
        }))


def runtime(tmp_path):
    calls = []
    settings = Settings(org_id=str(uuid4()), station_id=str(uuid4()), stages=parse_stage_settings_from_yaml_text(YAML),
        firmware_cache_dir=str(tmp_path / "firmware"), operator_runtime=OperatorRuntimeSettings.model_validate({
            "runtime_schema": 2, "required_capabilities": ["operator-prompts-v1"], "operator": {"transport": "web"}, "failure_policy": "stop"}))
    station = BasicStation(settings, stage_factories={"fake_hardware": lambda stage: Hardware(calls)})
    station._fetch_runtime_configuration = lambda run_id=None: RuntimeConfiguration(12, YAML)
    web = WebOperatorRuntime(station)
    server = FakeServer()
    server.runtime = web
    web.publisher.attach(server)
    return web, server, calls


def command(web, revision=12):
    return Command(id=uuid4(), kind="run-plan", payload={"runId": str(uuid4()), "dutId": "SCANNED-DUT",
        "configRevision": revision, "executionId": str(uuid4()), "epochId": web.operator.epoch_id})


@pytest.mark.asyncio
async def test_lost_start_receipt_retry_reacknowledges_without_another_execution(tmp_path):
    web, server, calls = runtime(tmp_path)
    web.scheduler.start()
    try:
        await web.operator.register()
        cmd = command(web)
        await web._accept_command(cmd)
        await web._accept_command(cmd)
        async with asyncio.timeout(3):
            question = await server.questions.get()
            assert server.questions.empty()
            await server.answer(question, "yes")
            while not server.results:
                await asyncio.sleep(0)
        await web._accept_command(cmd)
        assert calls == ["SCANNED-DUT"]
        assert len(server.results) == 1
        assert server.events.count("run-command-received") == 3
        async with asyncio.timeout(3):
            while web.station._command_receipts.incomplete():
                await asyncio.sleep(0)
    finally:
        web.publisher.close()
        await web.scheduler.stop()


@pytest.mark.asyncio
async def test_delayed_previous_epoch_start_never_claims_or_executes_after_restart(tmp_path):
    previous, _, _ = runtime(tmp_path)
    cmd = command(previous)
    restarted, server, calls = runtime(tmp_path)
    with pytest.raises(Exception, match="another process epoch"):
        await restarted._accept_command(cmd)
    assert not restarted.station._command_receipts.receipt_ids()
    assert not calls and not server.events


def test_omitted_single_run_lane_uses_the_configured_lane_name(tmp_path):
    web, _, _ = runtime(tmp_path)
    web.scheduler.queues = {"testbench": asyncio.Queue()}
    assert web._command_lane({}) == "testbench"
    assert web._command_lane({"lane": "other"}) == "other"


@pytest.mark.asyncio
@pytest.mark.parametrize("choice, expected_calls, outcome", [("yes", 1, "passed"), ("no", 0, "failed")])
async def test_consumed_decision_controls_one_execution_and_survives_temporary_broker_loss(tmp_path, choice, expected_calls, outcome):
    web, server, calls = runtime(tmp_path)
    web.scheduler.start()
    try:
        await web.operator.register()  # A fast reply cannot beat registration of the waiter.
        assert web.operator.ready.is_set()
        cmd = command(web)
        assert web.station._command_receipts.claim(cmd)
        await web._enqueue(cmd)
        async with asyncio.timeout(3):
            question = await server.questions.get()
            assert not calls
            assert not server.results
            assert question["executionId"] == cmd.payload["executionId"]
            web.publisher.detach()
            await asyncio.sleep(0)
            assert len(web.operator._waiters) == 1
            web.publisher.attach(server)
            await server.answer(question, choice)
            while not server.results:
                await asyncio.sleep(0)
        assert len(calls) == expected_calls
        assert server.results[-1]["outcome"] == outcome
        assert server.results[-1]["executionId"] == cmd.payload["executionId"]
        assert server.results[-1]["configRevision"] == 12
    finally:
        web.publisher.close()
        await web.scheduler.stop()


@pytest.mark.asyncio
async def test_wrong_epoch_and_revision_are_rejected_before_any_hardware_or_prompt(tmp_path):
    web, server, calls = runtime(tmp_path)
    wrong_epoch = command(web)
    wrong_epoch.payload["epochId"] = str(uuid4())
    assert web.station._command_receipts.claim(wrong_epoch)
    await web._enqueue(wrong_epoch)
    wrong_revision = command(web, revision=13)
    assert web.station._command_receipts.claim(wrong_revision)
    await web._enqueue(wrong_revision)
    assert not calls
    assert server.questions.empty()
    assert [r["outcome"] for r in server.results] == ["error", "error"]


@pytest.mark.asyncio
async def test_publisher_waits_for_reconnection_without_repeating_the_caller_operation():
    publisher = ReconnectingPublisher()
    server = SimpleNamespace(publish=None)
    received = []

    async def publish(topic, payload, qos=0):
        received.append(payload)

    server.publish = publish
    task = asyncio.create_task(publisher.publish("test", "one message", qos=1))
    await asyncio.sleep(0)
    assert not task.done()
    publisher.attach(server)
    await task
    assert received == ["one message"]


@pytest.mark.asyncio
async def test_restart_delivers_durable_terminal_report_before_fencing_uncertain_executions(tmp_path):
    web, server, calls = runtime(tmp_path)
    delivery = str(uuid4())
    old_run = str(uuid4())
    old_command = Command(id=uuid4(), kind="run-plan", payload={"runId": old_run, "dutId": "SCANNED-DUT"})
    assert web.station._command_receipts.claim(old_command)
    web.station._report_outbox.store(delivery, f"{web.station._settings.topic_prefix}/result", json.dumps({
        "deliveryId": delivery, "runId": old_run, "outcome": "passed"}))
    await web._startup()
    assert server.events.index("result") < server.events.index("epoch-register")
    assert web.recovered
    assert not calls
    assert not web.operator._waiters
    assert len(server.results) == 1
    assert not web.station._command_receipts.incomplete()


@pytest.mark.asyncio
async def test_queued_abort_uses_pinned_revision_and_durable_execution_identity(tmp_path):
    web, server, calls = runtime(tmp_path)
    web.station._runtime_config_revision = 1
    cmd = command(web, revision=12)
    assert web.station._command_receipts.claim(cmd)
    await web._enqueue(cmd)  # Do not start workers: the run is still queued.
    assert await web.scheduler.abort(cmd.payload["runId"])
    result = server.results[-1]
    assert result["outcome"] == "aborted"
    assert result["configRevision"] == 12
    assert result["executionId"] == cmd.payload["executionId"]
    assert result["epochId"] == web.operator.epoch_id
    assert result["deliveryId"]
    assert not calls
    assert not web.station._command_receipts.incomplete()


@pytest.mark.asyncio
async def test_http_parse_error_in_one_command_preserves_another_lanes_wait(tmp_path):
    from http.client import IncompleteRead

    web, server, calls = runtime(tmp_path)
    web.scheduler.start()
    worker = asyncio.create_task(web._prepare_commands())
    try:
        await web.operator.register()
        first = command(web)
        assert web.station._command_receipts.claim(first)
        await web._enqueue(first)
        async with asyncio.timeout(3):
            question = await server.questions.get()

        def broken_fetch(_run_id):
            raise IncompleteRead(b"partial")

        web.station._fetch_runtime_configuration = broken_fetch
        second = command(web)
        web._commands.put_nowait(second)
        async with asyncio.timeout(3):
            await web._commands.join()
        assert server.results[-1]["outcome"] == "error"
        assert len(web.operator._waiters) == 1
        await server.answer(question, "yes")
        async with asyncio.timeout(3):
            while len(server.results) < 2:
                await asyncio.sleep(0)
        assert len(calls) == 1
        assert server.results[-1]["outcome"] == "passed"
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
        web.publisher.close()
        await web.scheduler.stop()


@pytest.mark.asyncio
async def test_command_preparation_waits_for_registration_and_survives_storage_failure(tmp_path):
    web, server, calls = runtime(tmp_path)
    processed = []

    async def prepare(cmd):
        processed.append(cmd.id)
        if len(processed) == 1:
            raise RuntimeError("durable storage unavailable")

    web._enqueue = prepare
    worker = asyncio.create_task(web._prepare_commands())
    try:
        first, second = command(web), command(web)
        web._commands.put_nowait(first)
        web._commands.put_nowait(second)
        await asyncio.sleep(0)
        assert not processed
        await web.operator.register()
        async with asyncio.timeout(3):
            await web._commands.join()
        assert processed == [first.id, second.id]
        assert not worker.done()
        assert not calls
    finally:
        worker.cancel()
        await asyncio.gather(worker, return_exceptions=True)
