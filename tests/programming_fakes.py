"""Injected command runners for programming tests.

These simulate vendor CLI invocations and responses. They never start a
process and never touch a programmer; they are not hardware validation.
"""
from __future__ import annotations

import json
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from embeint_htf_station.programming.interface import CommandOutput, ProgrammingError


@dataclass
class Logger:
    entries: list[tuple[str, str]] = field(default_factory=list)

    async def log(self, level: str, msg: str) -> None:
        self.entries.append((level, msg))


@dataclass
class FakeRunner:
    """Records commands; ``respond`` may return output, raise, or write read files."""

    respond: Callable[[tuple[str, ...]], CommandOutput | None] | None = None
    commands: list[tuple[str, ...]] = field(default_factory=list)
    #: Memory image used to satisfy read commands: address -> bytes.
    memory: dict[int, bytes] = field(default_factory=dict)

    async def __call__(self, args: Sequence[str], _logger) -> CommandOutput | None:  # noqa: ANN001
        command = tuple(args)
        self.commands.append(command)
        self._satisfy_reads(command)
        if self.respond is not None:
            return self.respond(command)
        return None

    def read(self, address: int, length: int) -> bytes:
        for base, data in self.memory.items():
            if base <= address and address + length <= base + len(data):
                return data[address - base:address - base + length]
        return b"\xff" * length

    def _satisfy_reads(self, command: tuple[str, ...]) -> None:
        for verb in ("--upload", "read-flash", "read-memory"):
            if verb in command:
                index = command.index(verb)
                address, length, path = int(command[index + 1], 0), int(command[index + 2]), command[index + 3]
                Path(path).write_bytes(self.read(address, length))


def blhost_json(command: str, response: list[int] | None = None, status: int = 0) -> CommandOutput:
    return CommandOutput(json.dumps({
        "command": command,
        "response": response or [],
        "status": {"description": "Success." if status == 0 else f"Error {status}", "value": status},
    }, indent=3))


def failing(message: str = "tool exited with status 1") -> Callable[[tuple[str, ...]], CommandOutput | None]:
    def respond(_command: tuple[str, ...]) -> CommandOutput | None:
        raise ProgrammingError(message)
    return respond


def write_hex(path: Path, records: Sequence[str]) -> Path:
    path.write_text("\n".join([*records, ":00000001FF"]) + "\n", encoding="ascii")
    return path


def data_record(address: int, data: bytes) -> str:
    payload = bytes((len(data), (address >> 8) & 0xFF, address & 0xFF, 0x00, *data))
    return f":{payload.hex().upper()}{(-sum(payload)) & 0xFF:02X}"


def ela_record(upper: int) -> str:
    payload = bytes((2, 0, 0, 0x04, (upper >> 8) & 0xFF, upper & 0xFF))
    return f":{payload.hex().upper()}{(-sum(payload)) & 0xFF:02X}"
