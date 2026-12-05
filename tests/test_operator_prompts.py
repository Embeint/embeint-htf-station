import asyncio
import json
from types import SimpleNamespace
from uuid import uuid4

import pytest

from embeint_htf_station.config import ConfigError, Settings, parse_runtime_plans_from_yaml_text
from embeint_htf_station.messaging.report_outbox import ReportOutbox
from embeint_htf_station.operator import OperatorAborted, OperatorService, OperatorUnavailable
from embeint_htf_station.operator_config import OperatorPromptSettings


class Publisher:
    def __init__(self):
        self.events = []

    async def publish(self, topic, payload, qos=0):
        self.events.append(json.loads(payload))


def fixture(tmp_path):
    settings = Settings(org_id=str(uuid4()), station_id=str(uuid4()), firmware_cache_dir=str(tmp_path / "firmware"))
    publisher = Publisher()
    service = OperatorService(settings, publisher, ReportOutbox(settings))
    identity = {"orgId": settings.org_id, "stationId": settings.station_id, "runId": str(uuid4()), "lane": "default",
                "configRevision": 12, "executionId": str(uuid4()), "stageExecutionId": str(uuid4()), "stageIndex": 9}
    definition = OperatorPromptSettings.model_validate({"key": "led", "title": "LED check", "message": "Did the LEDs blink?",
        "choices": [{"id": "yes", "label": "Yes", "outcome": "passed"}, {"id": "no", "label": "No", "outcome": "failed"}]})
    return service, publisher, identity, definition


async def opened(publisher):
    async with asyncio.timeout(2):
        while not any(e["kind"] == "operator-prompt-opened" for e in publisher.events):
            await asyncio.sleep(0)
    return next(e for e in publisher.events if e["kind"] == "operator-prompt-opened")


@pytest.mark.asyncio
async def test_recorded_response_cannot_resolve_wait_before_consumption_grant(tmp_path):
    service, publisher, identity, definition = fixture(tmp_path)
    wait = asyncio.create_task(service.for_stage(identity, definition).request(prompt_key="led"))
    event = await opened(publisher)
    response_id = str(uuid4())
    response = SimpleNamespace(id=uuid4(), kind="operator-prompt-response", payload={"identity": event["identity"],
        "responseId": response_id, "choiceId": "yes", "controlVersion": 0})
    await service.handle(response)
    assert not wait.done()
    assert len([e for e in publisher.events if e["kind"] == "operator-prompt-consume-requested"]) == 1
    await service.handle(response)
    assert len([e for e in publisher.events if e["kind"] == "operator-prompt-consume-requested"]) == 1
    grant = SimpleNamespace(id=uuid4(), kind="operator-prompt-consume-result", payload={**response.payload, "granted": True})
    await service.handle(grant)
    decision = await wait
    assert decision.choice_id == "yes"
    assert decision.response_id == response_id
    assert not service._waiters
    await service.handle(grant)  # Duplicate grant cannot become a future answer.


@pytest.mark.asyncio
async def test_wrong_identity_and_rejected_grant_supply_no_approval(tmp_path):
    service, publisher, identity, definition = fixture(tmp_path)
    wait = asyncio.create_task(service.for_stage(identity, definition).request(prompt_key="led"))
    event = await opened(publisher)
    response = {"identity": {**event["identity"], "stageExecutionId": str(uuid4())},
                "responseId": str(uuid4()), "choiceId": "yes", "controlVersion": 0}
    await service.handle(SimpleNamespace(id=uuid4(), kind="operator-prompt-response", payload=response))
    assert not wait.done()
    response["identity"] = event["identity"]
    await service.handle(SimpleNamespace(id=uuid4(), kind="operator-prompt-response", payload=response))
    await service.handle(SimpleNamespace(id=uuid4(), kind="operator-prompt-consume-result", payload={**response, "granted": False}))
    with pytest.raises(OperatorUnavailable):
        await wait
    assert not service._waiters


@pytest.mark.asyncio
async def test_explicit_cancel_aborts_and_cleans_up_waiter(tmp_path):
    service, publisher, identity, definition = fixture(tmp_path)
    wait = asyncio.create_task(service.for_stage(identity, definition).request(prompt_key="led"))
    event = await opened(publisher)
    await service.handle(SimpleNamespace(id=uuid4(), kind="operator-prompt-cancel", payload={"identity": event["identity"]}))
    with pytest.raises(OperatorAborted):
        await wait
    assert not service._waiters
    assert any(e["kind"] == "operator-prompt-cancelled" for e in publisher.events)


@pytest.mark.asyncio
async def test_restart_quarantines_delivery_and_cannot_recreate_waiter(tmp_path):
    service, publisher, identity, definition = fixture(tmp_path)
    wait = asyncio.create_task(service.for_stage(identity, definition).request(prompt_key="led"))
    event = await opened(publisher)
    wait.cancel()
    with pytest.raises(asyncio.CancelledError):
        await wait
    restarted = OperatorService(service.settings, publisher, service.outbox)
    assert restarted.epoch_id != service.epoch_id
    assert not restarted._waiters
    assert not [p for t, p in service.outbox.pending() if t.endswith("/interaction")]
    await restarted.handle(SimpleNamespace(id=uuid4(), kind="operator-prompt-response", payload={"identity": event["identity"],
        "responseId": str(uuid4()), "choiceId": "yes", "controlVersion": 0}))
    assert not restarted._waiters


def test_prompt_yaml_yes_no_are_strings_and_secret_expansion_is_rejected(monkeypatch):
    yaml = """
runtime_schema: 2
required_capabilities: [operator-prompts-v1]
operator: {transport: web}
failure_policy: stop
stages:
  - name: LED check
    kind: operator_prompt
    prompt:
      key: led
      title: LED check
      message: Did the LEDs blink?
      choices:
        - {id: yes, label: Yes, outcome: passed}
        - {id: no, label: No, outcome: failed}
"""
    _, plans = parse_runtime_plans_from_yaml_text(yaml, ())
    assert [c.id for c in plans[0].stages[0].prompt.choices] == ["yes", "no"]
    monkeypatch.setenv("SECRET", "do-not-display")
    with pytest.raises(ConfigError, match="forbidden interpolation"):
        parse_runtime_plans_from_yaml_text(yaml.replace("Did the LEDs blink?", "${SECRET}"), ())


@pytest.mark.asyncio
async def test_transient_liveness_rejection_preserves_the_exact_consume_delivery_for_retry(tmp_path):
    service, publisher, identity, definition = fixture(tmp_path)
    wait = asyncio.create_task(service.for_stage(identity, definition).request(prompt_key="led"))
    event = await opened(publisher)
    response = {"identity": event["identity"], "responseId": str(uuid4()), "choiceId": "yes", "controlVersion": 0}
    await service.handle(SimpleNamespace(id=uuid4(), kind="operator-prompt-response", payload=response))
    consume = next(e for e in publisher.events if e["kind"] == "operator-prompt-consume-requested")
    await service.handle(SimpleNamespace(id=consume["deliveryId"], kind="operator-prompt-consume-result", payload={
        "deliveryId": consume["deliveryId"], "epochId": service.epoch_id, "retryable": True, "accepted": False}))
    assert not wait.done()
    assert any(json.loads(p)["deliveryId"] == consume["deliveryId"] for _, p in service.outbox.pending())
    await service.handle(SimpleNamespace(id=consume["deliveryId"], kind="operator-prompt-consume-result", payload={**response, "granted": True}))
    assert (await wait).choice_id == "yes"


@pytest.mark.asyncio
async def test_heartbeat_is_replaceable_and_does_not_accumulate_durable_records(tmp_path):
    service, publisher, _, _ = fixture(tmp_path)
    for _ in range(10):
        await service.emit("epoch-heartbeat", waiting=[])
    assert len(publisher.events) == 10
    assert not service.outbox.pending()


@pytest.mark.asyncio
async def test_server_consumption_grant_is_not_abandoned_by_a_second_local_deadline(tmp_path):
    service, publisher, identity, definition = fixture(tmp_path)
    definition = definition.model_copy(update={"response_timeout_seconds": 1})
    wait = asyncio.create_task(service.for_stage(identity, definition).request(prompt_key="led"))
    event = await opened(publisher)
    response = {"identity": event["identity"], "responseId": str(uuid4()), "choiceId": "yes", "controlVersion": 0}
    await service.handle(SimpleNamespace(id=uuid4(), kind="operator-prompt-response", payload=response))
    await asyncio.sleep(1.05)  # Server already consumed; only its grant delivery is delayed.
    assert not wait.done()
    await service.handle(SimpleNamespace(id=uuid4(), kind="operator-prompt-consume-result", payload={**response, "granted": True}))
    assert (await wait).choice_id == "yes"


def test_completion_view_requires_web_transport():
    from pydantic import ValidationError
    from embeint_htf_station.operator_config import OperatorRuntimeSettings

    with pytest.raises(ValidationError, match="completion requires explicit web transport"):
        OperatorRuntimeSettings.model_validate({"completion": {"title": "Done", "fields": [
            {"label": "DUT", "source": "run.dut_id"}, {"label": "ID", "source": "confirmed.infuse_id"}]}})
