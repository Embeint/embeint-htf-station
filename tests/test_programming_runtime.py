"""Runner, image, stage-orchestration and configuration tests for the programming interface.

The runner tests start harmless local Python subprocesses (never a vendor tool)
to prove timeout and cancellation stop the process. Stage tests use fake
runners and fake firmware caches.
"""
from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from embeint_htf_station.config import (
    ConfigError,
    ProgrammerSettings,
    Settings,
    StageSettings,
    UicrWriteSettings,
    parse_programmer_settings,
    parse_stage_settings,
)
from embeint_htf_station.programming import EraseMode, ProgrammingError, ProgrammingTimeoutError
from embeint_htf_station.programming.image import parse_intel_hex
from embeint_htf_station.programming.runner import CommandFailedError, run_command, run_with_timeout
from embeint_htf_station.stages.base import StageContext
from embeint_htf_station.stages.hardware_id import HardwareIdStage
from embeint_htf_station.stages.infuse_provisioning import InfuseProvisioningStage
from embeint_htf_station.stages.programming import (
    FirmwareFlashStage,
    McuEraseStage,
    McuRecoverStage,
    McuResetStage,
    NrfutilDeviceResetStage,
    resolve_erase,
)
from embeint_htf_station.programming.backends.nordic import NrfutilBackend
from tests.programming_fakes import FakeRunner, Logger, data_record, ela_record, write_hex

STLINK = ProgrammerSettings(name="st", kind="stlink", backend="stm32cubeprogrammer", serial_number="066DFF",
                            target_device="stm32g431rb")
ESP = ProgrammerSettings(name="esp", kind="serial", backend="esptool", port="/dev/ttyUSB0", target_device="esp32c3")


class Firmware:
    def __init__(self, path: Path) -> None:
        self.path = path
        self.calls = 0

    def get_file(self, firmware_id: str, version: str, path: str) -> Path:
        self.calls += 1
        return self.path


# -- runner ----------------------------------------------------------------

async def test_run_command_captures_stdout_and_streams_stderr() -> None:
    logger = Logger()
    output = await run_command(
        (sys.executable, "-c", "import sys; print('{\"ok\": 1}'); print('warn', file=sys.stderr)"), logger,
    )
    assert output.stdout == '{"ok": 1}'
    assert ("warning", "warn") in logger.entries


async def test_run_command_reports_exit_status() -> None:
    with pytest.raises(CommandFailedError, match="exited with status 3"):
        await run_command((sys.executable, "-c", "raise SystemExit(3)"), Logger())


async def test_timeout_terminates_the_process_group(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    script = f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    with pytest.raises(ProgrammingTimeoutError, match="did not finish within 0.5 seconds"):
        await run_with_timeout(run_command, (sys.executable, "-c", script), Logger(), 0.5)
    pid = int(marker.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)


async def test_cancellation_terminates_the_process(tmp_path: Path) -> None:
    marker = tmp_path / "pid"
    script = f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); time.sleep(60)"
    task = asyncio.create_task(run_command((sys.executable, "-c", script), Logger()))
    for _ in range(100):
        if marker.exists() and marker.read_text():
            break
        await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


async def test_backend_applies_programmer_timeout_to_injected_runner() -> None:
    async def hang(_args, _logger):
        await asyncio.sleep(10)

    backend = NrfutilBackend(ProgrammerSettings(name="j", kind="jlink", timeout_seconds=0.05), hang)
    with pytest.raises(ProgrammingTimeoutError, match="nrfutil did not finish within 0.05 seconds"):
        await backend.reset(Logger())


# -- Intel HEX -----------------------------------------------------------

def test_intel_hex_parses_extended_addresses_into_merged_segments() -> None:
    text = "\n".join([ela_record(0x0800), data_record(0x0000, b"\x01\x02"), data_record(0x0002, b"\x03"),
                      data_record(0x0010, b"\x04"), ":00000001FF"])
    segments = parse_intel_hex(text)
    assert [(segment.address, segment.data) for segment in segments] == [
        (0x08000000, b"\x01\x02\x03"), (0x08000010, b"\x04"),
    ]


@pytest.mark.parametrize(("text", "message"), [
    (":0100000001FF\n:00000001FF", "checksum mismatch"),
    (data_record(0, b"\x01"), "missing Intel HEX end-of-file"),
    ("\n".join([data_record(0, b"\x01"), data_record(0, b"\x02"), ":00000001FF"]), "conflicting data"),
    (":00000001FF", "contains no data"),
    ("garbage\n:00000001FF", "must start with ':'"),
])
def test_intel_hex_rejects_invalid_images(text: str, message: str) -> None:
    with pytest.raises(ProgrammingError, match=message):
        parse_intel_hex(text)


# -- erase policy resolution ---------------------------------------------

@pytest.mark.parametrize(("settings", "backend", "expected"), [
    ({}, "nrfutil", (EraseMode.NONE, None)),
    ({"chip_erase_mode": "ERASE_RANGES_TOUCHED_BY_FIRMWARE"}, "nrfutil", (EraseMode.TOUCHED_RANGES, None)),
    ({"chip_erase_mode": "ERASE_CTRL_AP"}, "nrfutil", (EraseMode.ALL, "ERASE_CTRL_AP")),
    ({"erase_mode": "touched_ranges"}, "stm32", (EraseMode.TOUCHED_RANGES, None)),
    ({"erase_mode": "all", "chip_erase_mode": "ERASE_ALL"}, "nrfutil", (EraseMode.ALL, None)),
    ({"chip_erase_mode": "ERASE_ALL"}, "stm32", (EraseMode.ALL, "ERASE_ALL")),
])
def test_resolve_erase_defaults_to_none_and_keeps_nordic_modes_vendor_specific(settings, backend, expected) -> None:
    programmer = STLINK if backend == "stm32" else None
    from embeint_htf_station.programming import create_backend
    assert resolve_erase(StageSettings(name="s", **settings), create_backend(programmer)) == expected


def test_resolve_erase_rejects_conflicting_generic_and_nordic_modes() -> None:
    with pytest.raises(ProgrammingError, match="conflicts with chip_erase_mode"):
        resolve_erase(StageSettings(name="s", erase_mode="none", chip_erase_mode="ERASE_ALL"), NrfutilBackend(None))


# -- stages ----------------------------------------------------------------

async def test_firmware_flash_dispatches_to_stm32_backend_without_erase_by_default(tmp_path: Path) -> None:
    runner = FakeRunner()
    stage = FirmwareFlashStage(
        StageSettings(name="flash", programmer="st", firmware_id="fw", path="app.hex"),
        {"st": STLINK}, Firmware(tmp_path / "app.hex"), runner,  # type: ignore[arg-type]
    )
    logger = Logger()
    result = await stage.run(logger, StageContext("DUT"))
    assert result.outcome == "passed", logger.entries
    assert runner.commands == [("STM32_Programmer_CLI", "-c", "port=SWD", "sn=066DFF", "--skipErase", "-w",
                                str(tmp_path / "app.hex"), "-v")]


async def test_firmware_flash_rejects_nordic_erase_on_other_backend_before_download(tmp_path: Path) -> None:
    firmware = Firmware(tmp_path / "app.hex")
    runner = FakeRunner()
    stage = FirmwareFlashStage(
        StageSettings(name="flash", programmer="st", firmware_id="fw", path="app.hex", chip_erase_mode="ERASE_ALL"),
        {"st": STLINK}, firmware, runner,  # type: ignore[arg-type]
    )
    logger = Logger()
    result = await stage.run(logger, StageContext("DUT"))
    assert result.outcome == "failed"
    assert "chip_erase_mode is a Nordic nrfutil setting" in logger.entries[-1][1]
    assert runner.commands == []


async def test_firmware_flash_esptool_no_erase_fails_with_guidance_and_no_command(tmp_path: Path) -> None:
    image = write_hex(tmp_path / "app.hex", [data_record(0, b"\x01")])
    runner = FakeRunner()
    stage = FirmwareFlashStage(StageSettings(name="flash", programmer="esp", firmware_id="fw", path="app.hex"),
                               {"esp": ESP}, Firmware(image), runner)  # type: ignore[arg-type]
    logger = Logger()
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert "erase_mode: touched_ranges" in logger.entries[-1][1]
    assert runner.commands == []


async def test_mcu_erase_requires_explicit_mode_and_runs_backend_erase() -> None:
    runner = FakeRunner()
    logger = Logger()
    missing = McuEraseStage(StageSettings(name="erase", kind="mcu_erase", programmer="st"), {"st": STLINK}, runner)
    assert (await missing.run(logger, StageContext("DUT"))).outcome == "failed"
    assert logger.entries[-1] == ("error", "mcu_erase requires an explicit erase_mode (all)")
    assert runner.commands == []
    explicit = McuEraseStage(StageSettings(name="erase", kind="mcu_erase", programmer="st", erase_mode="all"),
                             {"st": STLINK}, runner)
    assert (await explicit.run(Logger(), StageContext("DUT"))).outcome == "passed"
    assert runner.commands[-1][-2:] == ("-e", "all")


async def test_generic_recover_and_reset_report_unsupported_operations() -> None:
    logger = Logger()
    stage = McuRecoverStage(StageSettings(name="recover", programmer="esp"), {"esp": ESP}, FakeRunner())
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert "does not support recover" in logger.entries[-1][1]
    runner = FakeRunner()
    assert (await McuResetStage(StageSettings(name="reset", programmer="st"), {"st": STLINK}, runner)
            .run(Logger(), StageContext("DUT"))).outcome == "passed"
    assert runner.commands[-1][-1] == "-rst"


async def test_legacy_nrfutil_reset_kind_rejects_other_backends() -> None:
    logger = Logger()
    runner = FakeRunner()
    stage = NrfutilDeviceResetStage(StageSettings(name="reset", kind="nrfutil_reset", programmer="st"),
                                    {"st": STLINK}, runner)
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert logger.entries[-1][1] == "stage kind nrfutil_reset requires backend nrfutil, not stm32cubeprogrammer"
    assert runner.commands == []


async def test_hardware_id_reads_explicit_address_through_backend() -> None:
    runner = FakeRunner(memory={0x1FFF7590: bytes.fromhex("11223344 55667788 99aabbcc")})
    context = StageContext("DUT")
    stage = HardwareIdStage(
        StageSettings(name="uid", kind="hardware_id", programmer="st", hardware_id_address="0x1FFF7590",
                      hardware_id_words=3),
        {"st": STLINK}, runner,
    )
    assert (await stage.run(Logger(), context)).outcome == "passed"
    assert context.get_output_value("hardware_id") == "ccbbaa998877665544332211"


async def test_hardware_id_on_other_backend_requires_explicit_address() -> None:
    logger = Logger()
    stage = HardwareIdStage(StageSettings(name="uid", kind="hardware_id", programmer="st"), {"st": STLINK}, FakeRunner())
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert "requires hardware_id_address and hardware_id_words" in logger.entries[-1][1]


async def test_provisioning_uses_backend_and_explicit_erase_mode(tmp_path: Path) -> None:
    runner = FakeRunner()
    stage = InfuseProvisioningStage(
        StageSettings(
            name="Provision", kind="infuse_provisioning", programmer="j", provisioning_source="id_pool",
            erase_mode="touched_ranges",
            uicr=(UicrWriteSettings(name="id", address="0x00FF8000", value="0x1234", source="literal"),),
        ),
        {"j": ProgrammerSettings(name="j", kind="jlink", serial_number=7)},
        Settings(org_id="org", station_id="station", firmware_cache_dir=str(tmp_path / "fw")),
        run_command=runner,
    )
    logger = Logger()
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "passed", logger.entries
    assert runner.commands[0][5:7] == ("--options", "chip_erase_mode=ERASE_RANGES_TOUCHED_BY_FIRMWARE,verify=VERIFY_READ")


async def test_provisioning_rejects_invalid_erase_policy_before_reserving_ids(tmp_path: Path) -> None:
    runner = FakeRunner()
    stage = InfuseProvisioningStage(
        StageSettings(name="Provision", kind="infuse_provisioning", programmer="st", provisioning_source="id_pool",
                      chip_erase_mode="ERASE_ALL", constants=("infuse_id",),
                      uicr=(UicrWriteSettings(name="infuse_id", address=0x1FFF7000),)),
        {"st": STLINK},
        Settings(org_id="org", station_id="station", api_base_url="http://192.0.2.1:9"),
        run_command=runner,
    )
    logger = Logger()
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert "chip_erase_mode is a Nordic nrfutil setting" in logger.entries[-1][1]
    assert runner.commands == []


# -- configuration ---------------------------------------------------------

@pytest.mark.parametrize("camel", [False, True])
def test_programmer_backend_fields_accept_snake_and_camel_case(camel: bool) -> None:
    keys = {"baud_rate": "baudRate", "usb_id": "usbId", "speed_khz": "speedKhz", "timeout_seconds": "timeoutSeconds",
            "flash_sector_size": "flashSectorSize", "connect_under_reset": "connectUnderReset"}
    raw = {"baud_rate": 115200, "usb_id": "0x1fc9:0x0021", "speed_khz": 4000, "timeout_seconds": 120,
           "flash_sector_size": "0x200", "connect_under_reset": True}
    if camel:
        raw = {keys[key]: value for key, value in raw.items()}
    programmer = parse_programmer_settings({"programmers": [{
        "name": "nxp", "kind": "usb", "backend": "BLHOST", "target_device": "lpc55s69", **raw,
    }]})[0]
    assert programmer.backend == "blhost"
    assert programmer.baud_rate == 115200
    assert programmer.usb_id == "0x1fc9:0x0021"
    assert programmer.flash_sector_size == 0x200
    assert programmer.timeout_seconds == 120
    assert programmer.connect_under_reset is True


@pytest.mark.parametrize(("raw", "message"), [
    ({"baud_rate": 1, "baudRate": 2}, "sets both baud_rate and baudRate"),
    ({"timeout_seconds": 0}, "timeout_seconds"),
    ({"timeout_seconds": 7200}, "timeout_seconds"),
])
def test_programmer_backend_fields_are_validated(raw, message) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_programmer_settings({"programmers": [{"name": "p", "kind": "serial", **raw}]})


@pytest.mark.parametrize("camel", [False, True])
def test_stage_programming_fields_parse_and_round_trip(camel: bool) -> None:
    raw = {
        ("eraseMode" if camel else "erase_mode"): "touched_ranges",
        ("loadAddress" if camel else "load_address"): "0x08004000",
        ("resetAfter" if camel else "reset_after"): True,
        "verify": False,
        ("protectedRegions" if camel else "protected_regions"): [
            {"name": "uicr", "address": "0x00FF8000", "size": "0x1000"},
        ],
    }
    stage = parse_stage_settings({"stages": [{"name": "Flash", "kind": "firmware_flash", **raw}]})[0]
    assert (stage.erase_mode, stage.load_address, stage.reset_after, stage.verify) == (
        "touched_ranges", 0x08004000, True, False,
    )
    assert stage.protected_regions[0].address == 0x00FF8000 and stage.protected_regions[0].size == 0x1000
    assert StageSettings.model_validate_json(stage.model_dump_json()) == stage


def test_stage_programming_defaults_are_no_erase_with_verify() -> None:
    stage = parse_stage_settings({"stages": [{"name": "Flash", "kind": "firmware_flash"}]})[0]
    assert (stage.erase_mode, stage.chip_erase_mode, stage.verify, stage.reset_after) == (
        None, "ERASE_NONE", True, False,
    )


@pytest.mark.parametrize(("raw", "message"), [
    ({"erase_mode": "ERASE_ALL"}, "erase_mode"),
    ({"verify": "yes"}, "'verify' must be true or false"),
    ({"protected_regions": [{"address": 0, "size": 0}]}, "size"),
    ({"protected_regions": [{"address": 0, "size": 1, "extra": 1}]}, "extra"),
    ({"load_address": "-0x1"}, "load_address"),
])
def test_stage_programming_fields_reject_invalid_values(raw, message) -> None:
    with pytest.raises(ConfigError, match=message):
        parse_stage_settings({"stages": [{"name": "Flash", **raw}]})


def test_multi_vendor_sample_selects_explicit_backends_and_erase(monkeypatch: pytest.MonkeyPatch) -> None:
    from embeint_htf_station.config import load_settings_from_yaml
    from embeint_htf_station.programming import create_backend

    monkeypatch.setenv("HTF_ORG_ID", "org-1")
    monkeypatch.setenv("HTF_STATION_ID", "station-1")
    settings = load_settings_from_yaml(Path(__file__).parents[1] / "samples/multi-vendor-programming/config.yaml")
    backends = {programmer.name: create_backend(programmer).name for programmer in settings.programmers}
    assert backends == {"nordic": "nrfutil", "stm32": "stm32cubeprogrammer", "esp32": "esptool", "nxp": "blhost",
                        "openocd_dap": "openocd", "openocd_jlink": "openocd"}
    stages = {stage.name: stage for plan in settings.plans for stage in plan.stages}
    assert stages["ESP32 flash merged image"].erase_mode == "touched_ranges"
    assert stages["NXP flash application"].erase_mode is None  # no erase; the plan erases explicitly first
    assert stages["STM32 flash application"].load_address == 0x08000000
    assert stages["ESP32 burn Infuse ID"].efuse_burn is True
    assert stages["CMSIS-DAP flash application (no erase)"].erase_mode is None


async def test_multi_vendor_sample_nordic_release_lane_passes_protection_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The sample's range-erased Nordic release with a protected UICR must be runnable (simulated)."""
    from embeint_htf_station.config import load_settings_from_yaml

    monkeypatch.setenv("HTF_ORG_ID", "org-1")
    monkeypatch.setenv("HTF_STATION_ID", "station-1")
    settings = load_settings_from_yaml(Path(__file__).parents[1] / "samples/multi-vendor-programming/config.yaml")
    stage_settings = next(stage for plan in settings.plans for stage in plan.stages
                          if stage.name == "Nordic flash release")
    image = write_hex(tmp_path / "zephyr.hex", [data_record(0x0000, b"\x00" * 16)])
    runner = FakeRunner()
    stage = FirmwareFlashStage(stage_settings, {p.name: p for p in settings.programmers}, Firmware(image), runner)
    logger = Logger()
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "passed", logger.entries
    assert "chip_erase_mode=ERASE_RANGES_TOUCHED_BY_FIRMWARE" in runner.commands[0][6]


async def test_hardware_id_on_legacy_jlink_keeps_jlinkexe_reader_for_non_nordic_targets(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from embeint_htf_station.stages import hardware_id

    seen = []

    async def fake_read(programmer, target, _logger, _runner=None):
        seen.append((programmer.target_device, target.address, target.words))
        return "0011"

    monkeypatch.setattr(hardware_id, "_read_hardware_id", fake_read)
    stage = HardwareIdStage(
        StageSettings(name="uid", kind="hardware_id", programmer="j", hardware_id_address="0x1FFF7590",
                      hardware_id_words=1),
        {"j": ProgrammerSettings(name="j", kind="jlink", target_device="STM32L476RG")},
    )
    assert (await stage.run(Logger(), StageContext("DUT"))).outcome == "passed"
    assert seen == [("STM32L476RG", 0x1FFF7590, 1)]


@pytest.mark.parametrize("fields", [
    "erase_mode: all, eraseMode: none",
    "chipEraseMode: ERASE_NONE, chip_erase_mode: ERASE_ALL",
    "efuse_burn: true, efuseBurn: false",
    "protectedRegions: [{address: 0, size: 4}], protected_regions: []",
    "load_address: 0, loadAddress: 1024",
    "reset_after: true, resetAfter: false",
])
def test_conflicting_programming_aliases_are_rejected(fields: str) -> None:
    from embeint_htf_station.config import parse_stage_settings_from_yaml_text

    with pytest.raises(ConfigError, match="sets both"):
        parse_stage_settings_from_yaml_text("stages: [{name: flash, " + fields + "}]")


@pytest.mark.parametrize("key", ["chip_erase_mode", "chipEraseMode"])
def test_explicit_no_erase_is_distinct_from_omission(key: str) -> None:
    from embeint_htf_station.config import parse_stage_settings_from_yaml_text

    backend = NrfutilBackend(None, FakeRunner())
    stage = parse_stage_settings_from_yaml_text("stages: [{name: flash, erase_mode: all, " + key + ": ERASE_NONE}]")[0]
    with pytest.raises(ProgrammingError, match="conflicts"):
        resolve_erase(stage, backend)
    implicit = parse_stage_settings_from_yaml_text("stages: [{name: flash, erase_mode: all}]")[0]
    assert resolve_erase(implicit, backend) == (EraseMode.ALL, None)
    assert resolve_erase(StageSettings.model_validate_json(implicit.model_dump_json()), backend) == (EraseMode.ALL, None)
    with pytest.raises(ProgrammingError, match="conflicts"):
        resolve_erase(StageSettings.model_validate_json(stage.model_dump_json()), backend)


async def test_shared_serial_port_is_locked_for_the_entire_stage() -> None:
    from datetime import UTC, datetime
    from uuid import uuid4

    from embeint_htf_station.stages.base import StageResult
    from embeint_htf_station.stations.basic import BasicStation

    entered = asyncio.Event()
    blocked = asyncio.Event()
    release = asyncio.Event()
    order = []

    class Publisher:
        async def publish(self, topic, payload, qos):
            if "blocked" in payload:
                blocked.set()

    class SimulatedStage:
        def __init__(self, settings):
            self.name = settings.name

        async def run(self, logger, context):
            order.append(self.name)
            entered.set()
            await release.wait()
            now = datetime.now(UTC)
            return StageResult(self.name, "passed", now, now)

    alias = ESP.model_copy(update={"name": "alias"})
    station = BasicStation(Settings(org_id="org", station_id="station", programmers=(ESP, alias)),
                           stage_factories={"test": SimulatedStage})

    async def run(lane, programmer):
        stage = StageSettings(name=lane, kind="test", programmer=programmer.name)
        return await station._run_test(Publisher(), lane, str(uuid4()), stages=[stage], lane=lane)

    async with asyncio.timeout(5), asyncio.TaskGroup() as group:
        first = group.create_task(run("left", ESP))
        await entered.wait()
        second = group.create_task(run("right", alias))
        await blocked.wait()
        assert order == ["left"]
        release.set()
    assert first.result().outcome == second.result().outcome == "passed"
    assert order == ["left", "right"]


async def test_standalone_erase_rejects_explicit_nordic_no_erase() -> None:
    runner = FakeRunner()
    settings = StageSettings(name="erase", kind="mcu_erase", erase_mode="all", chip_erase_mode="ERASE_NONE")
    result = await McuEraseStage(settings, {}, runner).run(Logger(), StageContext("DUT"))
    assert result.outcome == "failed" and runner.commands == []
