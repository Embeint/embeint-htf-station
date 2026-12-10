"""Logged station tools with process-tree cleanup before releasing a probe."""

from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Sequence
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from embeint_htf_station.stages.base import StageLogger

_TERMINATE_TIMEOUT = 5


async def run_logged_command(args: Sequence[str], logger: StageLogger) -> int:
    """Stream a command and return its status; clean up its tree on any failure.

    POSIX tools share a new process group. On Windows, taskkill terminates the
    tree while the parent PID is still available. Callers own exit-code policy.
    """
    await logger.log("info", f"running: {' '.join(args)}")
    process = await asyncio.create_subprocess_exec(
        *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE, start_new_session=True,
    )

    async def stream(reader: asyncio.StreamReader, level: str) -> None:
        while line := await reader.readline():
            await logger.log(level, line.decode("utf-8", errors="replace").rstrip())

    streams = [asyncio.create_task(stream(process.stdout, "info")),
               asyncio.create_task(stream(process.stderr, "warning"))]
    try:
        await asyncio.gather(*streams)
        return await process.wait()
    except BaseException:
        for task in streams:
            task.cancel()
        cleanup = asyncio.create_task(_stop_process_tree(process))
        # A timeout and a station abort can cancel the same tool twice. Keep the
        # probe reserved until cleanup completes even under repeated cancellation.
        while not cleanup.done():
            try:
                await asyncio.shield(cleanup)
            except asyncio.CancelledError:
                continue
        cleanup.result()
        await asyncio.gather(*streams, return_exceptions=True)
        raise


async def _stop_process_tree(process: asyncio.subprocess.Process) -> None:
    if os.name == "posix":
        def send(sig: signal.Signals) -> None:
            try:
                os.killpg(process.pid, sig)
            except ProcessLookupError:
                pass

        send(signal.SIGTERM)
        try:
            await asyncio.wait_for(process.wait(), _TERMINATE_TIMEOUT)
        except TimeoutError:
            pass
        finally:
            # A child can ignore TERM or close its pipes before its parent exits.
            # Always kill remaining group members, even if process.wait() returned.
            send(signal.SIGKILL)
        await process.wait()
    else:
        killer = await asyncio.create_subprocess_exec(
            "taskkill", "/PID", str(process.pid), "/T", "/F",
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        )
        await killer.wait()
        if process.returncode is None:
            process.kill()
        await process.wait()
