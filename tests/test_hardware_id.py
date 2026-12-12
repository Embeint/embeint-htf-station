from __future__ import annotations

import asyncio
import os
import sys

import pytest

from embeint_htf_station.config import ProgrammerSettings, StageSettings
from embeint_htf_station.stages.hardware_id import HardwareIdError, _jlink_command, _parse_mem32_hardware_id, _target_for


def test_hardware_id_parses_jlink_mem32_output_as_little_endian_words() -> None:
    output = """
J-Link>mem32 0x00FFC304,2
00FFC304 = 44332211 88776655
"""

    assert _parse_mem32_hardware_id(output, 2) == "8877665544332211"


def test_hardware_id_uses_target_device_defaults() -> None:
    target = _target_for(
        ProgrammerSettings(name="jlink_1", kind="jlink", target_device="nrf54l15_m33"),
        StageSettings(name="Get Hardware ID", kind="hardware_id"),
    )

    assert target.address == 0x00FFC304
    assert target.words == 2


def test_hardware_id_requires_known_target_or_explicit_address() -> None:
    with pytest.raises(HardwareIdError, match="hardware_id_address"):
        _target_for(
            ProgrammerSettings(name="jlink_1", kind="jlink", target_device="unknown"),
            StageSettings(name="Get Hardware ID", kind="hardware_id"),
        )


def test_hardware_id_jlink_command_uses_programmer_target_and_serial(tmp_path) -> None:
    command = _jlink_command(
        ProgrammerSettings(
            name="jlink_1",
            kind="jlink",
            serial_number=823000667,
            target_device="nrf54l15_m33",
        ),
        tmp_path / "read.jlink",
    )

    assert command == (
        "JLinkExe",
        "-device",
        "nrf54l15_m33",
        "-if",
        "SWD",
        "-speed",
        "4000",
        "-autoconnect",
        "1",
        "-CommanderScript",
        str(tmp_path / "read.jlink"),
        "-USB",
        "823000667",
    )


@pytest.mark.parametrize("outcome", ["success", "error", "cancel"])
async def test_hardware_id_cleans_up_reader_and_script(tmp_path, monkeypatch, outcome):
    from embeint_htf_station.stages import StageContext
    from embeint_htf_station.stages import hardware_id

    script_path = tmp_path / "read.jlink"
    script_path.write_text("mem32 0x00FF0204,2\nq\n")
    pid_path = tmp_path / "pid"
    stand_in = tmp_path / "reader.py"
    stand_in.write_text(
        f"import os,time\nopen({str(pid_path)!r}, 'w').write(str(os.getpid()))\n"
        "print('00FF0204 = 44332211 88776655', flush=True)\n"
        + ("time.sleep(60)\n" if outcome == "cancel" else f"raise SystemExit({3 if outcome == 'error' else 0})\n")
    )
    monkeypatch.setattr(hardware_id, "_write_jlink_script", lambda _: script_path)
    monkeypatch.setattr(hardware_id, "_jlink_command", lambda *_: (sys.executable, str(stand_in)))
    ready = asyncio.Event()

    class Logger:
        async def log(self, level, message):
            if message.startswith("00FF0204 ="):
                ready.set()

    context = StageContext("DUT")
    stage = hardware_id.HardwareIdStage(
        StageSettings(name="Read", programmer="dut"),
        {"dut": ProgrammerSettings(name="dut", kind="jlink", target_device="nrf9151_xxca", serial_number="123")},
    )
    task = asyncio.create_task(stage.run(Logger(), context))
    try:
        async with asyncio.timeout(5):
            await ready.wait()
        if outcome == "cancel":
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(task, 0.05)
            assert context.get_output_value("hardware_id") is None
        else:
            result = await task
            assert result.outcome == ("passed" if outcome == "success" else "failed")
            assert context.get_output_value("hardware_id") == ("8877665544332211" if outcome == "success" else None)
        assert not script_path.exists()
        if os.name == "posix":
            with pytest.raises(ProcessLookupError):
                os.kill(int(pid_path.read_text()), 0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
