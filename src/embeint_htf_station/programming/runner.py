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
from typing import Any

from embeint_htf_station.programming.interface import CommandOutput, ProgrammingError, ProgrammingTimeoutError
from embeint_htf_station.stages.base import StageLogger

CommandRunner = Callable[[Sequence[str], StageLogger], Awaitable[CommandOutput | None]]

#: Captured stdout is bounded; long tool logs are still streamed to the stage log.
MAX_CAPTURED_OUTPUT = 256 * 1024
#: Longest logged line. Progress bars redraw with ``\r`` and may never send ``\n``.
MAX_LINE = 8 * 1024
READ_CHUNK = 64 * 1024
#: After the tool exits, how long its output may take to drain. A helper that
#: inherited the pipes and keeps them open is stopped after this.
DRAIN_SECONDS = 1.0
#: Upper bound for logging the rest of a finished tool's output. Reached only
#: when a helper outside the process group (daemonized) keeps the pipes open.
OUTPUT_DRAIN_LIMIT_SECONDS = 60.0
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

    tool = os.path.basename(args[0])
    readers = [asyncio.create_task(stream(process.stdout, "info", True)),
               asyncio.create_task(stream(process.stderr, "warning", False))]
    waiter = asyncio.create_task(_exited(process))
    try:
        # Wait for the tool itself, not for end of output: a helper that inherited
        # the pipes would otherwise make a finished command look hung.
        pending: set[asyncio.Task[Any]] = {waiter, *readers}
        while not waiter.done():
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is not waiter:
                    task.result()  # a reader failure stops the tool below
        exit_code = waiter.result()
        _, draining = await asyncio.wait(readers, timeout=DRAIN_SECONDS)
        if _HAS_GROUPS and _group_alive(process):
            # The tool exited but left helpers in its group (they may hold the
            # probe, and the pipes). Stopping them closes the pipes.
            await logger.log("warning", f"{tool} left helper processes running; stopping them")
            await terminate_process(process)
            _, draining = await asyncio.wait(readers, timeout=DRAIN_SECONDS)
        elif draining:
            # Nothing else in the group holds the pipes: output is still being
            # logged, so read all of it (the tool's timeout still applies).
            _, draining = await asyncio.wait(readers, timeout=OUTPUT_DRAIN_LIMIT_SECONDS)
        if draining:
            for reader in draining:
                reader.cancel()
            await asyncio.gather(*draining, return_exceptions=True)
            raise ProgrammingError(
                f"{tool} exited, but its output stayed open (a detached helper process?); output is incomplete",
            )
        for reader in readers:
            reader.result()  # raise a reader's logging/streaming failure
    except BaseException:
        # Cancellation, timeout or any streaming/logging failure: never leave the
        # tool running and holding the probe, nor a reader logging after return.
        for task in (*readers, waiter):
            task.cancel()
        await terminate_process(process)
        await asyncio.gather(*readers, waiter, return_exceptions=True)
        raise
    if exit_code != 0:
        raise CommandFailedError(tool, exit_code)
    return CommandOutput("\n".join(captured))


async def _exited(process: asyncio.subprocess.Process) -> int:
    """Exit status of the tool itself.

    ``Process.wait()`` only returns once the tool's pipes are closed too, which
    never happens while a helper holds them; ``returncode`` is set at exit.
    """
    while process.returncode is None:
        await asyncio.sleep(0.05)
    return process.returncode


def _last_redraw(raw: bytes) -> bytes:
    return raw.removesuffix(b"\r").rsplit(b"\r", 1)[-1]


async def terminate_process(process: asyncio.subprocess.Process) -> None:
    """Stop a tool and its helper processes.

    Vendor CLIs often start helpers (nrfutil runs nrfutil-device) that can
    outlive the launcher and keep the probe open, so the whole process group is
    signalled even when the launcher has already exited. Without process groups
    (Windows) only the tool itself can be stopped.
    """
    # Process.wait() also waits for the pipes, which a helper may hold; poll
    # the tool's own exit status instead so termination is always bounded.
    if not _HAS_GROUPS:
        if process.returncode is None:
            process.terminate()
            try:
                await asyncio.wait_for(_exited(process), timeout=TERMINATE_GRACE_SECONDS)
            except TimeoutError:
                process.kill()
                await _exited(process)
        return
    _signal_group(process, signal.SIGTERM)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TERMINATE_GRACE_SECONDS
    while loop.time() < deadline:
        if process.returncode is not None and not _group_alive(process):
            return
        await asyncio.sleep(0.05)
    _signal_group(process, signal.SIGKILL)
    await _exited(process)


_HAS_GROUPS = hasattr(os, "killpg") and hasattr(signal, "SIGKILL")


def _group_alive(process: asyncio.subprocess.Process) -> bool:
    try:
        os.killpg(process.pid, 0)
    except PermissionError:
        return True  # members exist; signalling them may still fail, which is handled
    except (ProcessLookupError, OSError):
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
