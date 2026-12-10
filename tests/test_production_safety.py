from __future__ import annotations

import asyncio
from http.client import HTTPException
from uuid import uuid4

import pytest

from embeint_htf_station.config import ConfigError, Settings, StageSettings, parse_runtime_plans_from_yaml_text
from embeint_htf_station.stations.basic import BasicStation, RuntimeConfiguration
from tests.test_batch_scheduler import Publisher, ProbeStage
from tests.test_infuse_validation import FakeTransport, Logger
from embeint_htf_station.stages import StageContext
from embeint_htf_station.stages.infuse_validation import InfuseValidationStage


@pytest.fixture
def station(tmp_path):
    return BasicStation(Settings(
        _env_file=None, org_id=str(uuid4()), station_id=str(uuid4()),
        firmware_cache_dir=str(tmp_path / "firmware"),
    ), stage_factories={"probe": ProbeStage})


@pytest.mark.parametrize("failure", [OSError(), HTTPException(), ValueError(), KeyError(), TypeError()])
async def test_configuration_fetch_failure_discards_local_and_previous_plans(station, monkeypatch, failure):
    station._runtime_config_revision = 7

    def fail():
        raise failure

    monkeypatch.setattr(station, "_fetch_runtime_configuration", fail)
    with pytest.raises(ConfigError, match="valid server configuration"):
        await station._load_runtime_configuration()
    assert station._runtime_config_revision is None
    assert station._plans == {}
    assert station._stages == []


@pytest.mark.parametrize("yaml", ["", "station: {}", "stages: []", "stages: [", "stages: null"])
async def test_invalid_or_missing_runtime_plan_cannot_load(station, monkeypatch, yaml):
    monkeypatch.setattr(station, "_fetch_runtime_configuration", lambda: RuntimeConfiguration(7, yaml))
    with pytest.raises(ConfigError):
        await station._load_runtime_configuration()
    assert not station._plans
    assert station._runtime_config_revision is None


@pytest.mark.parametrize("command_revision", [None, True, "7", 0, 6, 8])
async def test_command_requires_an_explicit_matching_integer_revision(station, command_revision):
    station._runtime_config_revision = 7
    assert "revision mismatch" in await station._configuration_error(command_revision)


async def test_matching_command_still_checks_current_server_revision(station, monkeypatch):
    station._runtime_config_revision = 7
    monkeypatch.setattr(station, "_fetch_runtime_configuration", lambda: RuntimeConfiguration(8, ""))
    assert "server configuration changed" in await station._configuration_error(7)
    monkeypatch.setattr(station, "_fetch_runtime_configuration", lambda: RuntimeConfiguration(7, ""))
    assert await station._configuration_error(7) is None


async def test_queued_run_checks_freshness_before_hardware_and_unblocks_dependents(station, monkeypatch):
    station._runtime_config_revision = 7
    monkeypatch.setattr(station, "_fetch_runtime_configuration", lambda: RuntimeConfiguration(8, ""))
    ProbeStage.completed = []
    future = asyncio.get_running_loop().create_future()
    result = await station._run_queued_test(
        Publisher(), "DUT", str(uuid4()), stages=(StageSettings(name="never", kind="probe"),),
        lane="default", batch_results={("default", "never"): future},
    )
    assert result.outcome == "error"
    assert ProbeStage.completed == []
    assert future.result() == "error"


async def test_batch_with_no_loaded_revision_is_rejected_even_if_command_omits_revision(station):
    publisher = Publisher()
    queues = {"default": asyncio.Queue()}
    assert await station._enqueue_batch(publisher, {"runs": [
        {"runId": str(uuid4()), "lane": "default", "dutId": "DUT"},
    ]}, queues) == 0
    assert queues["default"].empty()
    assert next(payload for topic, payload in publisher.messages if topic.endswith("/result"))["outcome"] == "error"


async def test_failure_stops_before_release_flash_without_commit_stage(station):
    ProbeStage.completed = []
    publisher = Publisher()
    result = await station._run_test(publisher, "DUT", str(uuid4()), stages=(
        StageSettings(name="provisioning failed", kind="unsupported"),
        StageSettings(name="release flash", kind="probe"),
    ))
    assert result.outcome == "failed"
    assert ProbeStage.completed == []
    assert any(payload.get("name") == "release flash" and payload.get("status") == "aborted"
               for topic, payload in publisher.messages if topic.endswith("/stage"))


@pytest.mark.parametrize("destructive", [
    "kind: nrfutil_device_recover",
    "kind: nordic_checked_recover",
    "kind: nordic_wait_for_target\n    recover_before_identify: true",
    "kind: firmware_flash\n    chip_erase_mode: ERASE_ALL",
    "kind: nordic_checked_firmware_flash\n    chip_erase_mode: ERASE_CTRL_AP",
])
def test_flat_plan_cannot_recover_after_provisioning(destructive):
    with pytest.raises(ConfigError, match="must precede provisioning"):
        parse_runtime_plans_from_yaml_text("""runtime_schema: 2
required_capabilities: [operator-prompts-v1, nordic-production-v1]
operator: {transport: web}
failure_policy: stop
stages:
  - name: Provision
    kind: infuse_provisioning
  - name: Erase
    DESTRUCTIVE
""".replace("DESTRUCTIVE", destructive), ())


@pytest.mark.parametrize("destructive", [
    "kind: nrfutil_device_recover",
    "kind: nordic_checked_recover",
    "kind: nordic_wait_for_target\n    recover_before_identify: true",
])
def test_explicit_recover_before_provisioning_is_allowed(destructive):
    _, plans = parse_runtime_plans_from_yaml_text("""runtime_schema: 2
required_capabilities: [operator-prompts-v1, nordic-production-v1]
operator: {transport: web}
failure_policy: stop
stages:
  - name: Recover
    DESTRUCTIVE
  - name: Provision
    kind: infuse_provisioning
""".replace("DESTRUCTIVE", destructive), ())
    assert len(plans[0].stages) == 2


@pytest.mark.parametrize("reported,expected", [(None, "failed"), ("0x42", "failed"), ("garbage", "failed"), ("0x1234", "passed")])
async def test_validation_requires_matching_device_id_after_provisioning(reported, expected):
    context = StageContext("DUT")
    context.set_output("Provision", "provisioning.infuse_id", "4660")
    lines = [] if reported is None else [f"1:SYS:VAL:INFUSE_ID:{reported}"]
    lines.append("2:SYS:SUCCESS:Complete with 0/0 passed")
    result = await InfuseValidationStage(StageSettings(name="Verify"), {}, transport=FakeTransport(lines)).run(Logger(), context)
    assert result.outcome == expected


@pytest.mark.parametrize("revision,run_id", [
    (None, None), (6, None), (True, None),
    (7, "not-a-uuid"), (7, str(uuid4()).upper()), (7, uuid4().hex),
])
async def test_run_plan_command_is_rejected_before_enqueueing(station, monkeypatch, revision, run_id):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from embeint_htf_station.contracts.mqtt import Command
    from embeint_htf_station.stations import basic

    publisher = Publisher()
    monkeypatch.setattr(station, "_fetch_runtime_configuration", lambda: RuntimeConfiguration(7, "stages:\n  - name: smoke\n    wait_seconds: 0"))
    hardware = AsyncMock()
    monkeypatch.setattr(station, "_run_test", hardware)
    command = Command(id=uuid4(), kind="run-plan", payload={
        "runId": run_id or str(uuid4()), "dutId": "DUT", "configRevision": revision,
    })

    async def messages(*args, **kwargs):
        yield SimpleNamespace(payload=command.model_dump_json().encode())

    @asynccontextmanager
    async def connect(*args, **kwargs):
        yield SimpleNamespace(publish=publisher.publish, subscribe=AsyncMock())

    monkeypatch.setattr(basic, "connect", connect)
    monkeypatch.setattr(basic, "renewing_messages", messages)
    await station._serve_session()
    hardware.assert_not_awaited()
    results = [body for topic, body in publisher.messages if topic.endswith("/result")]
    if run_id is None:
        assert results[0]["outcome"] == "error"
    else:
        assert not results  # An invalid ID cannot be encoded in a result contract.
    assert not station._command_receipts.incomplete()


def test_preserving_firmware_flash_is_allowed_after_provisioning():
    _, plans = parse_runtime_plans_from_yaml_text("""stages:
  - name: Provision
    kind: infuse_provisioning
  - name: Release
    kind: firmware_flash
""", ())
    assert len(plans[0].stages) == 2


@pytest.mark.parametrize("order", ["before", "after", "unordered"])
def test_cross_lane_recovery_on_provisioned_programmer_requires_prior_order(order):
    yaml = """lanes:
  - name: left
    programmer: left
  - name: right
    programmer: right
plans:
  - lane: left
    stages:
      - name: Provision
        kind: infuse_provisioning
"""
    if order == "before":
        yaml += "        after: [{lane: right, stage: Recover}]\n"
    yaml += """  - lane: right
    stages:
      - name: Recover
        kind: nrfutil_device_recover
        programmer: left
"""
    if order == "after":
        yaml += "        after: [{lane: left, stage: Provision}]\n"
    if order == "before":
        parse_runtime_plans_from_yaml_text(yaml, ())
    else:
        with pytest.raises(ConfigError, match="must precede provisioning"):
            parse_runtime_plans_from_yaml_text(yaml, ())
