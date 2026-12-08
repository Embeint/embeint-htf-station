"""ESP32 eFuse Infuse ID provisioning, OpenOCD backend and provisioned-range protection.

All tool interaction is simulated with injected runners. The eFuse summary
fixtures mirror ``espefuse`` 5.1 ``summary --format json`` output captured in
``--virt`` mode (no hardware); nothing here burns eFuse or touches a probe.
"""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from embeint_htf_station.config import ProgrammerSettings, ProtectedRegionSettings, Settings, StageSettings, UicrWriteSettings
from embeint_htf_station.programming import EraseMode, ProgramRequest, ProgrammingError, UnsupportedOperationError
from embeint_htf_station.programming.backends.esp_efuse import block_image, layout_for, parse_summary
from embeint_htf_station.programming.backends.openocd import OpenOcdBackend
from embeint_htf_station.programming.interface import CommandOutput
from embeint_htf_station.stages import infuse_efuse
from embeint_htf_station.stages.base import StageContext
from embeint_htf_station.stages.hardware_id import HardwareIdStage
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

    def __call__(self, command: tuple[str, ...]) -> CommandOutput | None:
        if "burn-block-data" in command:
            data = Path(command[-1]).read_bytes()
            self.burned.append(data)
            self.block = bytes(a | b for a, b in zip(self.block, data))
            if self.corrupt_readback:
                self.block = bytes(32)
            return CommandOutput("BURN BLOCK3  - OK (write block == read block)")
        if "summary" in command:
            return summary(self.block, **self.summary_args)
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
    burn = next(command for command in runner.commands if "burn-block-data" in command)
    assert burn[:-1] == ("espefuse", "--chip", "esp32s3", "--port", "/dev/ttyACM0", "--baud", "460800",
                         "--before", "default-reset", "--do-not-confirm", "burn-block-data", "BLOCK_USR_DATA")
    assert chip.burned == [block_image(INFUSE_ID, layout_for("esp32s3"))]
    assert [command[-3:] for command in runner.commands if "summary" in command] == [
        ("summary", "--format", "json")] * 2  # before and after the burn
    assert context.get_output_value("provisioning.infuse_id") == f"0x{INFUSE_ID:016X}"
    assert context.get_output_value("efuse.infuse_id") == "burned"


async def test_already_provisioned_chip_passes_without_burning() -> None:
    chip = EfuseChip(block_image(INFUSE_ID, layout_for("esp32s3")))
    stage, runner = efuse_stage(chip)
    context = context_with_hardware_id()
    assert (await stage.run(Logger(), context)).outcome == "passed"
    assert chip.burned == [] and not any("burn-block-data" in command for command in runner.commands)
    assert context.get_output_value("efuse.infuse_id") == "already_provisioned"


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
    assert next(c for c in runner.commands if "burn-block-data" in c)[-2] == "BLOCK3"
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


async def test_efuse_stage_can_allocate_from_id_pool(monkeypatch: pytest.MonkeyPatch) -> None:
    class Reservation:
        values = {"infuse_id": str(INFUSE_ID)}

    calls = []
    monkeypatch.setattr(infuse_efuse, "allocate_variables", lambda *args: calls.append(args) or Reservation())
    monkeypatch.setattr(infuse_efuse, "store_reservation", lambda *args: None)
    chip = EfuseChip()
    stage, _runner = efuse_stage(chip, provisioning_source="id_pool")
    assert (await stage.run(Logger(), StageContext("DUT"))).outcome == "passed"
    assert calls[0][2] == ("infuse_id",)
    assert chip.burned == [block_image(INFUSE_ID, layout_for("esp32s3"))]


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
    (EraseMode.NONE, ("flash write_image {/fw/app.hex} 0 ihex",)),
    (EraseMode.TOUCHED_RANGES, ("flash write_image erase {/fw/app.hex} 0 ihex",)),
    (EraseMode.ALL, ("for {set i 0} {$i < [llength [flash list]]} {incr i} {flash erase_sector $i 0 last}",
                     "flash write_image {/fw/app.hex} 0 ihex")),
])
async def test_openocd_program_never_uses_erasing_program_helper(erase, steps) -> None:
    runner = FakeRunner()
    await OpenOcdBackend(OPENOCD, runner).program(ProgramRequest(Path("/fw/app.hex"), erase), Logger())
    tcl = runner.commands[0][len(PREFIX):]
    assert runner.commands[0][:len(PREFIX)] == PREFIX
    assert tcl == tuple(item for step in ("reset init", *steps, "verify_image {/fw/app.hex} 0 ihex", "reset halt",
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
    assert command[:9] == ("openocd", "-f", "interface/jlink.cfg", "-c", "adapter serial 801001234",
                           "-c", "transport select swd", "-c", "adapter speed 2000")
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
    assert "flash erase_sector $i 0 last" in runner.commands[0][-3]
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
