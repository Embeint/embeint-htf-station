"""Subprocess execution shared by programming backends.

A runner is ``async (args, logger) -> CommandOutput | None`` and raises on a
non-zero exit. Tests inject fakes; legacy runners returning ``None`` remain
valid because backends that need output treat ``None`` as empty output.

The tool is started in its own process group. Completion is the tool's own
exit, not end of output, because vendor CLIs start helpers (nrfutil runs
nrfutil-device, J-Link software may start servers) that can inherit and hold
the pipes. After the tool exits:

* helpers still in its process group are stopped (they may hold the probe);
* the rest of its output is logged, however slowly the log sink accepts it;
* if output stays idle and open because a helper outside the group holds the
  pipes, reading stops: everything the tool wrote before exiting has already
  been read, so its exit status stands.

On timeout, cancellation or a logging failure the whole group is stopped.
Once the group has been seen empty after the tool exited it is never signalled
again, because its ID may be reused by an unrelated process group.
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
#: After the tool exits, output idle this long (nothing read, nothing being
#: logged) with no helpers left in the group means a detached helper holds it.
IDLE_OUTPUT_SECONDS = 1.0
#: A finished tool can leave at most a pipe buffer per stream unread (64 KiB by
#: default). Reading more than this after it exited proves another writer.
FOREIGN_OUTPUT_BYTES = 1024 * 1024
#: Last-resort bound on reading output after the tool exited.
POST_EXIT_LIMIT_SECONDS = 120.0
TERMINATE_GRACE_SECONDS = 5.0
_POLL_SECONDS = 0.05


class CommandFailedError(ProgrammingError):
    def __init__(self, tool: str, exit_code: int) -> None:
        super().__init__(f"{tool} exited with status {exit_code}")
        self.tool = tool
        self.exit_code = exit_code


class _Activity:
    """When output was last read or logged, and whether a log call is in progress."""

    def __init__(self) -> None:
        self.last = asyncio.get_running_loop().time()
        self.busy = 0
        self.bytes_read = 0

    def touch(self, size: int = 0) -> None:
        self.last = asyncio.get_running_loop().time()
        self.bytes_read += size

    def idle_for(self) -> float:
        return 0.0 if self.busy else asyncio.get_running_loop().time() - self.last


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
    activity = _Activity()

    async def emit(raw: bytes, level: str, capture: bool) -> None:
        nonlocal size
        # CRLF ends a line; any other carriage return redraws it, so keep its final state.
        text = _last_redraw(raw)[-MAX_LINE:].decode("utf-8", errors="replace").rstrip()
        if not text:
            return
        activity.busy += 1
        try:
            await logger.log(level, text)
        finally:
            activity.busy -= 1
            activity.touch()
        if capture and size < MAX_CAPTURED_OUTPUT:
            captured.append(text)
            size += len(text) + 1

    async def stream(reader: asyncio.StreamReader | None, level: str, capture: bool) -> None:
        if reader is None:
            return
        pending = b""
        while chunk := await reader.read(READ_CHUNK):
            activity.touch(len(chunk))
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
        waiting: set[asyncio.Task[Any]] = {waiter, *readers}
        while not waiter.done():
            done, waiting = await asyncio.wait(waiting, return_when=asyncio.FIRST_COMPLETED)
            for task in done:
                if task is waiter:
                    continue
                if task.cancelled():  # cancelled from inside the log sink, not by this run
                    raise ProgrammingError(f"reading {tool} output was cancelled")
                task.result()  # a reader failure stops the tool below
        exit_code = waiter.result()
        await _finish_output(process, readers, activity, logger, tool)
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


async def _finish_output(
    process: asyncio.subprocess.Process,
    readers: list[asyncio.Task[None]],
    activity: _Activity,
    logger: StageLogger,
    tool: str,
) -> None:
    """After the tool exited: stop its helpers and log the rest of its output."""
    helpers_stopped = False
    loop = asyncio.get_running_loop()
    exited_at, read_at_exit = loop.time(), activity.bytes_read
    while True:
        _, pending = await asyncio.wait(readers, timeout=IDLE_OUTPUT_SECONDS)
        if not pending:
            break
        if not helpers_stopped and _group_alive(process):
            # Helpers left in the tool's group may hold the probe and the pipes.
            await logger.log("warning", f"{tool} left helper processes running; stopping them")
            await terminate_process(process)
            helpers_stopped = True
            continue
        foreign = activity.bytes_read - read_at_exit > FOREIGN_OUTPUT_BYTES
        if (activity.idle_for() >= IDLE_OUTPUT_SECONDS or foreign
                or loop.time() - exited_at >= POST_EXIT_LIMIT_SECONDS):
            # The pipes are open but idle, or still written to by someone else:
            # a helper outside the group holds them. The tool's own output is done.
            await logger.log("warning", f"{tool} exited but a detached process keeps its output open; "
                                        "stopped reading")
            for reader in pending:
                reader.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            break
    if not helpers_stopped and _group_alive(process):
        # Helpers that closed their output but stayed in the group.
        await logger.log("warning", f"{tool} left helper processes running; stopping them")
        await terminate_process(process)
    for reader in readers:
        if not reader.cancelled():
            reader.result()  # raise a reader's logging/streaming failure


async def _exited(process: asyncio.subprocess.Process) -> int:
    """Exit status of the tool itself.

    ``Process.wait()`` only returns once the tool's pipes are closed too, which
    never happens while a helper holds them; ``returncode`` is set at exit.
    """
    while process.returncode is None:
        await asyncio.sleep(_POLL_SECONDS)
    return process.returncode


def _last_redraw(raw: bytes) -> bytes:
    return raw.removesuffix(b"\r").rsplit(b"\r", 1)[-1]


async def terminate_process(process: asyncio.subprocess.Process) -> None:
    """Stop a tool and the helpers in its process group; always bounded.

    Without process groups (Windows) only the tool itself can be stopped.
    """
    if not _HAS_GROUPS:
        await _stop_tool_only(process)
        return
    if not _group_alive(process):
        if process.returncode is not None:
            return  # tool gone and no helpers: nothing to signal
        # The group cannot be signalled (setuid/sudo wrapper, or the tool moved to
        # another group): stop the tool itself, still bounded.
        await _stop_tool_only(process)
        return
    _signal_group(process, signal.SIGTERM)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + TERMINATE_GRACE_SECONDS
    while loop.time() < deadline:
        if not _group_alive(process):
            await _exit_within(process, TERMINATE_GRACE_SECONDS)
            return
        await asyncio.sleep(_POLL_SECONDS)
    _signal_group(process, signal.SIGKILL)
    # A process stuck in uninterruptible I/O (a wedged USB probe) may not exit
    # even after SIGKILL; never let that hang the stage.
    await _exit_within(process, TERMINATE_GRACE_SECONDS)


async def _exit_within(process: asyncio.subprocess.Process, seconds: float) -> None:
    try:
        await asyncio.wait_for(_exited(process), timeout=seconds)
    except TimeoutError:
        pass


async def _stop_tool_only(process: asyncio.subprocess.Process) -> None:
    """terminate(), then kill(); bounded, and never raises over the caller's own error."""
    for stop in (process.terminate, process.kill):
        if process.returncode is not None:
            return
        try:
            stop()
        except (ProcessLookupError, PermissionError, OSError):
            return  # gone, or cannot be stopped from here (e.g. root-owned)
        try:
            await asyncio.wait_for(_exited(process), timeout=TERMINATE_GRACE_SECONDS)
            return
        except TimeoutError:
            continue


_HAS_GROUPS = hasattr(os, "killpg") and hasattr(signal, "SIGKILL")
_GROUP_GONE = "_htf_process_group_gone"


def _group_alive(process: asyncio.subprocess.Process) -> bool:
    """Whether the tool's process group still has members we may signal.

    Once the tool has exited and its group was seen empty, the group ID may be
    reused by an unrelated group, so it is never probed or signalled again.
    """
    if not _HAS_GROUPS or getattr(process, _GROUP_GONE, False):
        return False
    try:
        os.killpg(process.pid, 0)
    except (ProcessLookupError, PermissionError, OSError):
        # PermissionError: the members are not ours, so not our helpers.
        if process.returncode is not None:
            setattr(process, _GROUP_GONE, True)
        return False
    return True


def _signal_group(process: asyncio.subprocess.Process, sig: signal.Signals) -> None:
    if not getattr(process, _GROUP_GONE, False):
        try:
            os.killpg(process.pid, sig)
            return
        except (ProcessLookupError, PermissionError, OSError):
            pass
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
