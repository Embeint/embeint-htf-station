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
