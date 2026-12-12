"""Command/response simulations for programming backends.

Every test injects a fake runner. Assertions cover the exact commands each
backend would issue and, crucially, that no destructive command is issued when
a request must be rejected. None of this is hardware validation.
"""
from __future__ import annotations

from pathlib import Path

import pytest

from embeint_htf_station.config import ProgrammerSettings
from embeint_htf_station.programming import (
    EraseMode,
    EraseRequiredError,
    MemoryRegion,
    Operation,
    ProgramRequest,
    ProgrammingError,
    UnsupportedOperationError,
    builtin_capabilities,
    create_backend,
    register_backend,
)
from embeint_htf_station.programming.backends.espressif import EsptoolBackend
from embeint_htf_station.programming.backends.nordic import NrfutilBackend
from embeint_htf_station.programming.backends.nxp import BlhostBackend
from embeint_htf_station.programming.backends.stm32 import Stm32CubeProgrammerBackend
from embeint_htf_station.programming import registry
from tests.programming_fakes import FakeRunner, Logger, blhost_json, data_record, ela_record, failing, write_hex

STLINK = ProgrammerSettings(name="st", kind="stlink", backend="stm32cubeprogrammer", serial_number="066DFF",
                            target_device="stm32l476rg")
ESP = ProgrammerSettings(name="esp", kind="serial", backend="esptool", port="/dev/ttyUSB0", target_device="esp32-s3")
NXP_UART = ProgrammerSettings(name="nxp", kind="serial", backend="blhost", port="/dev/ttyACM0", baud_rate=115200,
                              target_device="lpc55s69")
NXP_USB = ProgrammerSettings(name="nxp", kind="usb", backend="blhost", usb_id="0x1fc9:0x0021", target_device="mcxn947")


@pytest.fixture
def app_hex(tmp_path: Path) -> Path:
    # Two segments: 0x00010000 (16 bytes) and 0x00010100 (4 bytes).
    return write_hex(tmp_path / "app.hex", [
        ela_record(0x0001),
        data_record(0x0000, bytes(range(16))),
        data_record(0x0100, b"\xde\xad\xbe\xef"),
    ])


# -- registry and capabilities -------------------------------------------

def test_builtin_capabilities_cover_vendors_and_default_to_no_implicit_erase() -> None:
    capabilities = {item.backend: item for item in builtin_capabilities()}
    assert set(capabilities) == {"nrfutil", "stm32cubeprogrammer", "esptool", "blhost", "openocd"}
    assert EraseMode.NONE in capabilities["openocd"].program_erase_modes
    # esptool is the only backend that cannot program without erasing.
    assert EraseMode.NONE not in capabilities["esptool"].program_erase_modes
    for name in ("nrfutil", "stm32cubeprogrammer", "blhost"):
        assert EraseMode.NONE in capabilities[name].program_erase_modes
    assert Operation.RECOVER not in capabilities["esptool"].operations
    assert Operation.RECOVER not in capabilities["blhost"].operations
    assert Operation.READ_MEMORY not in capabilities["nrfutil"].operations


def test_legacy_jlink_programmer_and_default_selection_use_nrfutil() -> None:
    assert create_backend(None).name == "nrfutil"
    assert create_backend(ProgrammerSettings(name="j", kind="jlink")).name == "nrfutil"


@pytest.mark.parametrize("target", ["stm32l476rg", "esp32s3", "lpc55s69", "mcxn947"])
def test_legacy_jlink_programmer_with_foreign_target_requires_explicit_backend(target: str) -> None:
    with pytest.raises(ProgrammingError, match="set programmer backend explicitly"):
        create_backend(ProgrammerSettings(name="j", kind="jlink", target_device=target))


def test_non_jlink_kind_is_never_inferred_and_unknown_backend_lists_available() -> None:
    with pytest.raises(ProgrammingError, match="set programmer backend"):
        create_backend(ProgrammerSettings(name="s", kind="stlink", target_device="stm32f401re"))
    with pytest.raises(ProgrammingError, match="available: blhost, esptool, nrfutil, openocd, stm32cubeprogrammer"):
        create_backend(ProgrammerSettings(name="s", kind="stlink", backend="pyocd"))


def test_backend_rejects_mismatched_probe_kind() -> None:
    with pytest.raises(ProgrammingError, match="does not support programmer kind jlink; expected: stlink"):
        create_backend(STLINK.model_copy(update={"kind": "jlink"}))


def test_custom_backend_registration_and_station_supplied_factories(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(registry, "_REGISTERED", {})

    class PyOcdBackend(NrfutilBackend):
        name = "pyocd"

    register_backend("pyocd", lambda programmer, runner: PyOcdBackend(programmer, runner))
    programmer = ProgrammerSettings(name="p", kind="jlink", backend="pyocd")
    assert create_backend(programmer).name == "pyocd"
    assert create_backend(programmer.model_copy(update={"backend": "other"}),
                          backends={"other": lambda p, r: PyOcdBackend(p, r)}).name == "pyocd"
    with pytest.raises(ValueError):
        register_backend("nrfutil", lambda p, r: PyOcdBackend(p, r))


# -- Nordic nrfutil ------------------------------------------------------

@pytest.mark.parametrize(("erase", "vendor", "expected"), [
    (EraseMode.NONE, None, "ERASE_NONE"),
    (EraseMode.TOUCHED_RANGES, None, "ERASE_RANGES_TOUCHED_BY_FIRMWARE"),
    (EraseMode.ALL, None, "ERASE_ALL"),
    (EraseMode.ALL, "ERASE_CTRL_AP", "ERASE_CTRL_AP"),
])
async def test_nrfutil_program_maps_generic_erase_modes(erase, vendor, expected) -> None:
    runner = FakeRunner()
    backend = NrfutilBackend(ProgrammerSettings(name="j", kind="jlink", serial_number=1057791939), runner)
    await backend.program(ProgramRequest(Path("/fw/app.hex"), erase, vendor_erase_mode=vendor), Logger())
    assert runner.commands == [(
        "nrfutil", "device", "program", "--firmware", "/fw/app.hex",
        "--options", f"chip_erase_mode={expected},verify=VERIFY_READ", "--serial-number", "1057791939",
    )]


async def test_nrfutil_reset_after_and_verify_none_are_explicit_options() -> None:
    runner = FakeRunner()
    await NrfutilBackend(None, runner).program(
        ProgramRequest(Path("/fw/app.hex"), verify=False, reset_after=True), Logger(),
    )
    assert runner.commands[0][-1] == "chip_erase_mode=ERASE_NONE,verify=VERIFY_NONE,reset=RESET_DEFAULT"


async def test_nrfutil_standalone_erase_is_explicit_all_and_read_memory_is_unsupported() -> None:
    runner = FakeRunner()
    backend = NrfutilBackend(None, runner)
    await backend.erase(EraseMode.ALL, Logger())
    assert runner.commands == [("nrfutil", "device", "erase", "--all")]
    with pytest.raises(UnsupportedOperationError, match="touched_ranges"):
        await backend.erase(EraseMode.TOUCHED_RANGES, Logger())
    with pytest.raises(UnsupportedOperationError, match="read_memory"):
        await backend.read_memory(0, 4, Logger())


async def test_nrfutil_rejects_raw_binary_and_protected_overlap_before_running(app_hex: Path) -> None:
    runner = FakeRunner()
    backend = NrfutilBackend(None, runner)
    with pytest.raises(ProgrammingError, match="cannot program app.bin"):
        await backend.program(ProgramRequest(Path("/fw/app.bin"), load_address=0), Logger())
    uicr = MemoryRegion(0x00010100, 0x00010200, "uicr")
    with pytest.raises(ProgrammingError, match="overlapping protected region uicr"):
        await backend.program(ProgramRequest(app_hex, protected_regions=(uicr,)), Logger())
    with pytest.raises(ProgrammingError, match="erase protected regions"):
        await backend.program(ProgramRequest(app_hex, EraseMode.ALL, vendor_erase_mode="ERASE_CTRL_AP",
                                             protected_regions=(MemoryRegion(0x20000, 0x20010, "id"),)), Logger())
    with pytest.raises(ProgrammingError, match="set programmer flash_sector_size"):
        await backend.program(ProgramRequest(app_hex, EraseMode.TOUCHED_RANGES,
                                             protected_regions=(MemoryRegion(0x20000, 0x20010, "id"),)), Logger())
    assert runner.commands == []


async def test_nrfutil_touched_range_erase_checks_configured_page_size(app_hex: Path) -> None:
    runner = FakeRunner()
    backend = NrfutilBackend(ProgrammerSettings(name="j", kind="jlink", flash_sector_size=0x1000), runner)
    near = MemoryRegion(0x00010F00, 0x00011000, "settings")  # same 4 KiB page as the image
    with pytest.raises(ProgrammingError, match="would erase protected region settings"):
        await backend.program(ProgramRequest(app_hex, EraseMode.TOUCHED_RANGES, protected_regions=(near,)), Logger())
    far = MemoryRegion(0x00011000, 0x00011100, "settings")
    await backend.program(ProgramRequest(app_hex, EraseMode.TOUCHED_RANGES, protected_regions=(far,)), Logger())
    assert len(runner.commands) == 1


# -- STM32CubeProgrammer -------------------------------------------------

@pytest.mark.parametrize(("erase", "erase_args"), [
    (EraseMode.NONE, ("--skipErase",)),
    (EraseMode.TOUCHED_RANGES, ()),
    (EraseMode.ALL, ("-e", "all")),
])
async def test_stm32_program_commands(erase, erase_args) -> None:
    runner = FakeRunner()
    await Stm32CubeProgrammerBackend(STLINK, runner).program(ProgramRequest(Path("/fw/app.hex"), erase), Logger())
    assert runner.commands == [(
        "STM32_Programmer_CLI", "-c", "port=SWD", "sn=066DFF", *erase_args, "-w", "/fw/app.hex", "-v",
    )]


async def test_stm32_binary_requires_load_address_and_honours_connection_options(tmp_path: Path) -> None:
    image = tmp_path / "app.bin"
    image.write_bytes(b"\x00" * 8)
    runner = FakeRunner()
    programmer = STLINK.model_copy(update={"speed_khz": 1800, "connect_under_reset": True, "transport": "jtag",
                                           "executable": "/opt/st/bin/STM32_Programmer_CLI"})
    backend = Stm32CubeProgrammerBackend(programmer, runner)
    with pytest.raises(ProgrammingError, match="requires load_address"):
        await backend.program(ProgramRequest(image), Logger())
    await backend.program(ProgramRequest(image, load_address=0x08004000, verify=False, reset_after=True), Logger())
    assert runner.commands == [(
        "/opt/st/bin/STM32_Programmer_CLI", "-c", "port=JTAG", "sn=066DFF", "freq=1800", "mode=UR",
        "--skipErase", "-w", str(image), "0x08004000", "-rst",
    )]


@pytest.mark.parametrize(("update", "message"), [
    ({"serial_number": None}, "requires the ST-LINK serial_number"),
    ({"target_device": "nrf54l15"}, "requires target_device naming an STM32 MCU"),
    ({"target_device": "stm32mp157"}, "STM32MP MPUs are not supported"),
    ({"transport": "uart"}, "supports transport swd or jtag"),
])
def test_stm32_rejects_ambiguous_or_unsupported_selection(update, message) -> None:
    with pytest.raises(ProgrammingError, match=message):
        Stm32CubeProgrammerBackend(STLINK.model_copy(update=update), FakeRunner())


async def test_stm32_rejects_nordic_erase_option_and_runs_explicit_recover_reset_erase() -> None:
    runner = FakeRunner()
    backend = Stm32CubeProgrammerBackend(STLINK, runner)
    with pytest.raises(ProgrammingError, match="chip_erase_mode is a Nordic nrfutil setting"):
        await backend.program(ProgramRequest(Path("/fw/app.hex"), EraseMode.ALL, vendor_erase_mode="ERASE_ALL"),
                              Logger())
    assert runner.commands == []
    await backend.recover(Logger())
    await backend.reset(Logger())
    await backend.erase(EraseMode.ALL, Logger())
    prefix = ("STM32_Programmer_CLI", "-c", "port=SWD", "sn=066DFF")
    assert runner.commands == [(*prefix, "-rdu"), (*prefix, "-rst"), (*prefix, "-e", "all")]


async def test_stm32_read_memory_uploads_to_file() -> None:
    runner = FakeRunner(memory={0x1FFF7590: bytes(range(12))})
    data = await Stm32CubeProgrammerBackend(STLINK, runner).read_memory(0x1FFF7590, 12, Logger())
    assert data == bytes(range(12))
    assert runner.commands[0][4:7] == ("--upload", "0x1FFF7590", "12")


# -- esptool ---------------------------------------------------------------

async def test_esptool_rejects_no_erase_before_running_any_command(app_hex: Path) -> None:
    runner = FakeRunner()
    with pytest.raises(EraseRequiredError, match="set erase_mode: touched_ranges"):
        await EsptoolBackend(ESP, runner).program(ProgramRequest(app_hex), Logger())
    assert runner.commands == []


async def test_esptool_touched_range_programs_segments_and_verifies(app_hex: Path) -> None:
    written: dict[str, bytes] = {}

    def capture(command: tuple[str, ...]) -> None:
        if "write-flash" in command:
            written[command[-2]] = Path(command[-1]).read_bytes()

    runner = FakeRunner(respond=capture)
    await EsptoolBackend(ESP.model_copy(update={"baud_rate": 921600}), runner).program(
        ProgramRequest(app_hex, EraseMode.TOUCHED_RANGES, reset_after=True), Logger(),
    )
    write, verify = runner.commands
    base = ("esptool", "--chip", "esp32s3", "--port", "/dev/ttyUSB0", "--baud", "921600", "--before", "default-reset")
    assert write[:len(base)] == base
    assert write[len(base):len(base) + 9] == (
        "--after", "no-reset", "write-flash", "--flash-mode", "keep", "--flash-freq", "keep", "--flash-size", "keep",
    )
    assert "--erase-all" not in write
    # Both segments sit in the 4 KiB sector at 0x10000; esptool rejects two files
    # in one sector, so they are merged with the gap filled with erased 0xFF.
    assert write[-2] == "0x10000" and write[-3] == "keep"
    assert written == {"0x10000": bytes(range(16)) + b"\xff" * (0x100 - 16) + b"\xde\xad\xbe\xef"}
    assert verify[len(base):len(base) + 3] == ("--after", "hard-reset", "verify-flash")
    assert verify[-2:] == write[-2:]


async def test_esptool_binary_and_erase_all(tmp_path: Path) -> None:
    image = tmp_path / "merged.bin"
    image.write_bytes(b"\xe9" + b"\x00" * 15)
    runner = FakeRunner()
    await EsptoolBackend(ESP, runner).program(
        ProgramRequest(image, EraseMode.ALL, load_address=0, verify=False), Logger(),
    )
    assert runner.commands[0][-3:] == ("--erase-all", "0x0", str(image))
    assert "--after" in runner.commands[0] and runner.commands[0][runner.commands[0].index("--after") + 1] == "no-reset"


async def test_esptool_protected_region_uses_4k_sector_granularity(app_hex: Path) -> None:
    runner = FakeRunner()
    nvs = MemoryRegion(0x00010800, 0x00010900, "nvs")
    with pytest.raises(ProgrammingError, match="4096-byte sectors"):
        await EsptoolBackend(ESP, runner).program(
            ProgramRequest(app_hex, EraseMode.TOUCHED_RANGES, protected_regions=(nvs,)), Logger(),
        )
    assert runner.commands == []


@pytest.mark.parametrize(("update", "message"), [
    ({"port": None}, "requires programmer port"),
    ({"target_device": "esp8266"}, "target_device to be one of"),
    ({"target_device": None}, "target_device to be one of"),
])
def test_esptool_requires_explicit_port_and_supported_chip(update, message) -> None:
    with pytest.raises(ProgrammingError, match=message):
        EsptoolBackend(ESP.model_copy(update=update), FakeRunner())


async def test_esptool_reset_erase_read_and_unsupported_recover() -> None:
    runner = FakeRunner(memory={0x9000: b"\x01\x02\x03\x04"})
    backend = EsptoolBackend(ESP, runner)
    await backend.reset(Logger())
    await backend.erase(EraseMode.ALL, Logger())
    assert await backend.read_memory(0x9000, 4, Logger()) == b"\x01\x02\x03\x04"
    assert runner.commands[0][-3:] == ("--after", "hard-reset", "read-mac")
    assert runner.commands[1][-1] == "erase-flash"
    assert runner.commands[2][-4:-1] == ("read-flash", "0x9000", "4")
    with pytest.raises(UnsupportedOperationError, match="does not support recover"):
        await backend.recover(Logger())


# -- NXP blhost ------------------------------------------------------------

def _blhost_responder(sector_size: int = 0x200):
    def respond(command: tuple[str, ...]):
        verb = command[4]  # blhost <link> <link-arg> -j <verb>
        if verb == "get-property":
            return blhost_json(verb, [sector_size])
        return blhost_json(verb)
    return respond


# app_hex as one whole 512-byte LPC55 page: both segments, gap and tail padded with erased 0xFF
PAGE = (bytes(range(16)) + b"\xff" * (0x100 - 16) + b"\xde\xad\xbe\xef").ljust(0x200, b"\xff")


async def test_blhost_no_erase_writes_segments_and_verifies_by_readback(app_hex: Path) -> None:
    written: list[bytes] = []

    def respond(command: tuple[str, ...]):
        if command[4] == "write-memory":
            written.append(Path(command[-1]).read_bytes())
        return _blhost_responder()(command)

    runner = FakeRunner(respond=respond, memory={0x10000: PAGE})
    await BlhostBackend(NXP_UART, runner).program(ProgramRequest(app_hex), Logger())
    verbs = [command[4] for command in runner.commands]
    # both segments share one 512-byte flash page, which LPC55 programs once per erase
    assert verbs == ["write-memory", "read-memory"]
    assert runner.commands[0][:6] == ("blhost", "-p", "/dev/ttyACM0,115200", "-j", "write-memory", "0x00010000")
    assert written == [PAGE]
    assert not any("erase" in verb for verb in verbs)


async def test_blhost_keeps_segments_in_different_pages_separate(tmp_path: Path) -> None:
    # an unaligned segment is padded out to its whole page; pages in different places stay separate
    image = write_hex(tmp_path / "two-pages.hex", [data_record(0x0010, b"\x01" * 4), data_record(0x0400, b"\x02" * 4)])
    first = (b"\xff" * 0x10 + b"\x01" * 4).ljust(0x200, b"\xff")
    second = (b"\x02" * 4).ljust(0x200, b"\xff")
    runner = FakeRunner(respond=_blhost_responder(), memory={0x0: first, 0x400: second})
    await BlhostBackend(NXP_UART, runner).program(ProgramRequest(image), Logger())
    assert [command[4:7] for command in runner.commands if command[4] == "write-memory"][0][:2] == (
        "write-memory", "0x00000000")
    assert [command[5] for command in runner.commands if command[4] == "write-memory"] == ["0x00000000", "0x00000400"]
    mcx = BlhostBackend(NXP_USB, FakeRunner())
    assert (BlhostBackend(NXP_UART, FakeRunner()).page_size, mcx.page_size) == (512, 128)


async def test_blhost_touched_ranges_queries_sector_size_and_erases_aligned_regions(app_hex: Path) -> None:
    runner = FakeRunner(respond=_blhost_responder(0x200))
    await BlhostBackend(NXP_USB, runner).program(
        ProgramRequest(app_hex, EraseMode.TOUCHED_RANGES, verify=False, reset_after=True), Logger(),
    )
    assert [command[4:] for command in runner.commands[:2]] == [
        ("get-property", "5", "0"),
        ("flash-erase-region", "0x00010000", "512"),  # both segments lie in one 512-byte sector
    ]
    assert runner.commands[0][:4] == ("blhost", "-u", "0x1fc9:0x0021", "-j")
    assert runner.commands[-1][4:] == ("reset",)


async def test_blhost_configured_sector_size_and_erase_all(app_hex: Path) -> None:
    runner = FakeRunner(respond=_blhost_responder())
    backend = BlhostBackend(NXP_UART.model_copy(update={"flash_sector_size": 0x2000}), runner)
    await backend.program(ProgramRequest(app_hex, EraseMode.TOUCHED_RANGES, verify=False), Logger())
    assert runner.commands[0][4:] == ("flash-erase-region", "0x00010000", "8192")
    runner.commands.clear()
    await backend.program(ProgramRequest(app_hex, EraseMode.ALL, verify=False), Logger())
    assert runner.commands[0][4:] == ("flash-erase-all",)


async def test_blhost_protected_region_check_runs_before_erase(app_hex: Path) -> None:
    runner = FakeRunner(respond=_blhost_responder(0x8000))
    nearby = MemoryRegion(0x00014000, 0x00014100, "pfr")
    with pytest.raises(ProgrammingError, match="would erase protected region pfr"):
        await BlhostBackend(NXP_UART, runner).program(
            ProgramRequest(app_hex, EraseMode.TOUCHED_RANGES, protected_regions=(nearby,)), Logger(),
        )
    assert [command[4] for command in runner.commands] == ["get-property"]


async def test_blhost_reports_status_failure_and_verify_mismatch(app_hex: Path) -> None:
    def fail_write(command: tuple[str, ...]):
        return blhost_json("write-memory", status=10200) if "write-memory" in command else blhost_json("x")

    with pytest.raises(ProgrammingError, match="blhost write-memory failed: Error 10200"):
        await BlhostBackend(NXP_UART, FakeRunner(respond=fail_write)).program(ProgramRequest(app_hex), Logger())
    runner = FakeRunner(respond=_blhost_responder(), memory={0x10000: b"\x00" * 16 + PAGE[16:]})
    with pytest.raises(ProgrammingError, match="verify failed at 0x00010001: read 0x00, expected 0x01"):
        await BlhostBackend(NXP_UART, runner).program(ProgramRequest(app_hex), Logger())


@pytest.mark.parametrize(("update", "message"), [
    ({"port": None}, "kind serial requires port"),
    ({"usb_id": "0x1fc9:0x0021"}, "kind serial requires port and no usb_id"),
    ({"target_device": "mimxrt1062"}, "supported family"),
    ({"target_device": "mcxa153"}, "supported family"),
])
def test_blhost_requires_unambiguous_link_and_supported_family(update, message) -> None:
    with pytest.raises(ProgrammingError, match=message):
        BlhostBackend(NXP_UART.model_copy(update=update), FakeRunner())


async def test_blhost_process_failure_stops_before_later_writes(app_hex: Path) -> None:
    runner = FakeRunner(respond=failing("blhost exited with status 1"))
    with pytest.raises(ProgrammingError, match="status 1"):
        await BlhostBackend(NXP_UART, runner).program(ProgramRequest(app_hex, EraseMode.ALL), Logger())
    assert len(runner.commands) == 1
