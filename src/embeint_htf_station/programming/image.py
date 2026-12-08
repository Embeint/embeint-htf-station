"""Firmware image layout: which addresses a programming operation writes.

Only Intel HEX and raw binary (with an explicit load address) are parsed. Other
formats are passed to tools that understand them, but cannot be checked against
protected regions or split into per-segment binaries.
"""
from __future__ import annotations

import tempfile
from dataclasses import dataclass
from pathlib import Path

from embeint_htf_station.programming.interface import ImageFile, MemoryRegion, ProgrammingError

HEX_SUFFIXES = frozenset({".hex", ".ihex"})
BIN_SUFFIXES = frozenset({".bin"})
MAX_IMAGE_BYTES = 64 * 1024 * 1024


@dataclass(frozen=True)
class Segment:
    address: int
    data: bytes

    @property
    def region(self) -> MemoryRegion:
        return MemoryRegion(self.address, self.address + len(self.data))


def suffix(path: Path) -> str:
    return path.suffix.lower()


def load_segments(path: Path, load_address: int | None) -> tuple[Segment, ...]:
    kind = suffix(path)
    if kind in BIN_SUFFIXES:
        if load_address is None:
            raise ProgrammingError(f"raw binary {path.name} requires load_address")
        if path.stat().st_size > MAX_IMAGE_BYTES:
            raise ProgrammingError(f"firmware image {path.name} exceeds {MAX_IMAGE_BYTES} bytes")
        data = path.read_bytes()
        if not data:
            raise ProgrammingError(f"firmware image {path.name} is empty")
        return (Segment(load_address, data),)
    if kind in HEX_SUFFIXES:
        if load_address is not None:
            raise ProgrammingError(f"load_address cannot be combined with Intel HEX image {path.name}")
        return parse_intel_hex(path.read_text(encoding="ascii", errors="strict"), path.name)
    raise ProgrammingError(f"cannot determine the address layout of {path.name}; use Intel HEX or .bin")


def parse_intel_hex(text: str, name: str = "image") -> tuple[Segment, ...]:
    memory: dict[int, int] = {}
    upper = 0
    finished = False
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if finished:
            raise ProgrammingError(f"{name}:{line_no}: data after Intel HEX end-of-file record")
        if not line.startswith(":"):
            raise ProgrammingError(f"{name}:{line_no}: Intel HEX record must start with ':'")
        try:
            record = bytes.fromhex(line[1:])
        except ValueError:
            raise ProgrammingError(f"{name}:{line_no}: invalid Intel HEX digits") from None
        if len(record) < 5 or len(record) != record[0] + 5:
            raise ProgrammingError(f"{name}:{line_no}: invalid Intel HEX record length")
        if sum(record) & 0xFF:
            raise ProgrammingError(f"{name}:{line_no}: Intel HEX checksum mismatch")
        count, offset, kind, data = record[0], int.from_bytes(record[1:3], "big"), record[3], record[4:-1]
        if kind == 0x00:
            base = upper + offset
            for index, byte in enumerate(data):
                address = base + index
                if address in memory and memory[address] != byte:
                    raise ProgrammingError(f"{name}:{line_no}: conflicting data at 0x{address:08X}")
                memory[address] = byte
            if len(memory) > MAX_IMAGE_BYTES:
                raise ProgrammingError(f"{name}: image exceeds {MAX_IMAGE_BYTES} bytes")
        elif kind == 0x01:
            finished = True
        elif kind == 0x02 and count == 2:
            upper = int.from_bytes(data, "big") << 4
        elif kind == 0x04 and count == 2:
            upper = int.from_bytes(data, "big") << 16
        elif kind in {0x03, 0x05} and count == 4:
            continue  # start address records do not write memory
        else:
            raise ProgrammingError(f"{name}:{line_no}: unsupported Intel HEX record type 0x{kind:02X}")
    if not finished:
        raise ProgrammingError(f"{name}: missing Intel HEX end-of-file record")
    if not memory:
        raise ProgrammingError(f"{name}: Intel HEX image contains no data")

    segments: list[Segment] = []
    run: list[int] = []
    for address in sorted(memory):
        if run and address != run[-1] + 1:
            segments.append(Segment(run[0], bytes(memory[item] for item in run)))
            run = []
        run.append(address)
    segments.append(Segment(run[0], bytes(memory[item] for item in run)))
    return tuple(segments)


def write_segment_files(segments: tuple[Segment, ...], directory: Path) -> tuple[ImageFile, ...]:
    files: list[ImageFile] = []
    for segment in segments:
        handle = tempfile.NamedTemporaryFile(
            prefix=f"segment-{segment.address:08X}-", suffix=".bin", dir=directory, delete=False,
        )
        with handle:
            handle.write(segment.data)
        files.append(ImageFile(Path(handle.name), segment.address))
    return tuple(files)
