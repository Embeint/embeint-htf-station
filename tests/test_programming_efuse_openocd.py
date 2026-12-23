"""ESP32 eFuse Infuse ID provisioning, OpenOCD backend and provisioned-range protection.

All tool interaction is simulated with injected runners. The eFuse summary
fixtures mirror ``espefuse`` 5.1 ``summary --format json`` output captured in
``--virt`` mode (no hardware); nothing here burns eFuse or touches a probe.
"""
from __future__ import annotations

import asyncio
import json
import shutil
import struct
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

from embeint_htf_station.config import ProgrammerSettings, ProtectedRegionSettings, Settings, StageSettings, UicrWriteSettings
from embeint_htf_station.programming import EraseMode, ProgramRequest, ProgrammingError, UnsupportedOperationError
from embeint_htf_station.programming.backends.esp_efuse import block_image, layout_for, parse_summary
from embeint_htf_station.programming.backends.openocd import _ERASE_ALL_BANKS as ERASE_MAIN_BANKS
from embeint_htf_station.programming.backends.openocd import OpenOcdBackend, _require_driver
from embeint_htf_station.programming.interface import CommandOutput, MemoryRegion
from embeint_htf_station.stages import infuse_efuse
from embeint_htf_station.stages.base import StageContext
from embeint_htf_station.stages.hardware_id import HardwareIdStage
from embeint_htf_station.stages.id_pool import PoolReservation
from embeint_htf_station.stages.infuse_efuse import InfuseEfuseProvisioningStage
from embeint_htf_station.stages.infuse_provisioning import InfuseProvisioningStage
from embeint_htf_station.stages.programming import FirmwareFlashStage, McuEraseStage, McuRecoverStage
from tests.programming_fakes import FakeRunner, Logger, data_record, ela_record, write_hex

ESP_S3 = ProgrammerSettings(name="esp", kind="serial", backend="esptool", port="/dev/ttyACM0", target_device="esp32s3")
ESP32 = ESP_S3.model_copy(update={"target_device": "esp32"})
MAC = "24:0a:c4:11:22:33"
INFUSE_ID = 0x00D0C0B0A0908070


def summary(block: bytes, *, block_name: str = "BLOCK_USR_DATA", mac: str = MAC,
            mac_status: str = "(OK)", coding: str | None = None) -> CommandOutput:
    data = {
        "MAC": {"name": "MAC", "block": 1, "value": f"{mac} {mac_status}"},
        block_name: {"name": block_name, "block": 3, "value": " ".join(f"{byte:02x}" for byte in block)},
    }
    if coding is not None:
        data["CODING_SCHEME"] = {"name": "CODING_SCHEME", "value": coding}
    return CommandOutput("espefuse v5.1.0\n\n=== Run \"summary\" command ===\n" + json.dumps(data, indent=4))


class EfuseChip:
    """Simulated espefuse: summary reflects burns, burn records the 32-byte file."""

    def __init__(self, block: bytes = bytes(32), **summary_args) -> None:
        self.block = block
        self.summary_args = summary_args
        self.burned: list[bytes] = []
        self.corrupt_readback = False
        self.resets = 0

    def __call__(self, command: tuple[str, ...]) -> CommandOutput | None:
        if "burn" in command:
            layout = layout_for(command[command.index("--chip") + 1])
            data = block_image(int(command[-1]), layout)
            self.burned.append(data)
            self.block = bytes(a | b for a, b in zip(self.block, data))
            if self.corrupt_readback:
                self.block = bytes(32)
            return CommandOutput("BURN BLOCK3  - OK (write block == read block)")
        if "summary" in command:
            return summary(self.block, **self.summary_args)
        if command[-1] == "read-mac" and command[0] == "esptool":
            self.resets += 1  # esptool --after hard-reset read-mac restarts the chip
            return None
        raise AssertionError(f"unexpected command {command}")


def efuse_stage(chip: EfuseChip, programmer: ProgrammerSettings = ESP_S3, **settings) -> tuple[
    InfuseEfuseProvisioningStage, FakeRunner,
]:
    runner = FakeRunner(respond=chip)
    stage = InfuseEfuseProvisioningStage(
        StageSettings(name="Burn Infuse ID", kind="infuse_efuse_provisioning", programmer="esp",
                      **{"efuse_burn": True, **settings}),
        {"esp": programmer}, Settings(org_id="org", station_id="station"), run_command=runner,
    )
    stage._resolve_infuse_values = lambda programmer, hardware_id, keys=None: (  # type: ignore[method-assign]
        {"infuse_id": f"0x{INFUSE_ID:016X}"} if hardware_id == "240ac4112233" else {}
    )
    return stage, runner


def context_with_hardware_id(value: str = "240ac4112233") -> StageContext:
    context = StageContext("DUT")
    context.set_output("Read MAC", "hardware_id", value)
    return context


# -- eFuse layout and parsing ----------------------------------------------

def test_infuse_id_layouts_follow_esp_idf_user_data_tables() -> None:
    assert (layout_for("esp32s3").block, layout_for("esp32s3").offset) == ("BLOCK_USR_DATA", 0)
    assert (layout_for("esp32").block, layout_for("esp32").offset) == ("BLOCK3", 24)
    image = block_image(INFUSE_ID, layout_for("esp32"))
    assert len(image) == 32 and image[:24] == bytes(24)  # classic custom MAC/ADC/version bytes unburned
    assert int.from_bytes(image[24:], "little") == INFUSE_ID
    with pytest.raises(ProgrammingError, match="not supported on esp32c2"):
        layout_for("esp32c2")


def test_summary_parsing_uses_real_espefuse_value_formats() -> None:
    block = block_image(0x0102030405060708, layout_for("esp32s3"))
    state = parse_summary(summary(block).stdout, layout_for("esp32s3"))
    assert state.factory_mac == "240ac4112233"
    assert state.infuse_id(layout_for("esp32s3")) == 0x0102030405060708
    classic = parse_summary(summary(bytes(32), block_name="BLOCK3", mac_status="(CRC 0x0d OK)",
                                    coding="NONE (BLK1-3 len=256 bits)").stdout, layout_for("esp32"))
    assert classic.coding_scheme.startswith("NONE")
    with pytest.raises(ProgrammingError, match="valid factory MAC"):
        parse_summary(summary(bytes(32), mac_status="(CRC 0x00 has an error)").stdout, layout_for("esp32s3"))
    with pytest.raises(ProgrammingError, match="as 32 bytes"):
        parse_summary(summary(bytes(8)).stdout, layout_for("esp32s3"))


# -- eFuse provisioning stage ----------------------------------------------

async def test_efuse_burn_requires_explicit_consent_before_any_command() -> None:
    stage, runner = efuse_stage(EfuseChip(), efuse_burn=False)
    logger = Logger()
    assert (await stage.run(logger, context_with_hardware_id())).outcome == "failed"
    assert "set efuse_burn: true" in logger.entries[-1][1]
    assert runner.commands == []


async def test_blank_chip_is_burned_once_and_verified() -> None:
    chip = EfuseChip()
    stage, runner = efuse_stage(chip, ESP_S3.model_copy(update={"baud_rate": 460800}))
    context = context_with_hardware_id()
    logger = Logger()
    assert (await stage.run(logger, context)).outcome == "passed", logger.entries
    burn = next(command for command in runner.commands if "burn" in command)
    assert burn == (sys.executable, "-m", "embeint_htf_station.programming.backends.efuse_worker",
                    "--chip", "esp32s3", "--port", "/dev/ttyACM0", "--baud", "460800",
                    "burn", "--expected-mac", "240ac4112233", "--infuse-id", str(INFUSE_ID))
    assert chip.burned == [block_image(INFUSE_ID, layout_for("esp32s3"))]
    assert sum("summary" in command for command in runner.commands) == 3
    assert context.get_output_value("provisioning.infuse_id") == f"0x{INFUSE_ID:016X}"
    assert context.get_output_value("efuse.infuse_id") == f"0x{INFUSE_ID:016X}"
    assert context.get_output_value("efuse.status") == "burned"


async def test_already_provisioned_chip_passes_without_burning() -> None:
    chip = EfuseChip(block_image(INFUSE_ID, layout_for("esp32s3")))
    stage, runner = efuse_stage(chip)
    context = context_with_hardware_id()
    assert (await stage.run(Logger(), context)).outcome == "passed"
    assert chip.burned == [] and not any("burn" in command for command in runner.commands)
    assert context.get_output_value("efuse.status") == "already_provisioned"


async def test_chip_with_different_id_is_never_rewritten() -> None:
    chip = EfuseChip(block_image(0x1234, layout_for("esp32s3")))
    stage, _runner = efuse_stage(chip)
    logger = Logger()
    assert (await stage.run(logger, context_with_hardware_id())).outcome == "failed"
    assert "already holds Infuse ID 0x0000000000001234" in logger.entries[-1][1]
    assert chip.burned == []


async def test_rs_block_with_other_data_is_rejected_before_requesting_an_id() -> None:
    block = bytearray(32)
    block[25] = 0x24  # e.g. custom MAC already burned into USER_DATA
    chip = EfuseChip(bytes(block))
    stage, _runner = efuse_stage(chip)
    requested: list[str] = []
    stage._resolve_infuse_values = lambda *args, **kwargs: requested.append("called") or {}  # type: ignore[method-assign]
    logger = Logger()
    assert (await stage.run(logger, context_with_hardware_id())).outcome == "failed"
    assert "can only be burned once" in logger.entries[-1][1]
    assert requested == [] and chip.burned == []


async def test_classic_esp32_burns_offset_24_and_requires_coding_scheme_none() -> None:
    existing = bytearray(32)
    existing[0:7] = bytes.fromhex("0d240ac4112233")  # custom MAC CRC + MAC stay intact
    chip = EfuseChip(bytes(existing), block_name="BLOCK3", coding="NONE (BLK1-3 len=256 bits)",
                     mac_status="(CRC 0x0d OK)")
    stage, runner = efuse_stage(chip, ESP32)
    assert (await stage.run(Logger(), context_with_hardware_id())).outcome == "passed"
    assert chip.burned == [block_image(INFUSE_ID, layout_for("esp32"))]
    assert chip.block[0:7] == bytes(existing[0:7]) and int.from_bytes(chip.block[24:], "little") == INFUSE_ID

    three_quarter = EfuseChip(bytes(32), block_name="BLOCK3", coding="3/4 (BLK1-3 len=192 bits)",
                              mac_status="(CRC 0x0d OK)")
    stage, _runner = efuse_stage(three_quarter, ESP32)
    logger = Logger()
    assert (await stage.run(logger, context_with_hardware_id())).outcome == "failed"
    assert "requires eFuse coding scheme NONE" in logger.entries[-1][1]


async def test_mac_mismatch_with_looked_up_hardware_id_refuses_to_burn() -> None:
    chip = EfuseChip()
    stage, _runner = efuse_stage(chip)
    logger = Logger()
    assert (await stage.run(logger, context_with_hardware_id("240ac4999999"))).outcome == "failed"
    assert "does not match hardware_id" in logger.entries[-1][1]
    assert chip.burned == []


async def test_readback_mismatch_fails_the_stage() -> None:
    chip = EfuseChip()
    chip.corrupt_readback = True
    stage, _runner = efuse_stage(chip)
    logger = Logger()
    assert (await stage.run(logger, context_with_hardware_id())).outcome == "failed"
    assert "readback" in logger.entries[-1][1]


async def test_efuse_stage_rejects_unsupported_chip_and_backend() -> None:
    stage, runner = efuse_stage(EfuseChip(), ESP_S3.model_copy(update={"target_device": "esp32c2"}))
    logger = Logger()
    assert (await stage.run(logger, context_with_hardware_id())).outcome == "failed"
    assert "not supported on esp32c2" in logger.entries[-1][1] and runner.commands == []
    stage, runner = efuse_stage(EfuseChip(), ProgrammerSettings(
        name="esp", kind="stlink", backend="stm32cubeprogrammer", serial_number="1", target_device="stm32l476rg"))
    assert (await stage.run(logger, context_with_hardware_id())).outcome == "failed"
    assert "requires backend esptool" in logger.entries[-1][1]


def pool(monkeypatch: pytest.MonkeyPatch, value: str) -> list[tuple]:
    calls: list[tuple] = []
    reservation = PoolReservation({"infuse_id": value}, {"infuse_id": "6f0d1c2e-0000-4000-8000-000000000001"})
    monkeypatch.setattr(infuse_efuse, "allocate_variables", lambda *args: calls.append(args) or reservation)
    return calls


async def test_efuse_stage_id_pool_value_stays_committable(monkeypatch: pytest.MonkeyPatch) -> None:
    calls = pool(monkeypatch, str(INFUSE_ID))
    chip = EfuseChip()
    stage, _runner = efuse_stage(chip, provisioning_source="id_pool")
    context = StageContext("DUT")
    assert (await stage.run(Logger(), context)).outcome == "passed"
    assert calls[0][2] == ("infuse_id",)
    assert chip.burned == [block_image(INFUSE_ID, layout_for("esp32s3"))]
    # commit_variables requires the output to equal the reserved value exactly
    assert context.get_output_value("provisioning.infuse_id") == context.reserved_values["infuse_id"] == str(INFUSE_ID)
    assert context.get_output_value("efuse.infuse_id") == f"0x{INFUSE_ID:016X}"


async def test_efuse_stage_id_pool_rerun_matches_claimed_row(monkeypatch: pytest.MonkeyPatch) -> None:
    pool(monkeypatch, str(INFUSE_ID))  # the pool returns the row already claimed for this DUT ID
    chip = EfuseChip(block_image(INFUSE_ID, layout_for("esp32s3")))
    stage, _runner = efuse_stage(chip, provisioning_source="id_pool")
    context = StageContext("DUT")
    assert (await stage.run(Logger(), context)).outcome == "passed"
    assert chip.burned == [] and context.get_output_value("efuse.status") == "already_provisioned"

    pool(monkeypatch, "4660")  # a different DUT ID claimed a different row
    stage, _runner = efuse_stage(chip, provisioning_source="id_pool")
    logger = Logger()
    assert (await stage.run(logger, StageContext("OTHER"))).outcome == "failed"
    assert "reservation 6f0d1c2e-0000-4000-8000-000000000001 for DUT ID OTHER" in logger.entries[-1][1]
    assert "must be reconciled" in logger.entries[-1][1] and chip.burned == []


async def test_hardware_id_stage_reads_esp32_factory_mac() -> None:
    runner = FakeRunner(respond=EfuseChip())
    context = StageContext("DUT")
    stage = HardwareIdStage(StageSettings(name="Read MAC", kind="hardware_id", programmer="esp"), {"esp": ESP_S3},
                            runner)
    assert (await stage.run(Logger(), context)).outcome == "passed"
    assert context.get_output_value("hardware_id") == "240ac4112233"
    assert runner.commands[0][:5] == ("espefuse", "--chip", "esp32s3", "--port", "/dev/ttyACM0")


# -- OpenOCD ---------------------------------------------------------------

OPENOCD = ProgrammerSettings(name="dap", kind="cmsis-dap", backend="openocd", serial_number="E6616407E3",
                             target_config="target/stm32f4x.cfg")
PREFIX = ("openocd", "-f", "interface/cmsis-dap.cfg", "-c", "adapter serial E6616407E3",
          "-c", "transport select swd", "-f", "target/stm32f4x.cfg", "-c", "init")


@pytest.mark.parametrize(("erase", "steps"), [
    (EraseMode.NONE, (_require_driver("stm32f2x"), "flash write_image {/fw/app.hex} 0 ihex",)),
    (EraseMode.TOUCHED_RANGES, ("flash write_image erase {/fw/app.hex} 0 ihex",)),
    (EraseMode.ALL, (ERASE_MAIN_BANKS, "flash write_image {/fw/app.hex} 0 ihex")),
])
async def test_openocd_program_never_uses_erasing_program_helper(erase, steps) -> None:
    runner = FakeRunner()
    await OpenOcdBackend(OPENOCD, runner).program(ProgramRequest(Path("/fw/app.hex"), erase), Logger())
    tcl = runner.commands[0][len(PREFIX):]
    assert runner.commands[0][:len(PREFIX)] == PREFIX
    assert tcl == tuple(item for step in ("reset init", *steps, "verify_image {/fw/app.hex} 0 ihex",
                                          "shutdown") for item in ("-c", step))
    assert not any(item.startswith("program ") for item in runner.commands[0])


async def test_openocd_jlink_binary_speed_and_reset(tmp_path: Path) -> None:
    image = tmp_path / "app.bin"
    image.write_bytes(b"\x00" * 4)
    runner = FakeRunner()
    programmer = ProgrammerSettings(name="j", kind="jlink", backend="openocd", serial_number=801001234,
                                    target_config="target/nrf52.cfg", speed_khz=2000, transport="swd")
    await OpenOcdBackend(programmer, runner).program(
        ProgramRequest(image, load_address=0x1000, verify=False, reset_after=True), Logger(),
    )
    command = runner.commands[0]
    # speed_khz goes after the target script (which sets its own speed) and again
    # after "reset init" (whose handler may change it again)
    assert command[:13] == ("openocd", "-f", "interface/jlink.cfg", "-c", "adapter serial 801001234",
                            "-c", "transport select swd", "-f", "target/nrf52.cfg", "-c", "adapter speed 2000",
                            "-c", "init")
    assert command[13:17] == ("-c", "reset init", "-c", "adapter speed 2000")
    assert f"flash write_image {{{image}}} 0x00001000 bin" in command
    assert "reset run" in command and not any(item.startswith("verify_image") for item in command)


@pytest.mark.parametrize(("update", "message"), [
    ({"serial_number": None}, "requires the probe serial_number"),
    ({"target_config": None}, "requires target_config"),
    ({"transport": "uart"}, "transport swd or jtag"),
    ({"kind": "stlink"}, "does not support programmer kind stlink"),
])
def test_openocd_requires_explicit_probe_and_target(update, message) -> None:
    with pytest.raises(ProgrammingError, match=message):
        OpenOcdBackend(OPENOCD.model_copy(update=update), FakeRunner())


async def test_openocd_erase_reset_read_and_unsupported_recover(tmp_path: Path) -> None:
    def respond(command: tuple[str, ...]):
        dump = next((item for item in command if item.startswith("dump_image")), None)
        if dump:
            Path(dump.split("{")[1].split("}")[0]).write_bytes(b"\x01\x02\x03\x04")
        return None

    runner = FakeRunner(respond=respond)
    backend = OpenOcdBackend(OPENOCD.model_copy(update={"kind": "cmsis_dap"}), runner)
    await backend.erase(EraseMode.ALL, Logger())
    await backend.reset(Logger())
    assert await backend.read_memory(0x1FFF7A10, 4, Logger()) == b"\x01\x02\x03\x04"
    assert runner.commands[0][-5:] == ("-c", "reset init", "-c", ERASE_MAIN_BANKS, "-c", "shutdown")[1:]
    assert runner.commands[1][-3] == "reset run"
    with pytest.raises(UnsupportedOperationError, match="does not support recover"):
        await backend.recover(Logger())
    with pytest.raises(ProgrammingError, match="cannot be passed to OpenOCD"):
        await backend.program(ProgramRequest(Path("/fw/{evil}.hex")), Logger())


# -- provisioned-range protection ------------------------------------------

def uicr_provisioning(tmp_path: Path, runner: FakeRunner, **settings) -> InfuseProvisioningStage:
    return InfuseProvisioningStage(
        StageSettings(
            name="Provision", kind="infuse_provisioning", programmer="j", provisioning_source="id_pool",
            uicr=(UicrWriteSettings(name="infuse_id", address="0x00FF8000", value="0x1234", source="literal",
                                    width_bits=64),),
            **settings,
        ),
        {"j": ProgrammerSettings(name="j", kind="jlink")},
        Settings(org_id="org", station_id="station", firmware_cache_dir=str(tmp_path / "fw")),
        run_command=runner,
    )


class Firmware:
    def __init__(self, path: Path) -> None:
        self.path = path

    def get_file(self, *_args) -> Path:
        return self.path


async def test_provisioned_uicr_is_protected_from_later_release_flash(tmp_path: Path) -> None:
    runner = FakeRunner()
    context = StageContext("DUT")
    assert (await uicr_provisioning(tmp_path, runner).run(Logger(), context)).outcome == "passed"
    assert context.protected_regions == (("Provision:infuse_id", 0x00FF8000, 0x00FF8008),)

    overwriting = write_hex(tmp_path / "with-uicr.hex", [ela_record(0x00FF), data_record(0x8000, b"\x00" * 4)])
    near = write_hex(tmp_path / "near.hex", [ela_record(0x00FF), data_record(0x0000, b"\x00" * 4)])
    far = write_hex(tmp_path / "app.hex", [data_record(0x0000, b"\x00" * 4)])
    cases = [(overwriting, "ERASE_NONE", "overlapping protected region Provision:infuse_id"),
             (near, "ERASE_RANGES_TOUCHED_BY_FIRMWARE", "would erase protected region Provision:infuse_id"),
             (far, "ERASE_RANGES_TOUCHED_BY_FIRMWARE", None)]
    for image, mode, message in cases:
        runner.commands.clear()
        logger = Logger()
        stage = FirmwareFlashStage(
            StageSettings(name="Release", programmer="j", firmware_id="fw", path=image.name, chip_erase_mode=mode),
            {"j": ProgrammerSettings(name="j", kind="jlink")}, Firmware(image), runner,  # type: ignore[arg-type]
        )
        outcome = (await stage.run(logger, context)).outcome
        if message is None:
            assert outcome == "passed", logger.entries
            assert len(runner.commands) == 1
        else:
            assert outcome == "failed" and message in logger.entries[-1][1]
            assert runner.commands == []


async def test_erase_and_recover_refuse_to_destroy_protected_regions(tmp_path: Path) -> None:
    context = StageContext("DUT")
    context.protect_region("Provision:infuse_id", 0x00FF8000, 0x00FF8008)
    runner = FakeRunner()
    programmers = {"j": ProgrammerSettings(name="j", kind="jlink")}
    for stage in (
        McuEraseStage(StageSettings(name="erase", programmer="j", erase_mode="all"), programmers, runner),
        McuRecoverStage(StageSettings(name="recover", programmer="j"), programmers, runner),
    ):
        logger = Logger()
        assert (await stage.run(logger, context)).outcome == "failed"
        assert "would erase protected regions" in logger.entries[-1][1]
    configured = McuEraseStage(
        StageSettings(name="erase", programmer="j", erase_mode="all",
                      protected_regions=(ProtectedRegionSettings(name="id", address=0x1000, size=8),)),
        programmers, runner,
    )
    assert (await configured.run(Logger(), StageContext("DUT"))).outcome == "failed"
    assert runner.commands == []


async def test_provisioning_overlap_is_rejected_before_reserving_ids(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from embeint_htf_station.stages import infuse_provisioning

    reserved = []
    monkeypatch.setattr(infuse_provisioning, "allocate_variables", lambda *args: reserved.append(args))
    runner = FakeRunner()
    stage = uicr_provisioning(
        tmp_path, runner, constants=("infuse_id",),
        protected_regions=(ProtectedRegionSettings(name="factory", address=0x00FF8004, size=4),),
    )
    logger = Logger()
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert "overlapping protected region factory" in logger.entries[-1][1]
    assert reserved == [] and runner.commands == []


def test_unknown_erase_unit_uses_conservative_rounding(tmp_path: Path) -> None:
    from embeint_htf_station.programming.interface import CONSERVATIVE_ERASE_UNIT, MemoryRegion, check_protected_regions

    image = [MemoryRegion(0x08020100, 0x08020200)]
    with pytest.raises(ProgrammingError, match="assumed 262144-byte erase unit"):
        check_protected_regions(image, [MemoryRegion(0x08030000, 0x08030010, "cal")], EraseMode.TOUCHED_RANGES,
                                None, "stm32cubeprogrammer")
    check_protected_regions(image, [MemoryRegion(0x08000000 + CONSERVATIVE_ERASE_UNIT,
                                                 0x08000010 + CONSERVATIVE_ERASE_UNIT, "cal")],
                            EraseMode.TOUCHED_RANGES, None, "stm32cubeprogrammer")


# -- release images after provisioning (zip / ELF / S-record) ----------------

async def test_release_zip_after_provisioning_is_checked_not_blocked(tmp_path: Path) -> None:
    runner = FakeRunner()
    context = StageContext("DUT")
    assert (await uicr_provisioning(tmp_path, runner).run(Logger(), context)).outcome == "passed"

    def zipped(name: str, members: dict[str, bytes]) -> Path:
        path = tmp_path / name
        with zipfile.ZipFile(path, "w") as archive:
            for member, data in members.items():
                archive.writestr(member, data)
        return path

    app = write_hex(tmp_path / "app.hex", [data_record(0x0000, b"\x00" * 4)]).read_bytes()
    uicr = write_hex(tmp_path / "uicr.hex", [ela_record(0x00FF), data_record(0x8000, b"\x00" * 4)]).read_bytes()
    # nRF91 modem firmware and DFU packages have no readable address layout
    modem = zipped("mfw_nrf91x1.zip", {"manifest.json": b"{}", "firmware.update.image.digest.txt": b"x",
                                       "firmware.update.image.segments.0.hex": app, "modem.bin": b"\x00"})
    dfu = zipped("dfu.zip", {"manifest.json": b"{}", "app.bin": b"\x00", "app.dat": b"\x00"})
    configured = (ProtectedRegionSettings(name="cal", address=0x00FF9000, size=8),)
    cases = [
        (zipped("release.zip", {"manifest.json": b"{}", "app.hex": app}), {}, None),
        (zipped("bad.zip", {"manifest.json": b"{}", "app.hex": app, "uicr.hex": uicr}), {},
         "overlapping protected region Provision:infuse_id"),
        (modem, {}, "must be checked before writing"),
        (dfu, {}, "must be checked before writing"),
        (dfu, {"chip_erase_mode": "ERASE_RANGES_TOUCHED_BY_FIRMWARE"},
         "cannot determine the address layout of app.bin in dfu.zip"),
        (dfu, {"protected_regions": configured}, "cannot determine the address layout of app.bin in dfu.zip"),
    ]
    for image, extra, message in cases:
        runner.commands.clear()
        logger = Logger()
        stage = FirmwareFlashStage(
            StageSettings(name="Release", programmer="j", firmware_id="fw", path=image.name, **extra),
            {"j": ProgrammerSettings(name="j", kind="jlink")}, Firmware(image), runner,  # type: ignore[arg-type]
        )
        outcome = (await stage.run(logger, context)).outcome
        if message is None:
            assert outcome == "passed", logger.entries
            assert len(runner.commands) == 1 and "ERASE_NONE" in " ".join(runner.commands[0])
        else:
            assert outcome == "failed" and message in logger.entries[-1][1], logger.entries
            assert runner.commands == []


def test_corrupt_zip_member_is_a_programming_error(tmp_path: Path) -> None:
    from embeint_htf_station.programming.image import load_segments

    path = tmp_path / "release.zip"
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("app.hex", write_hex(tmp_path / "a.hex", [data_record(0, b"\x01" * 64)]).read_bytes())
    raw = bytearray(path.read_bytes())
    start = raw.index(b":")
    raw[start + 10] ^= 0x01  # corrupt the stored member so its CRC no longer matches
    path.write_bytes(bytes(raw))
    with pytest.raises(ProgrammingError, match="cannot read app.hex in release.zip"):
        load_segments(path, None)


def elf32(segments: list[tuple[int, int, bytes, int]]) -> bytes:
    """Minimal little-endian ELF32 with (p_type, paddr, data, vaddr) program headers."""
    header_size, entry = 52, 32
    offset = header_size + entry * len(segments)
    headers, payload = b"", b""
    for p_type, paddr, data, vaddr in segments:
        headers += struct.pack("<IIIIIIII", p_type, offset + len(payload), vaddr, paddr, len(data), len(data), 5, 4)
        payload += data
    ident = b"\x7fELF" + bytes([1, 1, 1]) + bytes(9)
    header = ident + struct.pack("<HHIIIIIHHHHHH", 2, 40, 1, 0, header_size, 0, 0, header_size, entry,
                                 len(segments), 0, 0, 0)
    return header + headers + payload


def srec(kind: str, address: int, data: bytes) -> str:
    width = {"0": 2, "1": 2, "2": 3, "3": 4, "5": 2, "7": 4, "8": 3, "9": 2}[kind]
    body = bytes([width + len(data) + 1]) + address.to_bytes(width, "big") + data
    return f"S{kind}{body.hex().upper()}{(~sum(body)) & 0xFF:02X}"


def test_elf_and_srec_layouts_use_load_addresses(tmp_path: Path) -> None:
    from embeint_htf_station.programming.image import load_segments

    elf = tmp_path / "app.elf"
    # .data: runs from RAM (vaddr) but is loaded from flash (paddr); PT_NOTE is ignored
    elf.write_bytes(elf32([(1, 0x08000000, b"\x01" * 8, 0x08000000), (1, 0x08000100, b"\x02" * 4, 0x20000000),
                           (4, 0x0, b"note", 0x0)]))
    assert [(s.address, len(s.data)) for s in load_segments(elf, None)] == [(0x08000000, 8), (0x08000100, 4)]

    s19 = tmp_path / "app.s19"
    s19.write_text("\n".join([srec("0", 0, b"hdr"), srec("1", 0x1000, b"\xAA\xBB"), srec("3", 0x08000000, b"\x01"),
                              srec("9", 0, b"")]))
    assert [(s.address, s.data) for s in load_segments(s19, None)] == [(0x1000, b"\xAA\xBB"), (0x08000000, b"\x01")]

    bad = tmp_path / "bad.srec"
    bad.write_text(srec("1", 0x1000, b"\xAA")[:-2] + "00")
    with pytest.raises(ProgrammingError, match="checksum"):
        load_segments(bad, None)
    with pytest.raises(ProgrammingError, match="not a valid ELF"):
        (tmp_path / "x.elf").write_bytes(b"\x7fELX" + bytes(60))
        load_segments(tmp_path / "x.elf", None)


async def test_openocd_elf_release_is_checked_against_protected_regions(tmp_path: Path) -> None:
    elf = tmp_path / "app.elf"
    elf.write_bytes(elf32([(1, 0x08000000, b"\x01" * 8, 0x08000000)]))
    protected = (MemoryRegion(0x08000004, 0x08000008, "id"),)
    runner = FakeRunner()
    with pytest.raises(ProgrammingError, match="overlapping protected region id"):
        await OpenOcdBackend(OPENOCD, runner).program(ProgramRequest(elf, protected_regions=protected), Logger())
    assert runner.commands == []


# -- smaller review fixes ------------------------------------------------------

async def test_blhost_rejects_nordic_vendor_erase_mode(tmp_path: Path) -> None:
    from embeint_htf_station.programming.backends.nxp import BlhostBackend

    image = write_hex(tmp_path / "app.hex", [data_record(0x0000, b"\x00" * 4)])
    programmer = ProgrammerSettings(name="nxp", kind="usb", backend="blhost", usb_id="0x1fc9:0x0021",
                                    target_device="mcxn947")
    runner = FakeRunner()
    with pytest.raises(ProgrammingError, match="chip_erase_mode"):
        await BlhostBackend(programmer, runner).program(
            ProgramRequest(image, EraseMode.ALL, vendor_erase_mode="ERASE_CTRL_AP"), Logger(),
        )
    assert runner.commands == []


def test_station_supplied_backends_cannot_replace_builtins() -> None:
    from embeint_htf_station.programming.registry import create_backend

    with pytest.raises(ValueError, match="cannot replace built-in backends: 'esptool'"):
        create_backend(ESP_S3, backends={"ESPTool": lambda p, r: None})  # type: ignore[arg-type,return-value]


@pytest.mark.parametrize(("raw", "message"), [
    ({"backend": 1}, "backend must be a string"),
    ({"transport": ["swd"]}, "transport must be a string"),
    ({"flash_sector_size": "4k"}, "flash_sector_size must be an integer"),
])
def test_invalid_programmer_field_types_are_config_errors(raw, message) -> None:
    from embeint_htf_station.config import ConfigError, parse_programmer_settings

    with pytest.raises(ConfigError, match=message):
        parse_programmer_settings({"programmers": [{"name": "p", "kind": "serial", **raw}]})


@pytest.mark.parametrize(("esptool", "espefuse"), [
    (None, "espefuse"),
    ("esptool", "espefuse"),
    ("esptool.py", "espefuse.py"),
    ("/opt/esptool/esptool.py", "/opt/esptool/espefuse.py"),
    ("/usr/local/bin/esptool", "/usr/local/bin/espefuse"),
    ("C:\\tools\\esptool.exe", "C:\\tools\\espefuse.exe"),
    ("/opt/bin/esp-wrapper", "espefuse"),
])
def test_espefuse_is_found_next_to_configured_esptool(esptool, espefuse) -> None:
    from embeint_htf_station.programming.backends.esp_efuse import espefuse_executable

    assert espefuse_executable(esptool) == espefuse


async def test_hardware_id_blank_address_still_reads_esp32_factory_mac() -> None:
    runner = FakeRunner(respond=EfuseChip())
    context = StageContext("DUT")
    stage = HardwareIdStage(StageSettings(name="Read MAC", kind="hardware_id", programmer="esp",
                                          hardware_id_address=""), {"esp": ESP_S3}, runner)
    assert (await stage.run(Logger(), context)).outcome == "passed"
    assert context.get_output_value("hardware_id") == "240ac4112233"


@pytest.mark.skipif(shutil.which("tclsh") is None, reason="tclsh not installed")
@pytest.mark.parametrize(("banks", "erased", "error"), [
    # stm32f4x.cfg: main flash plus an OTP bank that the stm32f2x driver refuses to erase
    (["stm32f4x.flash", "stm32f4x.otp"], ["0"], None),
    # nrf52.cfg: main flash plus UICR, which is never treated as generic flash
    (["nrf52.flash", "nrf52.uicr"], ["0"], None),
    (["x.bank1.flash", "x.otp", "x.bank2.flash"], ["0", "2"], None),
    (["stm32h7x.bank1.cm7"], [], "no main flash bank"),
])
def test_openocd_erase_all_tcl_skips_otp_and_uicr_banks(banks, erased, error) -> None:
    """Run the erase script in tclsh with a stand-in ``flash`` command (OpenOCD's flash list format)."""
    listing = " ".join(f"{{name {name} driver d base 0 size 0 bus_width 0 chip_width 0 target t}}" for name in banks)
    script = f"""
proc flash {{args}} {{
    if {{[lindex $args 0] eq "list"}} {{ return {{{listing}}} }}
    puts "erase [lindex $args 1] [lrange $args 2 end]"
}}
if {{[catch {{{ERASE_MAIN_BANKS}}} message]}} {{ puts "error $message" }}
"""
    result = subprocess.run(["tclsh"], input=script, capture_output=True, text=True, check=True, timeout=10)
    lines = result.stdout.splitlines()
    assert [line.split()[1] for line in lines if line.startswith("erase")] == erased
    assert all(line.endswith("0 last") for line in lines if line.startswith("erase"))
    if error:
        assert any(line.startswith("error") and error in line for line in lines)
    else:
        assert not any(line.startswith("error") for line in lines)


# -- second review round -----------------------------------------------------

async def test_runner_enforces_after_for_efuse_id_pool_stage(monkeypatch: pytest.MonkeyPatch) -> None:
    from uuid import uuid4

    from embeint_htf_station.config import StageDependencySettings
    from embeint_htf_station.stations.basic import BasicStation

    touched: list[str] = []
    monkeypatch.setattr(infuse_efuse, "allocate_variables", lambda *args: touched.append("reserve"))

    async def read_state(self, logger):
        touched.append("espefuse")
        raise AssertionError("must not touch the chip")

    monkeypatch.setattr(infuse_efuse.EspEfuse, "read_state", read_state)
    stage = StageSettings(
        name="Burn Infuse ID", kind="infuse_efuse_provisioning", programmer="esp", efuse_burn=True,
        provisioning_source="id_pool", after=(StageDependencySettings(lane="other", stage="Verify"),),
    )
    settings = Settings(org_id="org", station_id="station", station_key="key", programmers=(ESP_S3,))

    class Publisher:
        async def publish(self, *args, **kwargs) -> None:
            return None

    result = await BasicStation(settings)._run_test(Publisher(), "DUT-1", str(uuid4()), stages=[stage], lane="left")
    assert result.outcome == "failed" and touched == []


async def test_efuse_refuses_to_burn_after_an_earlier_failure() -> None:
    chip = EfuseChip()
    stage, runner = efuse_stage(chip)
    context = context_with_hardware_id()
    context.prerequisites_passed = False
    logger = Logger()
    assert (await stage.run(logger, context)).outcome == "failed"
    assert "earlier stage failed" in logger.entries[-1][1]
    assert runner.commands == [] and chip.burned == []


def test_coalesce_merges_only_segments_sharing_a_sector() -> None:
    from embeint_htf_station.programming.image import Segment, coalesce

    segments = (Segment(0x8000, b"\x01" * 0xC00), Segment(0x8E00, b"\x02" * 0x100), Segment(0xA000, b"\x03"))
    merged = coalesce(segments, 0x1000)
    assert [(s.address, len(s.data)) for s in merged] == [(0x8000, 0xF00), (0xA000, 1)]
    assert merged[0].data[0xC00:0xE00] == b"\xff" * 0x200
    # a segment ending exactly on a sector boundary does not pull in the next sector
    assert len(coalesce((Segment(0x0, b"\x00" * 0x1000), Segment(0x1000, b"\x00")), 0x1000)) == 2


async def test_stm32_no_erase_refuses_sharing_a_sector_with_protected_data(tmp_path: Path) -> None:
    from embeint_htf_station.programming.backends.stm32 import Stm32CubeProgrammerBackend

    programmer = ProgrammerSettings(name="st", kind="stlink", backend="stm32cubeprogrammer", serial_number="066D",
                                    target_device="stm32f407vg", flash_sector_size=0x4000)
    image = write_hex(tmp_path / "app.hex", [ela_record(0x0800), data_record(0x0000, b"\x00" * 4)])
    runner = FakeRunner()
    backend = Stm32CubeProgrammerBackend(programmer, runner)
    same_sector = (MemoryRegion(0x08000100, 0x08000108, "id"),)
    with pytest.raises(ProgrammingError, match="--skipErase is not bench-verified"):
        await backend.program(ProgramRequest(image, protected_regions=same_sector), Logger())
    assert runner.commands == []
    other_sector = (MemoryRegion(0x08004000, 0x08004008, "id"),)
    await backend.program(ProgramRequest(image, protected_regions=other_sector), Logger())
    assert "--skipErase" in runner.commands[0]


@pytest.mark.parametrize(("programmer", "message"), [
    (OPENOCD, "uses backend openocd"),
    (ProgrammerSettings(name="st", kind="stlink", backend="stm32cubeprogrammer", serial_number="066D",
                        target_device="stm32f407vg"), "uses backend stm32cubeprogrammer"),
])
def test_validation_reset_never_sends_other_probes_to_nrfutil(programmer, message) -> None:
    from embeint_htf_station.stages.infuse_validation import InfuseValidationError, _nrfutil_reset_command

    settings = StageSettings(name="validate", kind="infuse_validation_rtt", programmer=programmer.name)
    with pytest.raises(InfuseValidationError, match=message):
        _nrfutil_reset_command(settings, {programmer.name: programmer})
    jlink = ProgrammerSettings(name="j", kind="jlink", serial_number=801001234)
    assert _nrfutil_reset_command(settings.model_copy(update={"programmer": "j"}), {"j": jlink}) == (
        "nrfutil", "device", "reset", "--serial-number", "801001234")


def test_validation_reset_keeps_legacy_kinds_and_uses_configured_nrfutil() -> None:
    from embeint_htf_station.stages.infuse_validation import _nrfutil_reset_command

    settings = StageSettings(name="validate", kind="infuse_validation_rtt", programmer="p")
    legacy = ProgrammerSettings(name="p", kind="segger", serial_number=7)  # no backend: unchanged behaviour
    assert _nrfutil_reset_command(settings, {"p": legacy}) == ("nrfutil", "device", "reset", "--serial-number", "7")
    configured = ProgrammerSettings(name="p", kind="jlink", backend="nrfutil", executable="/opt/nrfutil/bin/nrfutil")
    assert _nrfutil_reset_command(settings, {"p": configured})[0] == "/opt/nrfutil/bin/nrfutil"


def test_efuse_summary_with_unexpected_shapes_is_an_efuse_error() -> None:
    from embeint_htf_station.programming.backends.esp_efuse import EfuseError

    text = json.dumps({"MAC": "24:0a:c4:11:22:33 (OK)", "BLOCK_USR_DATA": "00 " * 32})
    with pytest.raises(EfuseError, match="unexpected format"):
        parse_summary(text, layout_for("esp32s3"))


def test_intel_hex_extended_segment_records_wrap_within_the_segment() -> None:
    from embeint_htf_station.programming.image import parse_intel_hex

    def record(offset: int, kind: int, payload: bytes) -> str:
        body = bytes([len(payload)]) + offset.to_bytes(2, "big") + bytes([kind]) + payload
        return ":" + (body + bytes([(-sum(body)) & 0xFF])).hex().upper()

    text = "\n".join([record(0, 0x02, b"\x10\x00"), record(0xFFFC, 0x00, bytes(range(8))), ":00000001FF"])
    segments = parse_intel_hex(text)
    # segment base 0x10000: bytes 4..7 wrap to the start of the segment, not past its end
    assert [(s.address, s.data) for s in segments] == [(0x10000, bytes(range(4, 8))), (0x1FFFC, bytes(range(4)))]


def test_backend_collisions_fail_at_station_startup_and_bad_regions_fail_stages() -> None:
    from embeint_htf_station.programming.interface import MemoryRegion as Region
    from embeint_htf_station.stations.basic import BasicStation

    with pytest.raises(ValueError, match="cannot replace built-in backends: 'nrfutil'"):
        BasicStation(Settings(org_id="org", station_id="station"), programming_backends={"nrfutil": object})
    # stage handlers catch ProgrammingError; existing callers may still catch ValueError
    with pytest.raises(ProgrammingError):
        Region(0x10, 0x10, "empty")
    with pytest.raises(ValueError):
        Region(-1, 0x10)


async def test_infuse_provisioning_negative_uicr_address_fails_the_stage(tmp_path: Path) -> None:
    runner = FakeRunner()
    stage = InfuseProvisioningStage(
        StageSettings(name="Provision", kind="infuse_provisioning", programmer="j", provisioning_source="id_pool",
                      uicr=(UicrWriteSettings(name="id", address=-16, value="1",
                                              source="literal", width_bits=32),)),
        {"j": ProgrammerSettings(name="j", kind="jlink")},
        Settings(org_id="org", station_id="station", firmware_cache_dir=str(tmp_path / "fw")), run_command=runner,
    )
    logger = Logger()
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert runner.commands == []


# -- fourth review round -----------------------------------------------------

async def test_runner_keeps_progress_bar_final_state_without_newlines() -> None:
    import sys

    from embeint_htf_station.programming.runner import MAX_LINE, run_command

    # 200 KiB of carriage-return redraws and no newline until the end (CubeProgrammer-style)
    script = ("import sys\nfor i in range(20000): sys.stdout.write(f'\\r{i:>9}%')\n"
              "sys.stdout.write('\\rdone\\nnext line\\n'); sys.stdout.write('x' * 20000)")
    logger = Logger()
    output = await run_command((sys.executable, "-c", script), logger)
    assert output.stdout.splitlines()[:2] == ["done", "next line"]
    assert len(output.stdout.splitlines()[2]) == MAX_LINE


async def test_runner_terminates_the_tool_when_logging_fails(tmp_path: Path) -> None:
    import os
    import sys

    from embeint_htf_station.programming.runner import run_command

    marker = tmp_path / "pid"
    script = (f"import os, time; open({str(marker)!r}, 'w').write(str(os.getpid())); "
              "print('hello', flush=True); time.sleep(60)")

    class Broken:
        calls = 0

        async def log(self, level: str, message: str) -> None:
            Broken.calls += 1
            if Broken.calls > 1:  # the "running:" line succeeds, the first tool line fails
                raise ValueError("log sink failed")

    with pytest.raises(ValueError, match="log sink failed"):
        await run_command((sys.executable, "-c", script), Broken())
    with pytest.raises(ProcessLookupError):
        os.kill(int(marker.read_text()), 0)


async def test_failed_burn_publishes_no_infuse_id() -> None:
    chip = EfuseChip()
    chip.corrupt_readback = True
    stage, _runner = efuse_stage(chip)
    context = context_with_hardware_id()
    assert (await stage.run(Logger(), context)).outcome == "failed"
    for key in ("efuse.infuse_id", "efuse.status", "provisioning.infuse_id"):
        assert context.get_output_value(key) is None


async def test_hardware_id_words_without_address_is_not_replaced_by_factory_mac() -> None:
    runner = FakeRunner(respond=EfuseChip())
    logger = Logger()
    stage = HardwareIdStage(StageSettings(name="Read", kind="hardware_id", programmer="esp", hardware_id_words=2),
                            {"esp": ESP_S3}, runner)
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert "requires hardware_id_address and hardware_id_words" in logger.entries[-1][1]
    assert runner.commands == []


# -- fifth review round ------------------------------------------------------

async def test_runner_keeps_crlf_lines() -> None:
    import sys

    from embeint_htf_station.programming.runner import run_command

    logger = Logger()
    script = "import sys; sys.stdout.buffer.write(b'{\\r\\n  \"ok\": 1\\r\\n}\\r\\n'); sys.stderr.buffer.write(b'bad\\r\\n')"
    output = await run_command((sys.executable, "-c", script), logger)
    assert output.stdout.splitlines() == ["{", '  "ok": 1', "}"]
    assert ("warning", "bad") in logger.entries


async def test_provisioning_precheck_matches_stm32_no_erase_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from embeint_htf_station.stages import infuse_provisioning

    reserved: list[tuple] = []
    monkeypatch.setattr(infuse_provisioning, "allocate_variables", lambda *args: reserved.append(args))
    runner = FakeRunner()
    stage = InfuseProvisioningStage(
        StageSettings(name="Provision", kind="infuse_provisioning", programmer="st", provisioning_source="id_pool",
                      constants=("infuse_id",),
                      uicr=(UicrWriteSettings(name="infuse_id", address="0x1FFF7000", source="literal", value="1",
                                              width_bits=64),),
                      protected_regions=(ProtectedRegionSettings(name="cal", address=0x1FFF7100, size=8),)),
        {"st": ProgrammerSettings(name="st", kind="stlink", backend="stm32cubeprogrammer", serial_number="066D",
                                  target_device="stm32f407vg", flash_sector_size=0x400)},
        Settings(org_id="org", station_id="station", firmware_cache_dir=str(tmp_path / "fw")), run_command=runner,
    )
    logger = Logger()
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert "--skipErase is not bench-verified" in logger.entries[-1][1]
    assert reserved == [] and runner.commands == []


async def test_bad_hardware_id_address_fails_the_stage() -> None:
    logger = Logger()
    stage = HardwareIdStage(StageSettings(name="Read", kind="hardware_id", programmer="esp",
                                          hardware_id_address="0x1FFF_75G0", hardware_id_words=2),
                            {"esp": ESP_S3}, FakeRunner())
    assert (await stage.run(logger, StageContext("DUT"))).outcome == "failed"
    assert "is not an integer or 0x-prefixed hex value" in logger.entries[-1][1]


async def test_unusable_id_pool_value_is_never_recorded(monkeypatch: pytest.MonkeyPatch) -> None:
    pool(monkeypatch, "not-a-number")
    chip = EfuseChip()
    stage, _runner = efuse_stage(chip, provisioning_source="id_pool")
    context = StageContext("DUT")
    assert (await stage.run(Logger(), context)).outcome == "failed"
    assert context.get_output_value("provisioning.infuse_id") is None and "infuse_id" not in context.reserved_values
    assert chip.burned == []


# -- sixth review round ------------------------------------------------------

async def test_helper_holding_the_pipes_does_not_turn_success_into_a_timeout(tmp_path: Path) -> None:
    import os
    import sys
    import time

    from embeint_htf_station.programming.runner import run_command, run_with_timeout

    marker = tmp_path / "helper.pid"
    # The launcher starts a helper that inherits stdout, records its pid and exits 0 at once.
    script = (
        "import subprocess, sys\n"
        "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"open({str(marker)!r}, 'w').write(str(helper.pid))\n"
        "print('programmed', flush=True)\n"
    )
    logger = Logger()
    started = time.monotonic()
    output = await run_with_timeout(run_command, (sys.executable, "-c", script), logger, 30)
    assert output.stdout == "programmed" and time.monotonic() - started < 15
    assert any("left helper processes running" in text for _level, text in logger.entries)
    helper = int(marker.read_text())
    for _ in range(100):
        try:
            os.kill(helper, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(helper, 9)
        pytest.fail("helper process survived the timeout")


def test_explicit_zero_hardware_id_address_is_not_replaced_by_table() -> None:
    from embeint_htf_station.stages.hardware_id import _target_for

    programmer = ProgrammerSettings(name="j", kind="jlink", target_device="nrf54l15_xxca")
    target = _target_for(programmer, StageSettings(name="uid", kind="hardware_id", hardware_id_address="0x0"))
    assert target.address == 0


def test_align_pads_to_whole_units_without_duplicating_shared_pages() -> None:
    from embeint_htf_station.programming.image import Segment, align

    pages = align((Segment(0x10, b"\x01"), Segment(0x20, b"\x02"), Segment(0x205, b"\x03")), 0x200)
    assert [(page.address, len(page.data)) for page in pages] == [(0x0, 0x200), (0x200, 0x200)]
    assert pages[0].data[0x10] == 1 and pages[0].data[0x20] == 2 and pages[1].data[5] == 3
    assert pages[0].data.count(0xFF) == 0x200 - 2


# -- seventh review round ----------------------------------------------------

def test_openocd_paths_use_forward_slashes() -> None:
    from pathlib import PureWindowsPath

    from embeint_htf_station.programming.backends.openocd import _tcl_path

    assert _tcl_path(PureWindowsPath(r"C:\htf\cache\app.hex")) == "{C:/htf/cache/app.hex}"  # type: ignore[arg-type]
    with pytest.raises(ProgrammingError, match="cannot be passed to OpenOCD"):
        _tcl_path(Path("/tmp/odd\\name.hex"))


async def test_declared_but_unimplemented_reset_never_reports_success() -> None:
    from embeint_htf_station.programming.backends.base import CliBackend
    from embeint_htf_station.programming.interface import Capabilities, Operation

    class Partial(CliBackend):
        name = "partial"
        capabilities = Capabilities(backend="partial", vendor="x", tool="x", probe_kinds=frozenset({"jlink"}),
                                    operations=frozenset({Operation.RESET, Operation.RECOVER}),
                                    program_erase_modes=frozenset(), standalone_erase_modes=frozenset(),
                                    image_suffixes=frozenset(), families=())
        default_executable = "true"

    backend = Partial(ProgrammerSettings(name="p", kind="jlink"), FakeRunner())
    with pytest.raises(UnsupportedOperationError, match="declares reset but does not implement it"):
        await backend.reset(Logger())
    with pytest.raises(UnsupportedOperationError, match="declares recover but does not implement it"):
        await backend.recover(Logger())


async def test_runner_internal_timeout_is_not_reported_as_the_deadline() -> None:
    from embeint_htf_station.programming.runner import run_with_timeout

    async def runner(_args, _logger):
        raise TimeoutError("probe handshake timed out")

    with pytest.raises(TimeoutError, match="probe handshake"):
        await run_with_timeout(runner, ("tool",), Logger(), 600)


async def test_helpers_left_after_a_normal_exit_are_stopped(tmp_path: Path) -> None:
    import os
    import sys

    from embeint_htf_station.programming.runner import run_command

    marker = tmp_path / "helper.pid"
    # the helper detaches its stdio, so the launcher's pipes close and it exits normally
    script = (
        "import subprocess, sys\n"
        "helper = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'],"
        " stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)\n"
        f"open({str(marker)!r}, 'w').write(str(helper.pid))\n"
    )
    logger = Logger()
    await run_command((sys.executable, "-c", script), logger)
    helper = int(marker.read_text())
    for _ in range(100):
        try:
            os.kill(helper, 0)
        except ProcessLookupError:
            break
        await asyncio.sleep(0.05)
    else:
        os.kill(helper, 9)
        pytest.fail("helper process survived")
    assert any("left helper processes running" in text for _level, text in logger.entries)


# -- ninth review round ------------------------------------------------------

async def test_id_pool_mismatch_records_and_publishes_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    pool(monkeypatch, "4660")
    chip = EfuseChip(block_image(INFUSE_ID, layout_for("esp32s3")))
    stage, _runner = efuse_stage(chip, provisioning_source="id_pool")
    context = StageContext("NEW-DUT")
    assert (await stage.run(Logger(), context)).outcome == "failed"
    assert context.get_output_value("provisioning.infuse_id") is None and "infuse_id" not in context.reserved_values


def test_blhost_precheck_covers_page_padding() -> None:
    from embeint_htf_station.programming.backends.nxp import BlhostBackend

    programmer = ProgrammerSettings(name="nxp", kind="serial", backend="blhost", port="/dev/ttyACM0",
                                    target_device="lpc55s69")
    backend = BlhostBackend(programmer, FakeRunner())
    with pytest.raises(ProgrammingError, match="overlapping protected region pfr"):
        backend.check_written_regions([MemoryRegion(0x1010, 0x1018)], [MemoryRegion(0x1000, 0x1004, "pfr")],
                                      EraseMode.NONE)


def test_legacy_nrfutil_helpers_build_commands_without_validating() -> None:
    from embeint_htf_station.stages.nrfutil import _describe_programmer, _nrfutil_device_command

    simulated = ProgrammerSettings(name="p", kind="simulated", serial_number=5, target_device="stm32l476rg")
    assert _describe_programmer(simulated) == "using programmer p, kind=simulated, serial=5, target=stm32l476rg"
    assert _nrfutil_device_command(("reset",), simulated) == ("nrfutil", "device", "reset", "--serial-number", "5")


# -- tenth review round ------------------------------------------------------

async def test_slow_log_sink_never_truncates_successful_output() -> None:
    import sys

    from embeint_htf_station.programming.runner import run_command

    class SlowLogger(Logger):
        async def log(self, level: str, message: str) -> None:
            await asyncio.sleep(0.01)  # e.g. an MQTT flush per line
            await super().log(level, message)

    script = "import json; print(json.dumps({'values': list(range(300))}, indent=1))"
    output = await run_command((sys.executable, "-c", script), SlowLogger())
    assert json.loads(output.stdout)["values"] == list(range(300))


async def test_legacy_nrfutil_helpers_keep_raising_nrfutil_error() -> None:
    import sys

    from embeint_htf_station.stages.nrfutil import NrfutilError, _required_value, _resolve_programmer, _run_command

    with pytest.raises(NrfutilError, match="exited with status 3"):
        await _run_command((sys.executable, "-c", "raise SystemExit(3)"), Logger())
    with pytest.raises(NrfutilError, match="requires firmware_id"):
        _required_value(" ", "firmware_id")
    settings = StageSettings(name="s", programmer="st")
    with pytest.raises(NrfutilError, match="unsupported programmer kind for nrfutil: stlink"):
        _resolve_programmer(settings, {"st": ProgrammerSettings(name="st", kind="stlink")})
    with pytest.raises(NrfutilError, match="unknown programmer"):
        _resolve_programmer(settings, {})


# -- eleventh review round ---------------------------------------------------

async def test_espefuse_reads_and_burns_end_with_a_reset_into_firmware() -> None:
    chip = EfuseChip()
    runner = FakeRunner(respond=chip)
    stage = HardwareIdStage(StageSettings(name="Read MAC", kind="hardware_id", programmer="esp"), {"esp": ESP_S3},
                            runner)
    assert (await stage.run(Logger(), StageContext("DUT"))).outcome == "passed"
    assert runner.commands[-1][-3:] == ("--after", "hard-reset", "read-mac") and chip.resets == 1

    burn_stage, burn_runner = efuse_stage(chip)
    assert (await burn_stage.run(Logger(), context_with_hardware_id())).outcome == "passed"
    assert burn_runner.commands[-1][-1] == "read-mac" and chip.resets == 2


@pytest.mark.parametrize("serial", ["ABC 123", "X; flash erase_sector 0 0 last", "[exit]", "$x"])
def test_openocd_rejects_serials_tcl_would_interpret(serial: str) -> None:
    with pytest.raises(ProgrammingError, match="characters OpenOCD's Tcl would interpret"):
        OpenOcdBackend(OPENOCD.model_copy(update={"serial_number": serial}), FakeRunner())


def test_legacy_program_command_raises_nrfutil_error_for_conflicting_erase() -> None:
    from embeint_htf_station.stages.nrfutil import NrfutilError, _nrfutil_program_command

    settings = StageSettings(name="f", erase_mode="all", chip_erase_mode="ERASE_RANGES_TOUCHED_BY_FIRMWARE")
    with pytest.raises(NrfutilError):
        _nrfutil_program_command(Path("/fw/app.hex"), settings, None)


# -- twelfth review round ----------------------------------------------------

async def test_failed_efuse_stage_still_restarts_the_chip() -> None:
    chip = EfuseChip(block_image(0x1234, layout_for("esp32s3")))  # different ID burned: the stage fails
    stage, runner = efuse_stage(chip)
    assert (await stage.run(Logger(), context_with_hardware_id())).outcome == "failed"
    assert chip.resets == 1 and runner.commands[-1][-1] == "read-mac"


async def test_esptool_memory_read_leaves_the_chip_running() -> None:
    from embeint_htf_station.programming.backends.espressif import EsptoolBackend

    runner = FakeRunner()
    await EsptoolBackend(ESP_S3, runner).read_memory(0x10000, 8, Logger())
    assert runner.commands[0][runner.commands[0].index("--after") + 1] == "hard-reset"


def test_classic_esp32_three_quarter_coding_reports_the_coding_scheme() -> None:
    text = summary(bytes(24), block_name="BLOCK3", coding="3/4 (BLK1-3 len=192 bits)",
                   mac_status="(CRC 0x0d OK)").stdout
    with pytest.raises(ProgrammingError, match="requires eFuse coding scheme NONE, found 3/4"):
        parse_summary(text, layout_for("esp32"))


async def test_efuse_accepts_the_same_integer_forms_as_uicr_provisioning(monkeypatch: pytest.MonkeyPatch) -> None:
    pool(monkeypatch, f"0o{INFUSE_ID:o}")
    chip = EfuseChip()
    stage, _runner = efuse_stage(chip, provisioning_source="id_pool")
    assert (await stage.run(Logger(), StageContext("DUT"))).outcome == "passed"
    assert chip.burned == [block_image(INFUSE_ID, layout_for("esp32s3"))]


async def test_unusable_pool_value_names_the_claimed_reservation(monkeypatch: pytest.MonkeyPatch) -> None:
    pool(monkeypatch, "0")
    stage, _runner = efuse_stage(EfuseChip(), provisioning_source="id_pool")
    logger = Logger()
    context = StageContext("DUT")
    assert (await stage.run(logger, context)).outcome == "failed"
    assert "reservation 6f0d1c2e-0000-4000-8000-000000000001 for DUT ID DUT" in logger.entries[-1][1]
    # ...and stays traceable in the run's outputs, not only in the log
    assert context.get_output_value("efuse.claimed_reservation") == "6f0d1c2e-0000-4000-8000-000000000001"


# -- thirteenth review round -------------------------------------------------

async def test_detached_helper_holding_the_pipes_keeps_a_successful_exit(tmp_path: Path) -> None:
    import os
    import sys
    import time

    from embeint_htf_station.programming.runner import run_command

    marker = tmp_path / "daemon.pid"
    # The daemon leaves the tool's process group (new session) but inherits its pipes.
    script = (
        "import subprocess, sys\n"
        "d = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'], start_new_session=True)\n"
        f"open({str(marker)!r}, 'w').write(str(d.pid))\n"
        "print('programmed', flush=True)\n"
    )
    logger = Logger()
    started = time.monotonic()
    try:
        output = await run_command((sys.executable, "-c", script), logger)
        assert output.stdout == "programmed" and time.monotonic() - started < 10
        assert any("detached process keeps its output open" in text for _level, text in logger.entries)
    finally:
        os.kill(int(marker.read_text()), 9)  # not ours to stop: it left the group


async def test_empty_group_is_never_signalled_again(monkeypatch: pytest.MonkeyPatch) -> None:
    import signal
    import sys

    from embeint_htf_station.programming import runner

    process = await asyncio.create_subprocess_exec(sys.executable, "-c", "pass", start_new_session=True)
    await process.wait()
    calls: list[tuple[int, int]] = []
    real_killpg = runner.os.killpg

    def killpg(pgid: int, sig: int) -> None:
        calls.append((pgid, sig))
        real_killpg(pgid, sig)

    monkeypatch.setattr(runner.os, "killpg", killpg)
    assert runner._group_alive(process) is False  # probe finds the group empty once
    await runner.terminate_process(process)
    runner._signal_group(process, signal.SIGTERM)
    assert calls == [(process.pid, 0)]


# -- fourteenth review round -------------------------------------------------

async def test_chatty_detached_helper_cannot_hold_a_finished_command(tmp_path: Path) -> None:
    import os
    import sys
    import time

    from embeint_htf_station.programming.runner import run_command

    marker = tmp_path / "daemon.pid"
    chatty = "import sys, time\nwhile True:\n    sys.stdout.write('log ' * 4096 + '\\n'); sys.stdout.flush(); time.sleep(0.01)"
    script = (
        "import subprocess, sys\n"
        f"d = subprocess.Popen([sys.executable, '-c', {chatty!r}], start_new_session=True)\n"
        f"open({str(marker)!r}, 'w').write(str(d.pid))\n"
    )
    logger = Logger()
    started = time.monotonic()
    try:
        await run_command((sys.executable, "-c", script), logger)
        assert time.monotonic() - started < 30
        assert any("detached process keeps its output open" in text for _level, text in logger.entries)
    finally:
        os.kill(int(marker.read_text()), 9)


async def test_terminate_falls_back_when_the_group_cannot_be_signalled(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import time

    from embeint_htf_station.programming import runner

    process = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)",
                                                   start_new_session=True)
    monkeypatch.setattr(runner, "_group_alive", lambda _process: False)  # e.g. a root-owned sudo wrapper
    started = time.monotonic()
    await runner.terminate_process(process)
    assert process.returncode is not None and time.monotonic() - started < 6


async def test_openocd_without_reset_after_leaves_the_new_image_halted() -> None:
    runner = FakeRunner()
    await OpenOcdBackend(OPENOCD, runner).program(ProgramRequest(Path("/fw/app.hex"), verify=False), Logger())
    tcl = runner.commands[0][len(PREFIX):]
    assert "resume" not in tcl and "reset run" not in tcl and tcl[-1] == "shutdown"


# -- fifteenth review round --------------------------------------------------

@pytest.mark.skipif(shutil.which("tclsh") is None, reason="tclsh not installed")
@pytest.mark.parametrize(("state", "resumed"), [("running", True), ("halted", False)])
def test_openocd_read_resumes_only_a_running_core(tmp_path: Path, state: str, resumed: bool) -> None:
    command = OpenOcdBackend(OPENOCD, FakeRunner()).command(
        "set htf_state [[target current] curstate]", "halt", "dump_image {/tmp/x.bin} 0x0 4",
        "if {$htf_state eq {running}} {resume}",
    )
    tcl = [command[i + 1] for i, item in enumerate(command) if item == "-c"]
    steps = tcl[tcl.index("init") + 1:-1]  # after init, before shutdown
    script = (
        f"proc target {{args}} {{ return cpu }}\nproc cpu {{args}} {{ return {state} }}\n"
        "proc halt {} { puts halt }\nproc dump_image {args} { puts dump }\nproc resume {} { puts resume }\n"
        + "\n".join(steps)
    )
    result = subprocess.run(["tclsh"], input=script, capture_output=True, text=True, check=True, timeout=10)
    assert result.stdout.split() == (["halt", "dump", "resume"] if resumed else ["halt", "dump"])


async def test_openocd_read_memory_uses_the_state_preserving_script(tmp_path: Path) -> None:
    def respond(command: tuple[str, ...]):
        dump = next((item for item in command if item.startswith("dump_image")), None)
        if dump:
            Path(dump.split("{")[1].split("}")[0]).write_bytes(b"\x01\x02\x03\x04")
        return None

    runner = FakeRunner(respond=respond)
    assert await OpenOcdBackend(OPENOCD, runner).read_memory(0x1000, 4, Logger()) == b"\x01\x02\x03\x04"
    assert "if {$htf_state eq {running}} {resume}" in runner.commands[0]
    assert "resume" not in runner.commands[0]


async def test_failed_factory_mac_read_still_restarts_the_chip() -> None:
    from embeint_htf_station.programming.backends.espressif import EsptoolBackend

    chip = EfuseChip(mac_status="(CRC 0x00 has an error)")
    runner = FakeRunner(respond=chip)
    with pytest.raises(ProgrammingError, match="valid factory MAC"):
        await EsptoolBackend(ESP_S3, runner).read_identity(Logger())
    assert chip.resets == 1


async def test_blhost_non_list_property_response_is_a_programming_error() -> None:
    from embeint_htf_station.programming.backends.nxp import BlhostBackend
    from tests.programming_fakes import blhost_json

    programmer = ProgrammerSettings(name="nxp", kind="serial", backend="blhost", port="/dev/ttyACM0",
                                    target_device="lpc55s69")

    def respond(command: tuple[str, ...]):
        output = blhost_json(command[4])
        return CommandOutput(output.stdout.replace('"response": []', '"response": {"value": 512}'))

    with pytest.raises(ProgrammingError, match="valid flash sector size"):
        await BlhostBackend(programmer, FakeRunner(respond=respond)).sector_size(Logger())


# -- sixteenth review round --------------------------------------------------

async def test_unstoppable_tool_never_replaces_the_callers_error(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys

    from embeint_htf_station.programming import runner

    process = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)",
                                                   start_new_session=True)
    monkeypatch.setattr(runner, "_group_alive", lambda _process: False)

    def refuse() -> None:
        raise PermissionError(1, "Operation not permitted")  # e.g. a root-owned tool

    monkeypatch.setattr(process, "terminate", refuse)
    monkeypatch.setattr(process, "kill", refuse)
    await runner.terminate_process(process)  # returns instead of raising
    process.send_signal(9)
    await process.wait()


async def test_cancelled_identity_read_starts_no_further_tools() -> None:
    from embeint_htf_station.programming.backends.espressif import EsptoolBackend

    started = asyncio.Event()

    async def hang(args, _logger):
        if "summary" in args:
            started.set()
            await asyncio.sleep(60)
        return None

    calls: list[tuple[str, ...]] = []

    async def runner_(args, logger):
        calls.append(tuple(args))
        return await hang(args, logger)

    task = asyncio.create_task(EsptoolBackend(ESP_S3, runner_).read_identity(Logger()))
    await started.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert [call[-1] for call in calls] == ["MAC"]  # only the espefuse summary; no restart after abort


@pytest.mark.parametrize("kind", ["stlink", "serial", "cmsis-dap", "usb"])
def test_validation_reset_rejects_other_backends_probe_kinds(kind: str) -> None:
    from embeint_htf_station.stages.infuse_validation import InfuseValidationError, _nrfutil_reset_command

    settings = StageSettings(name="validate", kind="infuse_validation_rtt", programmer="p")
    with pytest.raises(InfuseValidationError, match="resets with nrfutil"):
        _nrfutil_reset_command(settings, {"p": ProgrammerSettings(name="p", kind=kind, serial_number="066D")})


def test_recorded_only_regions_name_the_real_cause(tmp_path: Path) -> None:
    from embeint_htf_station.programming.backends.nordic import NrfutilBackend

    image = tmp_path / "dfu.zip"
    with zipfile.ZipFile(image, "w") as archive:
        archive.writestr("app.bin", b"\x00")
    request = ProgramRequest(image, EraseMode.TOUCHED_RANGES, recorded_regions=(MemoryRegion(0x10001000, 0x10001008),))
    with pytest.raises(ProgrammingError, match="ranges written earlier in this run are protected"):
        NrfutilBackend(ProgrammerSettings(name="j", kind="jlink"))._check_program_request(request)


def test_register_backend_errors_are_programming_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    from embeint_htf_station.programming import registry

    monkeypatch.setattr(registry, "_REGISTERED", {})
    with pytest.raises(ProgrammingError):
        registry.register_backend("nrfutil", lambda p, r: None)  # type: ignore[arg-type,return-value]
    registry.register_backend("mytool", lambda p, r: None)  # type: ignore[arg-type,return-value]
    with pytest.raises(ProgrammingError, match="conflict with registered backends: 'mytool'"):
        registry.available_backends({"mytool": lambda p, r: None})  # type: ignore[dict-item]


# -- seventeenth review round ------------------------------------------------

async def test_terminate_is_bounded_even_if_sigkill_cannot_end_the_tool(monkeypatch: pytest.MonkeyPatch) -> None:
    import sys
    import time

    from embeint_htf_station.programming import runner

    process = await asyncio.create_subprocess_exec(sys.executable, "-c", "import time; time.sleep(60)",
                                                   start_new_session=True)
    monkeypatch.setattr(runner, "TERMINATE_GRACE_SECONDS", 0.2)
    monkeypatch.setattr(runner, "_signal_group", lambda *_args: None)  # signals have no effect (stuck in I/O)
    started = time.monotonic()
    await runner.terminate_process(process)
    assert time.monotonic() - started < 2
    process.kill()
    await process.wait()


async def test_reader_cancelled_by_the_log_sink_is_a_programming_error() -> None:
    import sys

    from embeint_htf_station.programming.runner import run_command

    class ClosingLogger(Logger):
        async def log(self, level: str, message: str) -> None:
            if message.startswith("running:"):
                return
            raise asyncio.CancelledError  # the log sink's own task was shut down

    with pytest.raises(ProgrammingError, match="output was cancelled"):
        await run_command((sys.executable, "-c", "print('hello', flush=True); import time; time.sleep(5)"), ClosingLogger())


# -- eighteenth review round -------------------------------------------------

def test_elf_with_zeroed_load_addresses_uses_virtual_addresses(tmp_path: Path) -> None:
    from embeint_htf_station.programming.image import load_segments

    elf = tmp_path / "zero-paddr.elf"
    elf.write_bytes(elf32([(1, 0, b"\x01" * 8, 0x08000000), (1, 0, b"\x02" * 4, 0x08001000)]))
    assert [(s.address, len(s.data)) for s in load_segments(elf, None)] == [(0x08000000, 8), (0x08001000, 4)]


async def test_jlink_hardware_id_runs_through_the_bounded_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    from embeint_htf_station.stages import hardware_id
    from embeint_htf_station.stages.hardware_id import HardwareIdTarget

    seen: dict[str, object] = {}

    async def fake_run_with_timeout(runner, args, logger, timeout):
        seen.update(runner=runner, args=args, timeout=timeout)
        return CommandOutput("J-Link>mem32 0x00FFC304,2\n00FFC304 = 44332211 88776655")

    monkeypatch.setattr(hardware_id, "run_with_timeout", fake_run_with_timeout)
    programmer = ProgrammerSettings(name="j", kind="jlink", target_device="nrf54l15_m33", serial_number=7,
                                    timeout_seconds=30, transport="jtag", speed_khz=1000)
    value = await hardware_id._read_hardware_id(programmer, HardwareIdTarget(0x00FFC304, 2), Logger())
    assert value == "8877665544332211" and seen["timeout"] == 30 and seen["runner"] is hardware_id.run_command
    args = seen["args"]
    assert args[args.index("-if") + 1] == "JTAG" and args[args.index("-speed") + 1] == "1000"
    assert not Path(args[args.index("-CommanderScript") + 1]).exists()  # script removed afterwards


async def test_short_verify_read_is_a_programming_error() -> None:
    from embeint_htf_station.programming.backends.base import CliBackend
    from embeint_htf_station.programming.image import Segment
    from embeint_htf_station.programming.interface import Capabilities, Operation

    class Short(CliBackend):
        name = "short"
        capabilities = Capabilities(backend="short", vendor="x", tool="x", probe_kinds=frozenset({"jlink"}),
                                    operations=frozenset({Operation.READ_MEMORY}), program_erase_modes=frozenset(),
                                    standalone_erase_modes=frozenset(), image_suffixes=frozenset(), families=())

        async def read_memory(self, address: int, length: int, logger) -> bytes:  # noqa: ANN001
            return b"\x01"

    with pytest.raises(ProgrammingError, match="verify read 1 bytes"):
        await Short(ProgrammerSettings(name="p", kind="jlink"), FakeRunner())._verify_by_readback(
            (Segment(0, b"\x01\x02"),), Logger())


# -- nineteenth review round -------------------------------------------------

def test_validation_reset_refuses_non_nordic_targets_on_legacy_jlink() -> None:
    from embeint_htf_station.stages.infuse_validation import InfuseValidationError, _nrfutil_reset_command

    settings = StageSettings(name="validate", kind="infuse_validation_rtt", programmer="j")
    stm32 = ProgrammerSettings(name="j", kind="jlink", target_device="stm32l476rg", serial_number=7)
    with pytest.raises(InfuseValidationError, match="for target_device stm32l476rg"):
        _nrfutil_reset_command(settings, {"j": stm32})


def test_intel_hex_tolerates_a_trailing_sub_byte() -> None:
    from embeint_htf_station.programming.image import parse_intel_hex

    text = "\n".join([data_record(0, b"\x01"), ":00000001FF", "\x1a"])
    assert [(s.address, s.data) for s in parse_intel_hex(text)] == [(0, b"\x01")]


async def test_jlink_hardware_id_uses_the_stage_runner() -> None:
    runner = FakeRunner(respond=lambda _command: CommandOutput("00FFC304 = 44332211 88776655"))
    stage = HardwareIdStage(StageSettings(name="uid", kind="hardware_id", programmer="j"),
                            {"j": ProgrammerSettings(name="j", kind="jlink", target_device="nrf54l15_m33")}, runner)
    context = StageContext("DUT")
    assert (await stage.run(Logger(), context)).outcome == "passed"
    assert runner.commands[0][0] == "JLinkExe" and context.get_output_value("hardware_id") == "8877665544332211"


async def test_ctrl_ap_protection_error_names_the_nordic_setting() -> None:
    from embeint_htf_station.programming.backends.nordic import NrfutilBackend

    request = ProgramRequest(Path("/fw/app.hex"), EraseMode.ALL, vendor_erase_mode="ERASE_CTRL_AP",
                             protected_regions=(MemoryRegion(0x10001000, 0x10001008, "id"),))
    with pytest.raises(ProgrammingError, match="chip_erase_mode ERASE_CTRL_AP would erase protected regions"):
        await NrfutilBackend(ProgrammerSettings(name="j", kind="jlink"), FakeRunner()).program(request, Logger())


# -- twentieth review round --------------------------------------------------

def test_rtt_capture_uses_the_programmers_interface_and_speed() -> None:
    from embeint_htf_station.stages.infuse_validation import JLinkRttClientTransport

    programmer = ProgrammerSettings(name="j", kind="jlink", target_device="nrf54l15_m33", transport="jtag",
                                    speed_khz=1000)
    transport = JLinkRttClientTransport(
        StageSettings(name="v", kind="infuse_validation_rtt", programmer="j"), {"j": programmer})
    command = transport.jlink_command()
    assert command[command.index("-if") + 1] == "JTAG" and command[command.index("-speed") + 1] == "1000"


def test_connect_under_reset_is_rejected_where_it_is_not_implemented() -> None:
    from embeint_htf_station.programming.backends.stm32 import Stm32CubeProgrammerBackend

    with pytest.raises(ProgrammingError, match="does not implement connect_under_reset"):
        OpenOcdBackend(OPENOCD.model_copy(update={"connect_under_reset": True}), FakeRunner())
    Stm32CubeProgrammerBackend(ProgrammerSettings(name="st", kind="stlink", backend="stm32cubeprogrammer",
                                                  serial_number="066D", target_device="stm32f407vg",
                                                  connect_under_reset=True), FakeRunner())


def test_bad_protected_region_names_its_index() -> None:
    from embeint_htf_station.config import ConfigError, parse_stage_settings_from_yaml_text

    text = """
stages:
  - name: flash
    kind: firmware_flash
    protected_regions:
      - {name: nvs, address: 0x9000, size: 0x6000}
      - {name: otp, address: zz, size: 16}
"""
    with pytest.raises(ConfigError, match=r"protected_regions\[2\]: address"):
        parse_stage_settings_from_yaml_text(text)


@pytest.mark.parametrize("script", ["target/at91sam3ax_8x.cfg", "custom/stm32f4x.cfg"])
async def test_openocd_unknown_write_semantics_require_explicit_erase(script: str) -> None:
    runner = FakeRunner()
    backend = OpenOcdBackend(OPENOCD.model_copy(update={"target_config": script}), runner)
    assert EraseMode.NONE not in backend.capabilities.program_erase_modes
    with pytest.raises(ProgrammingError, match="explicitly set erase_mode"):
        await backend.program(ProgramRequest(Path("app.hex")), Logger())
    assert not runner.commands
    await backend.program(ProgramRequest(Path("app.hex"), EraseMode.TOUCHED_RANGES), Logger())
    assert "flash write_image erase {app.hex} 0 ihex" in runner.commands[0]


@pytest.mark.skipif(shutil.which("tclsh") is None, reason="tclsh not installed")
@pytest.mark.parametrize(("banks", "allowed"), [
    ("{driver stm32f2x} {driver stm32f2x}", True),
    ("{driver stm32f2x} {driver at91sam3}", False),
    ("{driver unknown}", False),
    ("", False),
])
def test_openocd_no_erase_checks_loaded_drivers(banks: str, allowed: bool) -> None:
    script = (
        f"proc flash {{cmd}} {{return {{{banks}}}}}\n"
        f"puts [catch {{{_require_driver('stm32f2x')}}}]\n"
    )
    result = subprocess.run(["tclsh"], input=script, capture_output=True, text=True, check=True, timeout=10)
    assert result.stdout.strip() == ("0" if allowed else "1")


async def test_comment_cannot_bypass_recorded_range_check(tmp_path: Path) -> None:
    runner = FakeRunner()
    image = write_hex(tmp_path / "app.hex", ["# release", ela_record(0x800), data_record(0x1000, bytes(8))])
    request = ProgramRequest(image, recorded_regions=(MemoryRegion(0x08001000, 0x08001008, "id"),))
    with pytest.raises(ProgrammingError, match="must be checked before writing"):
        await OpenOcdBackend(OPENOCD, runner).program(request, Logger())
    assert not runner.commands


async def test_failed_verify_protects_the_attempted_write(tmp_path: Path) -> None:
    def verify_failed(command):
        raise ProgrammingError("write completed, verify failed")

    runner = FakeRunner(respond=verify_failed)
    context = StageContext("DUT")
    assert (await uicr_provisioning(tmp_path, runner).run(Logger(), context)).outcome == "failed"
    assert context.protected_regions == (("Provision:infuse_id", 0x00FF8000, 0x00FF8008),)
    runner.respond = None
    recover = McuRecoverStage(StageSettings(name="recover", programmer="j"),
                              {"j": ProgrammerSettings(name="j", kind="jlink")}, runner)
    assert (await recover.run(Logger(), context)).outcome == "failed"
    assert len(runner.commands) == 1 and "program" in runner.commands[0]


@pytest.mark.parametrize("change", ["mac", "block"])
async def test_device_changed_during_allocation_stops_burn(change: str) -> None:
    chip = EfuseChip()
    stage, runner = efuse_stage(chip)

    def allocate(*args):
        if change == "mac":
            chip.summary_args["mac"] = "24:0a:c4:44:55:66"
        else:
            chip.block = bytes(31) + b"\x01"
        return {"infuse_id": str(INFUSE_ID)}

    stage._resolve_infuse_values = allocate
    context = context_with_hardware_id()
    assert (await stage.run(Logger(), context)).outcome == "failed"
    assert context.get_output_value("efuse.status") is None
    assert not any("burn" in cmd for cmd in runner.commands)


async def test_correct_id_on_different_readback_mac_is_a_failure() -> None:
    class Swapped(EfuseChip):
        def __call__(self, command):
            if self.burned:
                self.summary_args["mac"] = "24:0a:c4:44:55:66"
            return super().__call__(command)

    chip = Swapped()
    stage, _ = efuse_stage(chip)
    context = context_with_hardware_id()
    logger = Logger()
    assert (await stage.run(logger, context)).outcome == "failed"
    assert "readback MAC" in logger.entries[-1][1]
    assert len(chip.burned) == 1 and context.get_output_value("efuse.status") is None


@pytest.mark.parametrize(("mac", "block", "allowed"), [
    (MAC, bytes(32), True),
    ("24:0a:c4:44:55:66", bytes(32), False),
    (MAC, bytes(31) + b"\x01", False),
    (MAC, b"\x01" + bytes(31), False),
])
def test_worker_rechecks_identity_and_slot_on_the_burn_connection(mac, block, allowed) -> None:
    from embeint_htf_station.programming.backends.efuse_worker import transact

    writes = []

    class Connection:
        def summary(self, efuses_to_show, format, file):
            assert efuses_to_show == ["MAC", "BLOCK_USR_DATA"] and format == "json"
            file.write(summary(block, mac=mac).stdout)

        def burn_block_data(self, blocks, files):
            writes.append((blocks, files[0].read()))

    if allowed:
        transact(Connection(), "esp32s3", "240ac4112233", INFUSE_ID)
        assert writes == [(["BLOCK_USR_DATA"], block_image(INFUSE_ID, layout_for("esp32s3")))]
    else:
        with pytest.raises(ProgrammingError):
            transact(Connection(), "esp32s3", "240ac4112233", INFUSE_ID)
        assert not writes


async def test_efuse_tool_output_is_private_even_on_failure() -> None:
    from embeint_htf_station.programming.backends.espressif import EsptoolBackend
    from embeint_htf_station.programming.backends.esp_efuse import EspEfuse
    from embeint_htf_station.programming.runner import CommandFailedError

    async def noisy(args, logger):
        if "read-mac" in args:
            return None
        await logger.log("info", '{"BLOCK1": "private-data"}')
        await logger.log("warning", "private-data")
        if "burn" in args:
            raise CommandFailedError("python", 11)
        if args[0] == "espefuse":
            assert args[-4:] == ("summary", "--format", "json", "MAC")
        return summary(bytes(32))

    logger = Logger()
    backend = EsptoolBackend(ESP_S3, noisy)
    assert await backend.read_identity(logger) == "240ac4112233"
    efuse = EspEfuse(backend)
    state = await efuse.read_state(logger)
    with pytest.raises(ProgrammingError, match="refusing to write"):
        await efuse.burn_infuse_id(INFUSE_ID, state.factory_mac)
    assert "private-data" not in str(logger.entries)


@pytest.mark.parametrize("kind", ["stlink", "jlink"])
def test_explicit_nrfutil_validation_reset_rejects_foreign_targets(kind: str) -> None:
    from embeint_htf_station.stages.infuse_validation import InfuseValidationError, _nrfutil_reset_command

    programmer = ProgrammerSettings(name="p", kind=kind, backend="nrfutil", target_device="stm32l476rg")
    with pytest.raises(InfuseValidationError, match="kind stlink|not a Nordic device"):
        _nrfutil_reset_command(StageSettings(name="validate", programmer="p"), {"p": programmer})
