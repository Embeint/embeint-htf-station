import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import pytest

from embeint_htf_station.config import ProgrammerSettings, Settings, StageSettings
from embeint_htf_station.stages.base import StageContext
from embeint_htf_station.stages.infuse_provisioning import InfuseProvisioningStage, InfuseProvisioningError
from embeint_htf_station.stages.managed_infuse import (
    CheckedValidationStage, GatedRecoverStage, ManagedInfuseCommitStage, ManagedInfuseReserveStage,
    ProductionFlashStage, provision_managed,
)
from embeint_htf_station.stages.target_connection import TargetIdentity, TargetUnavailable, WaitForTargetStage, TargetCheckedStage, TargetProbe
from tests.test_infuse_validation import FakeTransport, Logger

HARDWARE = "0x5403f73bad9c79b7"
MCU = "0xb7799cad3bf70354"
ID = "0xcc0000eb1e000051"
BOARD = "22222222-2222-4222-8222-222222222222"
TESTS = ("SYS", "CHARGER", "FLASH", "DIE", "ENV", "PWR", "MODEM", "DISK", "IMU", "BT", "GNSS", "LED")


def validation_settings(fallback="exact_summary"):
    return StageSettings(name="Validate", kind="nordic_checked_validation", tests=TESTS, number_of_tests=12,
        validation_policy={"completion_count": "exact", "manual_pass_substitution": ["LED"],
            "corrupted_output_fallback": fallback, "required_modem_identifiers": True})


def lines():
    return [*[f"1:{t}:PASS:OK" for t in TESTS if t != "SYS"], "2:MODEM:VAL:IMEI:123456789012345",
        "3:MODEM:VAL:SIM_ICCID:8901234567890123456", "4:SYS:PASS:Complete with 12/12 passed"]


def context():
    c = StageContext("SCANNED-DUT", str(uuid4()))
    c.production["validation_passed"] = True
    c.operator_decisions["led_observation"] = SimpleNamespace(choice_id="yes", outcome="passed")
    c.operator = SimpleNamespace(identity={"executionId": str(uuid4())})
    c.set_output("Read", "hardware_id", HARDWARE)
    return c


def programmers():
    return {"dut": ProgrammerSettings(name="dut", kind="jlink", target_device="nrf9151_xxca", serial_number=123)}


@pytest.mark.parametrize("corruption", ["\ufffdGNSS truncated", "bad\x00line", "RTT: discarded oversized output line; waiting", "Validation output: discarded oversized line; waiting"])
async def test_exact_summary_fallback_is_opt_in_and_never_invents_verified_test_evidence(corruption):
    output = [corruption, *[s for s in lines() if ":GNSS:PASS:" not in s and ":LED:PASS:" not in s], "unused"]
    output.insert(0, "0:GNSS:VAL:position:uncertain")
    for policy, expected in (("exact_summary", "passed"), ("reject", "failed")):
        c = context()
        result = await CheckedValidationStage(validation_settings(policy), {}, transport=FakeTransport(output)).run(Logger(), c)
        assert result.outcome == expected
        assert not c.operator_decisions  # LED question is a separate later stage.
        assert c.outputs["validation.gnss.position"].verified is False


@pytest.mark.parametrize("change", [
    lambda x: ["0:LED:FAIL:failed", *x], lambda x: ["0:LED:ERROR:error", *x],
    lambda x: ["0:FLASH:FAIL:failed", *x], lambda x: [s.replace("12/12", "11/12") for s in x],
    lambda x: [s.replace("12/12", "11/11") for s in x], lambda x: [s.replace("12/12", "13/13") for s in x],
    lambda x: [s.replace("12/12", "malformed") for s in x], lambda x: [s for s in x if "Complete with" not in s],
    lambda x: [s.replace("12/12 passed", "12/12 passed\ufffd") for s in x],
    lambda x: [s.replace("12/12 passed", "12/12 passed unexpected") for s in x],
    lambda x: [s.replace("SYS:PASS:Complete", "SYS:ERROR:Complete") for s in x],
    lambda x: [s for s in x if ":MODEM:VAL:" not in s], lambda x: ["0:MODEM:VAL:ICCID:different", *x],
    lambda x: ["0:MODEM:VAL:IMEI:different", *x],
])
async def test_corruption_fallback_preserves_real_failures_counts_and_required_identifiers(change):
    c = context()
    output = ["\ufffd corrupted RTT", *change(lines())]
    result = await CheckedValidationStage(validation_settings(), {}, transport=FakeTransport(output)).run(Logger(), c)
    assert result.outcome == "failed"
    assert c.production["validation_passed"] is False


async def test_missing_telemetry_without_corruption_fails_but_missing_led_may_reach_visual_question():
    for test, expected in (("GNSS", "failed"), ("LED", "passed")):
        c = context()
        result = await CheckedValidationStage(validation_settings(), {}, transport=FakeTransport(
            [s for s in lines() if f":{test}:PASS:" not in s])).run(Logger(), c)
        assert result.outcome == expected


@pytest.mark.parametrize("output", [
    ["0:SYS:INFO:Starting", "1:LED:FAIL:real failure", "2:SYS:INFO:Starting", *lines()],
    ["0:FLASH:ERROR:real failure", "1:SYS:INFO:Starting", *lines()],
    ["0:MODEM:VAL:IMEI:123456789012345", "0:MODEM:VAL:SIM_ICCID:8901234567890123456", "1:SYS:INFO:Starting",
        *[s for s in lines() if ":MODEM:VAL:" not in s]],
])
async def test_validation_restarts_cannot_erase_failure_or_reuse_stale_identifiers(output):
    c = context()
    assert (await CheckedValidationStage(validation_settings(), {}, transport=FakeTransport(output)).run(Logger(), c)).outcome == "failed"


@pytest.mark.parametrize("reuse", [False, True])
async def test_full_shared_production_flow_confirms_chip_preserves_storage_and_commits_exact_id(tmp_path, reuse):
    c, logger = context(), Logger()
    token = str(uuid4())
    receipt = f"reuse:{MCU}:{ID}" if reuse else f"pool:{token}"
    client = Mock(post=AsyncMock(side_effect=[{"hardwareId": MCU, "targetDevice": "nrf9151_xxca", "existing": reuse,
        "values": {"infuse_id": ID}, "reservationIds": {} if reuse else {"infuse_id": token}}, {"commitReceipt": receipt}]))
    settings = Settings(org_id="org", station_id="station", firmware_cache_dir=str(tmp_path / "cache"))
    reserve = ManagedInfuseReserveStage(StageSettings(name="Reserve", kind="infuse_reserve", infuse_board_id=BOARD), settings, client)
    assert (await reserve.run(logger, c)).outcome == "passed"
    stage = InfuseProvisioningStage(StageSettings(name="Provision", programmer="dut", provisioning_source="managed_infuse"), programmers(), settings, AsyncMock())
    probe = Mock(external=AsyncMock(return_value=TargetIdentity("nRF9151", HARDWARE)))
    c.begin_stage(2, "Provision")
    await provision_managed(stage, logger, c, probe, AsyncMock(side_effect=[b"\xff" * 8, int(ID, 16).to_bytes(8, "little")]))
    stage._run_command.assert_awaited_once()
    command = stage._run_command.await_args.args[0]
    assert command[command.index("--options") + 1] == "chip_erase_mode=ERASE_NONE,verify=VERIFY_READ"
    assert command[-2:] == ("--serial-number", "123")
    c.finish_captures("passed", {})
    path = tmp_path / "production.hex"
    path.write_text(":08000000A0510020C908000016\n:00000001FF\n")
    storage = bytearray(b"\xff" * 4096)
    storage[0x108:0x110] = int(ID, 16).to_bytes(8, "little")
    c.begin_stage(3, "Flash")
    flash = ProductionFlashStage(StageSettings(name="Flash", kind="nordic_production_flash", programmer="dut", firmware_id=str(uuid4()), path="*.hex"),
        programmers(), Mock(get_file=Mock(return_value=path)), probe, AsyncMock(return_value=bytes(storage)), AsyncMock())
    assert (await flash.run(logger, c)).outcome == "passed"
    c.finish_captures("passed", {})
    c.begin_stage(4, "Commit")
    assert (await ManagedInfuseCommitStage(StageSettings(name="Commit"), settings, client).run(logger, c)).outcome == "passed"
    assert c.completion_facts["confirmedInfuseId"] == ID
    assert c.completion_facts["hardwareId"] == MCU
    assert c.completion_facts["commitReceipt"] == receipt
    assert c.completion_facts["provisioningEvidence"] == "nordic-uicr-readback"
    assert c.completion_facts["preFlashObservationId"] != c.completion_facts["postFlashObservationId"]


@pytest.mark.parametrize("bad", ["readback", "mcu", "existing"])
async def test_provisioning_requires_positive_readback_of_both_mcu_and_id(tmp_path, bad):
    c = context()
    c.production.update(selected_id=ID, hardware_id=MCU)
    probe = Mock(external=AsyncMock(return_value=TargetIdentity("nRF9151", "0x1111111111111111" if bad == "mcu" else HARDWARE)))
    reader = AsyncMock(side_effect=[b"\x01" * 8 if bad == "existing" else b"\xff" * 8, b"\x00" * 8])
    runner = AsyncMock()
    settings = Settings(org_id="org", station_id="station", firmware_cache_dir=str(tmp_path))
    stage = InfuseProvisioningStage(StageSettings(name="Provision", programmer="dut"), programmers(), settings, runner)
    with pytest.raises(InfuseProvisioningError):
        await provision_managed(stage, Logger(), c, probe, reader)
    assert not c.production.get("provisioned")
    assert c.get_output_value("infuse.provisioned_id") is None
    if bad != "readback":
        runner.assert_not_awaited()


@pytest.mark.parametrize("mode", ["ERASE_ALL", "ERASE_CTRL_AP", "ERASE_RANGES_TOUCHED_BY_FIRMWARE"])
async def test_managed_provisioning_rejects_erase_modes_before_any_side_effect(tmp_path, mode):
    c = context()
    c.production.update(selected_id=ID, hardware_id=MCU)
    probe, reader, runner = Mock(external=AsyncMock()), AsyncMock(), AsyncMock()
    stage = InfuseProvisioningStage(
        StageSettings(name="Provision", programmer="dut", provisioning_source="managed_infuse", chip_erase_mode=mode),
        programmers(), Settings(org_id="org", station_id="station", firmware_cache_dir=str(tmp_path)), runner,
    )
    with pytest.raises(InfuseProvisioningError, match="ERASE_NONE"):
        await provision_managed(stage, Logger(), c, probe, reader)
    assert (await stage.run(Logger(), c)).outcome == "failed"
    probe.external.assert_not_awaited()
    reader.assert_not_awaited()
    runner.assert_not_awaited()
    assert not list(tmp_path.rglob("*.hex"))


async def test_visual_rejection_blocks_every_production_operation(tmp_path):
    c = context()
    c.production.update(validation_started=True, provisioned=True, flashed=True)
    c.operator_decisions["led_observation"] = SimpleNamespace(choice_id="no", outcome="failed")
    settings = Settings(org_id="org", station_id="station")
    client = Mock(post=AsyncMock())
    runner = AsyncMock()
    stages = [ManagedInfuseReserveStage(StageSettings(name="Reserve"), settings, client),
        GatedRecoverStage(StageSettings(name="Recover"), programmers(), runner),
        ProductionFlashStage(StageSettings(name="Flash"), programmers(), Mock(), runner=runner),
        ManagedInfuseCommitStage(StageSettings(name="Commit"), settings, client)]
    for stage in stages:
        with pytest.raises(InfuseProvisioningError):
            await stage.run(Logger(), c)
    client.post.assert_not_awaited()
    runner.assert_not_awaited()


async def test_shared_connection_gate_authorizes_only_one_attempt():
    from embeint_htf_station.operator_config import OperatorPromptSettings
    prompt = OperatorPromptSettings(key="connect", title="Connect", message="Connect the cable", choices=[
        {"id": "continue", "label": "Continue", "outcome": "passed"}, {"id": "abort", "label": "Abort", "outcome": "aborted"}])
    c = context()
    questions = asyncio.Queue()
    async def request(**kwargs):
        future = asyncio.get_running_loop().create_future()
        await questions.put((kwargs, future))
        return await future
    c.operator = Mock(request=request)
    probe = Mock(dk_ble_hardware_id=None, external=AsyncMock(side_effect=[TargetUnavailable("missing"), TargetIdentity("nRF9151", HARDWARE)]), recover_nrf91=AsyncMock())
    stage = WaitForTargetStage(StageSettings(name="Connect", programmer="dut", prompt=prompt, recover_before_identify=True), programmers(), probe)
    task = asyncio.create_task(stage.run(Logger(), c))
    async with asyncio.timeout(2):
        _, first = await questions.get()
        probe.external.assert_not_awaited()
        probe.recover_nrf91.assert_not_awaited()
        first.set_result(SimpleNamespace(choice_id="continue", outcome="passed"))
        second_args, second = await questions.get()
        assert second_args["attempt"] == 2
        assert probe.external.await_count == 1
        second.set_result(SimpleNamespace(choice_id="continue", outcome="passed"))
        assert (await task).outcome == "passed"
    assert probe.external.await_count == probe.recover_nrf91.await_count == 2


async def test_flash_storage_change_blocks_commit_and_completion(tmp_path):
    c = context()
    c.production.update(provisioned=True, confirmed_id=ID, hardware_id=MCU)
    storage = bytearray(b"\xff" * 4096)
    storage[0x108:0x110] = int(ID, 16).to_bytes(8, "little")
    path = tmp_path / "release.hex"
    path.write_text(":08000000A0510020C908000016\n:00000001FF\n")
    stage = ProductionFlashStage(StageSettings(name="Flash", kind="nordic_production_flash", programmer="dut", firmware_id=str(uuid4()), path="*.hex"),
        programmers(), Mock(get_file=Mock(return_value=path)), Mock(external=AsyncMock(return_value=TargetIdentity("nRF9151", HARDWARE))),
        AsyncMock(side_effect=[bytes(storage), b"\x00" * 4096]), AsyncMock())
    with pytest.raises(InfuseProvisioningError, match="changed provisioning storage"):
        await stage.run(Logger(), c)
    client = Mock(post=AsyncMock())
    with pytest.raises(InfuseProvisioningError):
        await ManagedInfuseCommitStage(StageSettings(name="Commit"), Settings(org_id="org", station_id="station"), client).run(Logger(), c)
    client.post.assert_not_awaited()
    assert not c.production["flashed"] and c.completion_facts is None


async def test_target_checks_reject_wrong_part_serial_short_read_and_changed_chip():
    programmer = ProgrammerSettings(name="ble", kind="jlink", serial_number=123, target_device="nrf54l15_m33")
    info = {"devices": [{"serialNumber": "00123", "deviceInfo": {"jlink": {"deviceName": "nRF54L15"}}}]}
    memory = {"devices": [{"serialNumber": "00123", "memoryData": [{"startAddress": "0xffc304", "values": [3, 121, 14, 248, 67, 120, 139, 218]}]}]}
    module = "embeint_htf_station.stages.target_connection"
    with patch(f"{module}._probe_command", AsyncMock(side_effect=[info, memory])):
        assert (await TargetProbe().identify(programmer)).hardware_id == "0xda8b7843f80e7903"
    for field in ("part", "serial", "read"):
        import copy
        i, m = copy.deepcopy(info), copy.deepcopy(memory)
        if field == "part":
            i["devices"][0]["deviceInfo"]["jlink"]["deviceName"] = "nRF9151"
        elif field == "serial":
            i["devices"][0]["serialNumber"] = "999"
        else:
            m["devices"][0]["memoryData"][0]["values"].pop()
        with patch(f"{module}._probe_command", AsyncMock(side_effect=[i, m])), pytest.raises(TargetUnavailable):
            await TargetProbe().identify(programmer)
    implementation = Mock(run=AsyncMock())
    c = context()
    c.set_output("Connect", "connection.ble.hardware_id", "0x1111111111111111")
    guard = TargetCheckedStage(implementation, StageSettings(name="Flash", programmer="ble"), {"ble": programmer},
        Mock(external=AsyncMock(return_value=TargetIdentity("nRF54L15", "0x2222222222222222"))))
    assert (await guard.run(Logger(), c)).outcome == "failed"
    implementation.run.assert_not_awaited()

