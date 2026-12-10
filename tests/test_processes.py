import asyncio
import json
import os
import signal
import sys

import pytest

from embeint_htf_station import processes


@pytest.mark.skipif(os.name != "posix", reason="POSIX process-group regression")
@pytest.mark.parametrize("failure", ["cancel", "repeated-cancel", "timeout", "logger", "oversized-line"])
async def test_abnormal_exit_stops_parent_and_stubborn_child(tmp_path, monkeypatch, failure):
    monkeypatch.setattr(processes, "_TERMINATE_TIMEOUT", 0.1)
    heartbeat, pids = tmp_path / "heartbeat", tmp_path / "pids"
    child_code = f"""
import os, signal, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
while True:
    with open({str(heartbeat)!r}, 'w') as output:
        output.write(str(time.monotonic_ns()))
    time.sleep(0.01)
"""
    parent_code = f"""
import json, os, signal, subprocess, sys, time
signal.signal(signal.SIGTERM, signal.SIG_IGN)
child = subprocess.Popen([sys.executable, '-c', {child_code!r}])
with open({str(pids)!r}, 'w') as output:
    json.dump([os.getpid(), child.pid], output)
while not os.path.exists({str(heartbeat)!r}):
    time.sleep(0.01)
print('READY', flush=True)
if {failure!r} == 'oversized-line':
    print('x' * 100000, flush=True)
time.sleep(60)
"""
    ready = asyncio.Event()

    class Logger:
        async def log(self, level, message):
            if message == "READY":
                ready.set()
                if failure == "logger":
                    raise RuntimeError("log publisher failed")

    task = asyncio.create_task(processes.run_logged_command([sys.executable, "-c", parent_code], Logger()))
    try:
        async with asyncio.timeout(5):
            await ready.wait()
        if failure in {"cancel", "repeated-cancel"}:
            task.cancel()
            if failure == "repeated-cancel":
                await asyncio.sleep(0.02)
                task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        elif failure == "timeout":
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(task, 0.05)
        else:
            with pytest.raises(RuntimeError if failure == "logger" else ValueError):
                await task
        # Check actual child activity, rather than kill(pid, 0), which also sees
        # already-dead zombies awaiting adoption/reaping on some CI hosts.
        previous = heartbeat.read_text()
        await asyncio.sleep(0.15)
        assert heartbeat.read_text() == previous
        with pytest.raises(ProcessLookupError):
            os.kill(json.loads(pids.read_text())[0], 0)
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)
        if pids.exists():
            try:
                os.killpg(json.loads(pids.read_text())[0], signal.SIGKILL)
            except ProcessLookupError:
                pass


async def test_successful_command_streams_both_outputs_and_returns_exit_code():
    entries = []

    class Logger:
        async def log(self, level, message):
            entries.append((level, message))

    result = await processes.run_logged_command(
        [sys.executable, "-c", "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"], Logger(),
    )
    assert result == 3
    assert ("info", "out") in entries
    assert ("warning", "err") in entries
