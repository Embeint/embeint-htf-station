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
#: Longest logged line. Progress bars redraw with ``\r`` and may never send ``\n``.
MAX_LINE = 8 * 1024
READ_CHUNK = 64 * 1024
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

    async def emit(raw: bytes, level: str, capture: bool) -> None:
        nonlocal size
        # CRLF ends a line; any other carriage return redraws it, so keep its final state.
        text = _last_redraw(raw)[-MAX_LINE:].decode("utf-8", errors="replace").rstrip()
        if not text:
            return
        await logger.log(level, text)
        if capture and size < MAX_CAPTURED_OUTPUT:
            captured.append(text)
            size += len(text) + 1

    async def stream(reader: asyncio.StreamReader | None, level: str, capture: bool) -> None:
        if reader is None:
            return
        pending = b""
        while chunk := await reader.read(READ_CHUNK):
            *lines, pending = (pending + chunk).split(b"\n")
            for line in lines:
                await emit(line, level, capture)
            if len(pending) > MAX_LINE:
                pending = _last_redraw(pending)[-MAX_LINE:]  # bounded memory without a newline
        await emit(pending, level, capture)

    readers = [asyncio.create_task(stream(process.stdout, "info", True)),
               asyncio.create_task(stream(process.stderr, "warning", False))]
    try:
        await asyncio.gather(*readers)
        exit_code = await process.wait()
    except BaseException:
        # Cancellation, timeout or any streaming/logging failure: never leave the
        # tool running and holding the probe, nor a reader logging after return.
        for reader in readers:
            reader.cancel()
        await terminate_process(process)
        await asyncio.gather(*readers, return_exceptions=True)
        raise
    if _HAS_GROUPS and _group_alive(process):
        # The tool exited but left helpers in its group (they may hold the probe).
        await logger.log("warning", f"{os.path.basename(args[0])} left helper processes running; stopping them")
        await terminate_process(process)
    if exit_code != 0:
        raise CommandFailedError(os.path.basename(args[0]), exit_code)
    return CommandOutput("\n".join(captured))


def _last_redraw(raw: bytes) -> bytes:
    return raw.removesuffix(b"\r").rsplit(b"\r", 1)[-1]


async def terminate_process(process: asyncio.subprocess.Process) -> None:
    """Stop a tool and its helper processes.

    Vendor CLIs often start helpers (nrfutil runs nrfutil-device) that can
    outlive the launcher and keep the probe open, so the whole process group is
    signalled even when the launcher has already exited. Without process groups
    (Windows) only the tool itself can be stopped.
    """
    if not _HAS_GROUPS:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=TERMINATE_GRACE_SECONDS)
            except TimeoutError:
                process.kill()
                await process.wait()
        return
    _signal_group(process, signal.SIGTERM)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TERMINATE_GRACE_SECONDS
    while loop.time() < deadline:
        if process.returncode is not None and not _group_alive(process):
            return
        await asyncio.sleep(0.05)
    _signal_group(process, signal.SIGKILL)
    if process.returncode is None:
        await process.wait()


_HAS_GROUPS = hasattr(os, "killpg") and hasattr(signal, "SIGKILL")


def _group_alive(process: asyncio.subprocess.Process) -> bool:
    try:
        os.killpg(process.pid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        return False
    return True


def _signal_group(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    try:
        os.killpg(process.pid, sig)
    except (ProcessLookupError, PermissionError, OSError):
        if process.returncode is None:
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
    deadline = asyncio.timeout(timeout_seconds)
    try:
        async with deadline:
            result = await runner(tuple(args), logger)
    except TimeoutError:
        if not deadline.expired():
            raise  # the runner's own timeout, not this tool's deadline
        raise ProgrammingTimeoutError(
            f"{os.path.basename(args[0])} did not finish within {timeout_seconds:g} seconds",
        ) from None
    return result if isinstance(result, CommandOutput) else CommandOutput()
