"""Subprocess execution shared by programming backends.

A runner is ``async (args, logger) -> CommandOutput | None`` and raises on a
non-zero exit. Tests inject fakes; legacy runners returning ``None`` remain
valid because backends that need output treat ``None`` as empty output.
"""
from __future__ import annotations

import asyncio
import os
import signal
from collections.abc import Awaitable, Callable, Sequence

from embeint_htf_station.programming.interface import CommandOutput, ProgrammingError, ProgrammingTimeoutError
from embeint_htf_station.stages.base import StageLogger

CommandRunner = Callable[[Sequence[str], StageLogger], Awaitable[CommandOutput | None]]

#: Captured stdout is bounded; long tool logs are still streamed to the stage log.
MAX_CAPTURED_OUTPUT = 256 * 1024
TERMINATE_GRACE_SECONDS = 5.0


class CommandFailedError(ProgrammingError):
    def __init__(self, tool: str, exit_code: int) -> None:
        super().__init__(f"{tool} exited with status {exit_code}")
        self.tool = tool
        self.exit_code = exit_code


async def run_command(args: Sequence[str], logger: StageLogger) -> CommandOutput:
    await logger.log("info", f"running: {' '.join(args)}")
    process = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        start_new_session=True,
    )
    captured: list[str] = []
    size = 0

    async def stream(reader: asyncio.StreamReader | None, level: str, capture: bool) -> None:
        nonlocal size
        if reader is None:
            return
        while line := await reader.readline():
            text = line.decode("utf-8", errors="replace").rstrip()
            await logger.log(level, text)
            if capture and size < MAX_CAPTURED_OUTPUT:
                captured.append(text)
                size += len(text) + 1

    try:
        await asyncio.gather(stream(process.stdout, "info", True), stream(process.stderr, "warning", False))
        exit_code = await process.wait()
    except asyncio.CancelledError:
        await terminate_process(process)
        raise
    if exit_code != 0:
        raise CommandFailedError(os.path.basename(args[0]), exit_code)
    return CommandOutput("\n".join(captured))


async def terminate_process(process: asyncio.subprocess.Process) -> None:
    """Stop a tool and its children. Vendor CLIs often spawn helper processes."""
    if process.returncode is not None:
        return
    _signal_group(process, signal.SIGTERM)
    try:
        await asyncio.wait_for(process.wait(), timeout=TERMINATE_GRACE_SECONDS)
    except TimeoutError:
        _signal_group(process, signal.SIGKILL)
        await process.wait()


def _signal_group(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            process.send_signal(sig)
        except ProcessLookupError:
            pass


async def run_with_timeout(
    runner: CommandRunner,
    args: Sequence[str],
    logger: StageLogger,
    timeout_seconds: float | None,
) -> CommandOutput:
    """Run one tool invocation. Timeout cancels the runner, which stops the process."""
    try:
        async with asyncio.timeout(timeout_seconds):
            result = await runner(tuple(args), logger)
    except TimeoutError:
        raise ProgrammingTimeoutError(
            f"{os.path.basename(args[0])} did not finish within {timeout_seconds:g} seconds",
        ) from None
    return result if isinstance(result, CommandOutput) else CommandOutput()
