from pathlib import Path
from embeint_htf_station.stages.nrfutil import NrfutilError


def require_nrf91_boot_image(path: Path) -> None:
    """A recovered nRF91 needs reset vectors, not just the non-secure app."""
    base = 0
    vectors: dict[int, int] = {}
    try:
        for line in path.read_text(encoding="ascii").splitlines():
            if not line.strip():
                continue
            if not line.startswith(":"):
                raise ValueError("missing HEX record marker")
            record = bytes.fromhex(line[1:])
            if len(record) < 5 or len(record) != record[0] + 5 or sum(record) & 0xFF:
                raise ValueError("invalid HEX record length or checksum")
            kind = record[3]
            data = record[4:-1]
            if kind in (2, 4):
                if len(data) != 2:
                    raise ValueError("invalid HEX address record")
                base = int.from_bytes(data, "big") << (4 if kind == 2 else 16)
            elif kind == 0:
                address = base + int.from_bytes(record[1:3], "big")
                vectors.update((address + index, value) for index, value in enumerate(data) if address + index < 8)
            elif kind == 1:
                break
    except (UnicodeError, ValueError) as exc:
        raise NrfutilError(f"invalid Intel HEX firmware: {path.name}") from exc
    vector_bytes = bytes(vectors.get(address, 255) for address in range(8))
    stack = int.from_bytes(vector_bytes[:4], "little")
    reset = int.from_bytes(vector_bytes[4:], "little")
    if len(vectors) != 8 or stack in (0, 0xFFFFFFFF) or reset in (0, 0xFFFFFFFF) or not reset & 1:
        raise NrfutilError(
            f"{path.name} has no valid boot vectors at address 0; after recover, flash the full "
            "tfm_merged.hex (MCUboot + TF-M + validation/production app), not zephyr.hex. "
            "An application-only image cannot boot or produce RTT output."
        )

