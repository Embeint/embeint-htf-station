"""Firmware image layout: which addresses a programming operation writes.

Parsed formats: Intel HEX, raw binary (with an explicit load address), ELF
(``PT_LOAD`` segments at their physical/load address, which is what flash tools
write), Motorola S-record, and ZIP archives whose members are all Intel HEX
(nrfutil multi-image packages; ``.json`` metadata members are ignored). A ZIP
containing anything else, such as a DFU package's ``.bin``/``.dat``, cannot be
checked and is rejected when its layout is needed.
"""
from __future__ import annotations

import struct
import tempfile
import zipfile
import zlib
from dataclasses import dataclass
from pathlib import Path

from embeint_htf_station.programming.interface import ImageFile, MemoryRegion, ProgrammingError

HEX_SUFFIXES = frozenset({".hex", ".ihex"})
BIN_SUFFIXES = frozenset({".bin"})
ELF_SUFFIXES = frozenset({".elf"})
SREC_SUFFIXES = frozenset({".srec", ".s19"})
ZIP_SUFFIXES = frozenset({".zip"})
MAX_IMAGE_BYTES = 64 * 1024 * 1024
MAX_ZIP_MEMBERS = 64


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
        return parse_intel_hex(_read_text(path), path.name)
    if load_address is not None:
        raise ProgrammingError(f"load_address only applies to raw .bin images, not {path.name}")
    if kind in ELF_SUFFIXES:
        return parse_elf(_read_bytes(path), path.name)
    if kind in SREC_SUFFIXES:
        return parse_srec(_read_text(path), path.name)
    if kind in ZIP_SUFFIXES:
        return parse_hex_zip(path)
    raise ProgrammingError(
        f"cannot determine the address layout of {path.name}; use Intel HEX, .bin, ELF, S-record or a ZIP of Intel HEX",
    )


def _read_bytes(path: Path) -> bytes:
    if path.stat().st_size > MAX_IMAGE_BYTES:
        raise ProgrammingError(f"firmware image {path.name} exceeds {MAX_IMAGE_BYTES} bytes")
    return path.read_bytes()


def _read_text(path: Path) -> str:
    try:
        return _read_bytes(path).decode("ascii")
    except UnicodeDecodeError:
        raise ProgrammingError(f"{path.name} is not an ASCII image file") from None


def parse_intel_hex(text: str, name: str = "image") -> tuple[Segment, ...]:
    memory = _Layout(name)
    upper = 0
    segmented = False
    finished = False
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip().strip("\x1a").strip()  # some Windows tools append a SUB (Ctrl-Z) byte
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
            if segmented and offset + len(data) > 0x10000:
                # Extended segment addressing wraps within the 64 KiB segment.
                head = 0x10000 - offset
                memory.add(upper + offset, data[:head])
                memory.add(upper, data[head:])
            else:
                memory.add(upper + offset, data)
        elif kind == 0x01:
            finished = True
        elif kind == 0x02 and count == 2:
            upper, segmented = int.from_bytes(data, "big") << 4, True
        elif kind == 0x04 and count == 2:
            upper, segmented = int.from_bytes(data, "big") << 16, False
        elif kind in {0x03, 0x05} and count == 4:
            continue  # start address records do not write memory
        else:
            raise ProgrammingError(f"{name}:{line_no}: unsupported Intel HEX record type 0x{kind:02X}")
    if not finished:
        raise ProgrammingError(f"{name}: missing Intel HEX end-of-file record")
    return memory.segments("Intel HEX image contains no data")


class _Layout:
    """Image bytes as contiguous chunks; records that continue a chunk extend it in place."""

    def __init__(self, name: str) -> None:
        self._name = name
        self._chunks: list[tuple[int, bytearray]] = []
        self._total = 0

    def add(self, address: int, data: bytes) -> None:
        if not data:
            return
        self._total += len(data)
        if self._total > MAX_IMAGE_BYTES:
            raise ProgrammingError(f"{self._name}: image exceeds {MAX_IMAGE_BYTES} bytes")
        if self._chunks:
            start, chunk = self._chunks[-1]
            if start + len(chunk) == address:
                chunk.extend(data)
                return
        self._chunks.append((address, bytearray(data)))

    def segments(self, empty_message: str) -> tuple[Segment, ...]:
        merged: list[tuple[int, bytearray]] = []
        for start, data in sorted(self._chunks, key=lambda chunk: chunk[0]):
            if merged:
                previous_start, previous = merged[-1]
                previous_end = previous_start + len(previous)
                if start <= previous_end:
                    overlap = min(previous_end, start + len(data)) - start
                    existing = previous[start - previous_start:start - previous_start + overlap]
                    if existing != data[:overlap]:
                        index = next(i for i in range(overlap) if existing[i] != data[i])
                        raise ProgrammingError(f"{self._name}: conflicting data at 0x{start + index:08X}")
                    previous.extend(data[overlap:])
                    continue
            merged.append((start, data))
        if not merged:
            raise ProgrammingError(f"{self._name}: {empty_message}")
        return tuple(Segment(start, bytes(data)) for start, data in merged)


def parse_srec(text: str, name: str = "image") -> tuple[Segment, ...]:
    """Motorola S-record: S1/S2/S3 data records with 16/24/32-bit addresses."""
    memory = _Layout(name)
    address_bytes = {"1": 2, "2": 3, "3": 4}
    for line_no, raw in enumerate(text.splitlines(), start=1):
        line = raw.strip()
        if not line:
            continue
        if len(line) < 4 or line[0] != "S" or not line[1].isdigit():
            raise ProgrammingError(f"{name}:{line_no}: S-record must start with S0-S9")
        try:
            record = bytes.fromhex(line[2:])
        except ValueError:
            raise ProgrammingError(f"{name}:{line_no}: invalid S-record digits") from None
        if not record or record[0] != len(record) - 1:
            raise ProgrammingError(f"{name}:{line_no}: invalid S-record length")
        if sum(record) & 0xFF != 0xFF:
            raise ProgrammingError(f"{name}:{line_no}: S-record checksum mismatch")
        kind = line[1]
        if kind in address_bytes:
            width = address_bytes[kind]
            if len(record) < width + 2:
                raise ProgrammingError(f"{name}:{line_no}: S-record too short")
            memory.add(int.from_bytes(record[1:1 + width], "big"), record[1 + width:-1])
        elif kind == "4":
            raise ProgrammingError(f"{name}:{line_no}: unsupported S-record type S4")
        # S0 header, S5/S6 counts and S7/S8/S9 start addresses write no memory
    return memory.segments("S-record image contains no data")


def parse_elf(data: bytes, name: str = "image") -> tuple[Segment, ...]:
    """ELF PT_LOAD segments with file data, placed at their physical (load) address."""
    if len(data) < 52 or data[:4] != b"\x7fELF" or data[4] not in (1, 2) or data[5] not in (1, 2):
        raise ProgrammingError(f"{name}: not a valid ELF file")
    wide, order = data[4] == 2, "<" if data[5] == 1 else ">"
    try:
        if wide:
            phoff, = struct.unpack_from(order + "Q", data, 0x20)
            phentsize, phnum = struct.unpack_from(order + "HH", data, 0x36)
            layout, minimum = order + "IIQQQQQQ", 56
        else:
            phoff, = struct.unpack_from(order + "I", data, 0x1C)
            phentsize, phnum = struct.unpack_from(order + "HH", data, 0x2A)
            layout, minimum = order + "IIIIIIII", 32
        if phnum and phentsize < minimum:
            raise ProgrammingError(f"{name}: invalid ELF program header size")
        loads: list[tuple[int, int, int, int]] = []  # (index, offset, paddr, vaddr) of PT_LOAD with data
        sizes: list[int] = []
        for index in range(phnum):
            fields = struct.unpack_from(layout, data, phoff + index * phentsize)
            if wide:
                p_type, _flags, offset, vaddr, paddr, filesz, _memsz, _align = fields
            else:
                p_type, offset, vaddr, paddr, filesz, _memsz, _flags, _align = fields
            if p_type != 1 or filesz == 0:  # PT_LOAD with bytes to write
                continue
            if offset + filesz > len(data):
                raise ProgrammingError(f"{name}: ELF segment {index} extends past the end of the file")
            loads.append((index, offset, paddr, vaddr))
            sizes.append(filesz)
        # Some linkers leave every p_paddr zero; like OpenOCD and BFD, use the
        # virtual addresses then.
        use_vaddr = len(loads) > 1 and all(paddr == 0 for _index, _offset, paddr, _vaddr in loads)
        memory = _Layout(name)
        for (_index, offset, paddr, vaddr), filesz in zip(loads, sizes, strict=True):
            memory.add(vaddr if use_vaddr else paddr, data[offset:offset + filesz])
    except struct.error:
        raise ProgrammingError(f"{name}: truncated ELF program headers") from None
    return memory.segments("ELF file has no loadable data")


def parse_hex_zip(path: Path) -> tuple[Segment, ...]:
    """Layout of a ZIP whose firmware members are all Intel HEX (``.json`` metadata ignored)."""
    try:
        archive = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError, EOFError, ValueError):
        raise ProgrammingError(f"{path.name} is not a valid ZIP archive") from None
    with archive:
        members = [info for info in archive.infolist() if not info.is_dir()]
        if len(members) > MAX_ZIP_MEMBERS:
            raise ProgrammingError(f"{path.name} contains more than {MAX_ZIP_MEMBERS} files")
        memory = _Layout(path.name)
        hex_members = 0
        for info in members:
            member = Path(info.filename)
            kind = suffix(member)
            if kind == ".json":
                continue
            if kind not in HEX_SUFFIXES:
                raise ProgrammingError(
                    f"cannot determine the address layout of {info.filename} in {path.name}; "
                    "only ZIP packages of Intel HEX files can be checked (use the .hex image instead)",
                )
            if info.file_size > MAX_IMAGE_BYTES:
                raise ProgrammingError(f"{info.filename} in {path.name} exceeds {MAX_IMAGE_BYTES} bytes")
            try:
                text = archive.read(info).decode("ascii")
            except UnicodeDecodeError:
                raise ProgrammingError(f"{info.filename} in {path.name} is not an ASCII Intel HEX file") from None
            except (zipfile.BadZipFile, NotImplementedError, RuntimeError, EOFError, zlib.error) as exc:
                raise ProgrammingError(f"cannot read {info.filename} in {path.name}: {exc}") from None
            for segment in parse_intel_hex(text, f"{path.name}/{info.filename}"):
                memory.add(segment.address, segment.data)
            hex_members += 1
    if not hex_members:
        raise ProgrammingError(f"{path.name} contains no Intel HEX images")
    return memory.segments("contains no Intel HEX data")


def coalesce(segments: tuple[Segment, ...], unit: int, fill: int = 0xFF) -> tuple[Segment, ...]:
    """Merge segments that share an erase unit, filling gaps with ``fill``.

    Tools that erase each written unit (esptool) reject, or would re-erase,
    two files touching the same unit. The gap is written with the erased value,
    which the unit holds after its erase anyway.
    """
    merged: list[Segment] = []
    for segment in sorted(segments, key=lambda item: item.address):
        if merged:
            previous = merged[-1]
            previous_end = previous.address + len(previous.data)
            if segment.address - segment.address % unit < -(-previous_end // unit) * unit:
                gap = bytes([fill]) * max(0, segment.address - previous_end)
                merged[-1] = Segment(previous.address, previous.data + gap + segment.data)
                continue
        merged.append(segment)
    return tuple(merged)


def align(segments: tuple[Segment, ...], unit: int, fill: int = 0xFF) -> tuple[Segment, ...]:
    """Pad every segment out to whole ``unit`` blocks, then merge blocks they share.

    For flash that programs whole pages once per erase: every page written is
    blank beforehand, so the fill equals what the page already holds.
    """
    padded: list[Segment] = []
    for segment in coalesce(segments, unit, fill):  # after this, no two segments share a unit
        start = segment.address - segment.address % unit
        end = -(-(segment.address + len(segment.data)) // unit) * unit
        data = bytes([fill]) * (segment.address - start) + segment.data
        padded.append(Segment(start, data + bytes([fill]) * (end - start - len(data))))
    return tuple(padded)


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
