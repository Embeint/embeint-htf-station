from __future__ import annotations

import asyncio
import os
import sys
import textwrap
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from embeint_htf_station.config import ProgrammerSettings, StageSettings
from embeint_htf_station.stages.base import StageContext
from embeint_htf_station.stages.infuse_validation import (
    InfuseValidationStage,
    JLinkRttClientTransport,
)


async def test_headless_transport_keeps_rtt_client_stdin_open():
    # Run the actual transport under /dev/null stdin, like a systemd service.
    # Stand-in tools avoid any dependency on SEGGER binaries or hardware.
    server = "import sys; print('J-Link>', flush=True); sys.stdin.readline()"
    client = ("import os,select,sys; "
              "ready=bool(select.select([sys.stdin],[],[],0.1)[0]); "
              "os.write(1,b'\\xff\\n' if ready else b'000001:BT:PASS:PASSED\\n')")
    driver = textwrap.dedent(f"""
        import asyncio,sys
        from embeint_htf_station.config import StageSettings
        from embeint_htf_station.stages.infuse_validation import JLinkRttClientTransport
        async def main():
            t=JLinkRttClientTransport(StageSettings(name='Validation',reset_before_capture=False),{{}})
            t.jlink_command=lambda:(sys.executable,'-c',{server!r})
            t.rtt_client_command=lambda:(sys.executable,'-c',{client!r})
            async with t:
                line=await asyncio.wait_for(t._client.stdout.readline(),2)
                print(line.hex())
        asyncio.run(main())
    """)
    child = await asyncio.create_subprocess_exec(
        sys.executable, "-c", driver, stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        stdout, stderr = await asyncio.wait_for(child.communicate(), 10)
    finally:
        if child.returncode is None:
            child.kill()
            await child.wait()
    assert child.returncode == 0, stderr.decode(errors="replace")
    assert stdout.decode().strip() == b"000001:BT:PASS:PASSED\n".hex()


def stream(data=b""):
    reader = asyncio.StreamReader()
    reader.feed_data(data)
    reader.feed_eof()
    return reader


class Logger:
    def __init__(self):
        self.entries = []

    async def log(self, level, message):
        self.entries.append((level, message))


@pytest.mark.parametrize("has_valid_test", [False, True])
async def test_custom_capture_survives_oversized_line_without_accepting_its_fake_pass(has_valid_test):
    # An actual subprocess reproduces the observed StreamReader limit failure.
    suffix = (b"000001:BT:PASS:DO NOT ACCEPT\n"
              + (b"000002:BT:PASS:PASSED\r\n" if has_valid_test else b"")
              + b"000003:SYS:SUCCESS:Complete with 1/1 passed\n")
    command = (sys.executable, "-c", f"import os; os.write(1, b'\\xff' * 100000 + {suffix!r})")
    stage = InfuseValidationStage(StageSettings(name="Validation", tests=("BT",), rtt_command=command), {})
    logger = Logger()

    result = await stage.run(logger, StageContext("DUT"))

    assert result.outcome == ("passed" if has_valid_test else "failed")
    assert any("discarded" in message for _, message in logger.entries)
    assert not any(message.startswith("000001:BT:PASS") for _, message in logger.entries)


async def test_rtt_capture_discards_oversized_line_and_preserves_utf8_and_eof():
    transport = JLinkRttClientTransport(StageSettings(name="Validation"), {})
    # Split a multi-byte character across read chunks, and preserve final EOF text.
    transport._client = SimpleNamespace(stdout=stream(
        b"x" * 100_000 + b"\n" + b"a" * 4095 + "é\r\nlast line".encode(),
    ))

    lines = [line async for line in transport.lines()]

    assert len(lines) == 3
    assert "discarded" in lines[0]
    assert lines[1:] == ["a" * 4095 + "é", "last line"]


def settings_and_programmers():
    return StageSettings(name="Validation", programmer="dut"), {
        "dut": ProgrammerSettings(name="dut", kind="jlink", serial_number="123",
                                   target_device="nrf9151_xxca"),
    }


def process(*, returncode=0):
    result = SimpleNamespace(stdout=stream(), stderr=stream(), returncode=returncode)
    result.wait = AsyncMock(return_value=returncode if returncode is not None else 0)
    result.terminate = Mock(side_effect=lambda: setattr(result, "returncode", -15))
    result.kill = Mock(side_effect=lambda: setattr(result, "returncode", -9))
    return result


@pytest.mark.parametrize("reset", [True, False])
async def test_reset_and_server_readiness_precede_rtt_client(monkeypatch, reset):
    import embeint_htf_station.stages.infuse_validation as module

    events = []

    async def spawn(*command, **kwargs):
        events.append(command[0])
        return process()

    async def ready(*args):
        events.append("server-ready")
        return ["J-Link>"]

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(module, "_wait_until_fd", ready)
    settings, programmers = settings_and_programmers()
    settings = settings.model_copy(update={"reset_before_capture": reset})
    async with JLinkRttClientTransport(settings, programmers):
        assert events == (["nrfutil"] if reset else []) + ["JLinkExe", "server-ready", "JLinkRTTClientExe"]


async def test_reset_failure_does_not_start_either_rtt_process(monkeypatch):
    spawn = AsyncMock(return_value=process(returncode=1))
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    settings, programmers = settings_and_programmers()
    with pytest.raises(RuntimeError, match="reset exited"):
        async with JLinkRttClientTransport(settings, programmers):
            pass
    assert [call.args[0] for call in spawn.call_args_list] == ["nrfutil"]


async def test_cancelled_server_start_closes_process_and_pty(monkeypatch):
    import embeint_htf_station.stages.infuse_validation as module

    entered = asyncio.Event()
    server = process(returncode=None)
    spawn = AsyncMock(return_value=server)
    slave_fds = []
    openpty = module.pty.openpty

    def capture_pty():
        master, slave = openpty()
        slave_fds.append(slave)
        return master, slave

    async def wait_until_cancelled(*args):
        entered.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(module, "_wait_until_fd", wait_until_cancelled)
    monkeypatch.setattr(module.pty, "openpty", capture_pty)
    settings, programmers = settings_and_programmers()
    settings = settings.model_copy(update={"reset_before_capture": False})
    transport = JLinkRttClientTransport(settings, programmers)
    task = asyncio.create_task(transport.__aenter__())
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    server.terminate.assert_called_once()
    assert transport._jlink_master_fd is None
    with pytest.raises(OSError):
        os.fstat(slave_fds[0])


async def test_server_spawn_failure_closes_both_pty_fds(monkeypatch):
    import embeint_htf_station.stages.infuse_validation as module

    fds = []
    openpty = module.pty.openpty

    def capture_pty():
        pair = openpty()
        fds.extend(pair)
        return pair

    async def spawn(*command, **kwargs):
        if command[0] == "JLinkExe":
            raise OSError("could not start JLinkExe")
        return process()

    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    monkeypatch.setattr(module.pty, "openpty", capture_pty)
    settings, programmers = settings_and_programmers()
    settings = settings.model_copy(update={"reset_before_capture": False})
    with pytest.raises(OSError, match="could not start"):
        await JLinkRttClientTransport(settings, programmers).__aenter__()
    assert len(fds) == 2
    for fd in fds:
        with pytest.raises(OSError):
            os.fstat(fd)
