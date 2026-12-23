"""Bounded subprocess for the optional espefuse API. Never reopen the port
between checking the connected device and issuing the irreversible write.
"""
from __future__ import annotations

import argparse
import io
from typing import Any

from embeint_htf_station.programming.backends.esp_efuse import (
    EfuseError,
    block_image,
    check_burnable,
    layout_for,
    parse_summary,
)


class _Summary(io.StringIO):
    name = "filtered eFuse summary"  # espefuse expects a named text file


def transact(commands: Any, chip: str, expected_mac: str | None = None, infuse_id: int | None = None) -> str:
    layout = layout_for(chip)
    fields = ["MAC", layout.block]
    if layout.requires_coding_scheme_none:
        fields.append("CODING_SCHEME")
    summary = _Summary()
    commands.summary(efuses_to_show=fields, format="json", file=summary)
    if expected_mac is None and infuse_id is None:
        return summary.getvalue()

    state = parse_summary(summary.getvalue(), layout)
    if state.factory_mac != expected_mac or state.infuse_id(layout) != 0:
        raise EfuseError("eFuse MAC changed or ID slot no longer blank")
    check_burnable(state, layout, chip)
    if infuse_id is None or not 0 < infuse_id < (1 << 64) - 1:
        raise EfuseError("invalid Infuse ID")
    commands.burn_block_data([layout.block], [io.BytesIO(block_image(infuse_id, layout))])
    return "burn completed"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--chip", required=True)
    parser.add_argument("--port", required=True)
    parser.add_argument("--baud", type=int, required=True)
    parser.add_argument("operation", choices=("summary", "burn"))
    parser.add_argument("--expected-mac")
    parser.add_argument("--infuse-id", type=int)
    args = parser.parse_args()
    burn = args.operation == "burn"
    if burn != bool(args.expected_mac) or burn != (args.infuse_id is not None):
        parser.error("only a burn requires both MAC and ID")
    try:
        from espefuse import init_commands  # type: ignore[import-untyped,import-not-found]
    except ImportError:
        return 10
    with init_commands(port=args.port, baud=args.baud, chip=args.chip, do_not_confirm=burn) as commands:
        try:
            print(transact(commands, args.chip, args.expected_mac, args.infuse_id))
        except EfuseError:
            return 11
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
