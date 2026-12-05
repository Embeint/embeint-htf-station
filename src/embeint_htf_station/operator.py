"""Execution-bound operator waits. Delivery replay never recreates a waiter."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
from typing import Any
from uuid import uuid4

from embeint_htf_station.config import Settings
from embeint_htf_station.messaging.report_outbox import ReportOutbox
from embeint_htf_station.operator_config import OperatorPromptSettings


class OperatorError(RuntimeError):
    pass


class OperatorAborted(OperatorError):
    pass


class OperatorExpired(OperatorError):
    pass


class OperatorUnavailable(OperatorError):
    pass


class OperatorConfigurationError(OperatorError):
    pass


def _rejection(reason: Any) -> OperatorError:
    if reason == "operator-wait-expired":
        return OperatorExpired("Operator wait expired")
    if reason in {"operator-aborted-run", "station-wait-ended"}:
        return OperatorAborted("Operator aborted the run")
    return OperatorUnavailable("Operator decision is no longer consumable")


@dataclass(frozen=True)
class OperatorDecision:
    choice_id: str
    outcome: str
    prompt_id: str
    response_id: str
    identity: dict[str, Any]


@dataclass
class _Waiter:
    identity: dict[str, Any]
    definition: OperatorPromptSettings
    future: asyncio.Future[OperatorDecision]
    response_id: str | None = None
    choice_id: str | None = None
    consume_delivery_id: str | None = None
    control_version: int | None = None
    open_delivery_id: str | None = None


class OperatorService:
    def __init__(self, settings: Settings, publisher: Any, outbox: ReportOutbox) -> None:
        self.settings, self.publisher, self.outbox = settings, publisher, outbox
        self.epoch_id = str(uuid4())
        self.ready = asyncio.Event()
        self._waiters: dict[str, _Waiter] = {}
        self._applied: dict[str, str] = {}
        self._registration_id: str | None = None
        # Old process delivery records are evidence only. No old approval is replayed.
        for topic, payload in outbox.pending():
            if topic.endswith("/interaction"):
                event = json.loads(payload)
                outbox.acknowledge(event["deliveryId"], status="rejected", reason="Station process restarted; execution interrupted")

    async def register(self) -> None:
        if self._registration_id is None:
            self._registration_id = str(uuid4())
            await self.emit("epoch-register", _delivery_id=self._registration_id, capabilities=list(self.settings.capabilities))
        await self.ready.wait()

    async def emit(self, kind: str, *, _delivery_id: str | None = None, **fields: Any) -> str:
        delivery_id = _delivery_id or str(uuid4())
        event = {"deliveryId": delivery_id, "epochId": self.epoch_id, "kind": kind, **fields}
        payload = json.dumps(event, separators=(",", ":"))
        topic = f"{self.settings.topic_prefix}/interaction"
        # A failed durable write must fail closed before anything can be authorized.
        if kind != "epoch-heartbeat":
            self.outbox.store(delivery_id, topic, payload)
        try:
            async with asyncio.timeout(5):
                await self.publisher.publish(topic, payload=payload, qos=1)
        except (TimeoutError, OSError):
            pass  # The durable outbox retries after the connection recovers.
        return delivery_id

    async def handle(self, command: Any) -> bool:
        if not command.kind.startswith("operator-"):
            return False
        payload = command.payload
        if not isinstance(payload, dict):
            return True
        if payload.get("retryable") is True:
            # Keep the original event/delivery ID in the outbox. A reconnect
            # heartbeat may still be behind this command on another topic.
            return True
        if command.kind == "operator-event-ack":
            delivery_id = payload.get("deliveryId")
            if isinstance(delivery_id, str) and payload.get("epochId") == self.epoch_id:
                accepted = payload.get("accepted") is True
                self.outbox.acknowledge(delivery_id, status="accepted" if accepted else "rejected", reason="Interaction rejected")
                if delivery_id == self._registration_id:
                    if not accepted:
                        raise OperatorUnavailable("Station execution registration was rejected")
                    self.ready.set()
                if not accepted:
                    for pending_waiter in self._waiters.values():
                        if pending_waiter.open_delivery_id == delivery_id and not pending_waiter.future.done():
                            pending_waiter.future.set_exception(OperatorUnavailable("Operator prompt was rejected"))
            return True
        command_id = str(command.id)
        if command.kind == "operator-prompt-consume-result":
            self.outbox.acknowledge(command_id)
        fingerprint = json.dumps(payload, sort_keys=True)
        if command_id in self._applied:
            if self._applied[command_id] == fingerprint:
                await self.emit("command-applied", commandId=command_id)
            return True
        identity = payload.get("identity")
        prompt_id = identity.get("promptId") if isinstance(identity, dict) else None
        waiter = self._waiters.get(prompt_id) if isinstance(prompt_id, str) else None
        if waiter is None or identity != waiter.identity:
            # A rejected consume request may carry only its delivery receipt.
            delivery_id = payload.get("deliveryId")
            for pending in self._waiters.values():
                if delivery_id == pending.consume_delivery_id and not pending.future.done():
                    pending.future.set_exception(_rejection(payload.get("reason")))
            await self.emit("command-applied", commandId=command_id)
            return True
        if command.kind == "operator-prompt-cancel":
            if not waiter.future.done():
                error = OperatorExpired("Operator wait expired") if payload.get("reason") == "operator-wait-expired" else OperatorAborted("Operator wait cancelled")
                waiter.future.set_exception(error)
        elif command.kind == "operator-prompt-response":
            choice = next((c for c in waiter.definition.choices if c.id == payload.get("choiceId")), None)
            response_id, version = payload.get("responseId"), payload.get("controlVersion")
            if choice is None or not isinstance(response_id, str) or not isinstance(version, int):
                return True
            if waiter.response_id is not None and waiter.response_id != response_id:
                return True
            waiter.response_id, waiter.choice_id, waiter.control_version = response_id, choice.id, version
            waiter.consume_delivery_id = str(uuid4())
            await self.emit("operator-prompt-consume-requested", _delivery_id=waiter.consume_delivery_id, identity=identity,
                            responseId=response_id, controlVersion=version)
        elif command.kind == "operator-prompt-consume-result":
            if (payload.get("responseId") != waiter.response_id or payload.get("controlVersion") != waiter.control_version):
                return True
            if not waiter.future.done():
                choice = next((c for c in waiter.definition.choices if c.id == waiter.choice_id), None)
                if payload.get("granted") is True and payload.get("choiceId") == waiter.choice_id and choice:
                    assert isinstance(prompt_id, str) and waiter.response_id is not None
                    waiter.future.set_result(OperatorDecision(choice.id, choice.outcome, prompt_id, waiter.response_id, identity))
                else:
                    waiter.future.set_exception(_rejection(payload.get("reason")))
            if waiter.consume_delivery_id:
                self.outbox.acknowledge(waiter.consume_delivery_id)
        else:
            return True
        self._applied[command_id] = fingerprint
        if len(self._applied) > 10000:
            self._applied.pop(next(iter(self._applied)))
        await self.emit("command-applied", commandId=command_id)
        return True

    def for_stage(self, identity: dict[str, Any], definition: OperatorPromptSettings | None, activity: Any = None) -> StageOperator:
        return StageOperator(self, identity, definition, activity)


class StageOperator:
    def __init__(self, service: OperatorService, identity: dict[str, Any], definition: OperatorPromptSettings | None, activity: Any) -> None:
        self.service, self.identity, self.definition, self.activity = service, identity, definition, activity
        self._attempt = 0

    async def request(self, *, prompt_key: str, attempt: int = 1) -> OperatorDecision:
        if self.definition is None or prompt_key != self.definition.key or attempt != self._attempt + 1:
            raise OperatorConfigurationError("Prompt key or attempt does not match the pinned stage definition")
        self._attempt = attempt
        prompt_id = str(uuid4())
        identity = {**self.identity, "promptKey": prompt_key, "promptId": prompt_id, "attempt": attempt}
        waiter = _Waiter(identity, self.definition, asyncio.get_running_loop().create_future())
        self.service._waiters[prompt_id] = waiter
        if self.activity:
            self.activity.status, self.activity.waiting_reason = "blocked", "Waiting for operator"
        try:
            waiter.open_delivery_id = str(uuid4())
            await self.service.emit("operator-prompt-opened", _delivery_id=waiter.open_delivery_id, identity=identity)
            # The server owns expiry and serializes it with consumption. A
            # second local deadline could abandon an already consumed grant.
            decision = await waiter.future
            if decision.outcome == "aborted":
                raise OperatorAborted("Operator aborted the run")
            return decision
        finally:
            self.service._waiters.pop(prompt_id, None)
            if self.activity:
                self.activity.status, self.activity.waiting_reason = "running", None
            await self.service.emit("operator-prompt-cancelled", identity=identity)


class UnavailableOperator:
    async def request(self, *, prompt_key: str, attempt: int = 1) -> OperatorDecision:
        raise OperatorUnavailable("No operator transport is configured for this execution")
