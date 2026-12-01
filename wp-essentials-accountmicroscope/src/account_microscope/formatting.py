from __future__ import annotations

from datetime import datetime, timezone
from typing import Any


MAX_HEXDUMP_BYTES = 10 * 1024


def decode_bytes(data: bytes, offset: int, size: int, *, signed: bool = False, byteorder: str = "little") -> int | None:
    if offset < 0 or offset + size > len(data):
        return None
    return int.from_bytes(data[offset : offset + size], byteorder, signed=signed)


def hexdump(data: bytes, *, max_bytes: int = MAX_HEXDUMP_BYTES) -> dict[str, Any]:
    displayed = data[:max_bytes]
    return {
        "hex": displayed.hex(),
        "ascii": "".join(chr(byte) if 32 <= byte <= 126 else "." for byte in displayed),
        "size": len(data),
        "displayedSize": len(displayed),
        "overflow": len(data) > max_bytes,
        "maxBytes": max_bytes,
    }


def inspect_bytes(data: bytes, offset: int, *, little_endian: bool = True) -> dict[str, Any]:
    byteorder = "little" if little_endian else "big"
    values: dict[str, Any] = {}
    for label, size, signed in (
        ("u8", 1, False),
        ("i8", 1, True),
        ("u16", 2, False),
        ("i16", 2, True),
        ("u32", 4, False),
        ("i32", 4, True),
        ("u64", 8, False),
        ("i64", 8, True),
        ("u128", 16, False),
    ):
        values[label] = decode_bytes(data, offset, size, signed=signed, byteorder=byteorder)
    pubkey = None
    if offset >= 0 and offset + 32 <= len(data):
        from solders.pubkey import Pubkey

        try:
            pubkey = str(Pubkey.from_bytes(data[offset : offset + 32]))
        except ValueError:
            pass
    values["pubkey"] = pubkey
    timestamp = values["i64"]
    values["datetime"] = (
        datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        if timestamp is not None and 0 <= timestamp <= 253402300799
        else None
    )
    string_length = decode_bytes(data, offset, 1)
    values["string"] = (
        data[offset : offset + min(string_length or 0, 32)].decode("ascii", errors="replace")
        if string_length is not None and offset + 1 <= len(data)
        else None
    )
    return values
