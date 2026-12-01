import asyncio
import base64
from dataclasses import dataclass
from decimal import Decimal
from enum import Enum
from types import SimpleNamespace
from unittest.mock import AsyncMock

from solders.pubkey import Pubkey

from account_microscope import AccountMicroscope, AccountSnapshot, to_jsonable


def test_account_snapshot_exports_solana_cli_json_shape():
    snapshot = AccountSnapshot(
        pubkey=str(Pubkey.default()),
        owner=str(Pubkey.default()),
        lamports=500,
        executable=False,
        rent_epoch=3,
        data=b"\x00\xff",
        slot=42,
    )

    exported = snapshot.to_json()

    assert exported["account"]["data"] == [base64.b64encode(b"\x00\xff").decode(), "base64"]
    assert exported["slotContext"] == 42
    assert snapshot.to_json(include_slot=False).get("slotContext") is None


def test_to_jsonable_converts_nested_library_values():
    class Status(Enum):
        ACTIVE = "active"

    @dataclass
    class Example:
        address: Pubkey
        amount: Decimal
        payload: bytes
        status: Status

    converted = to_jsonable(
        Example(Pubkey.default(), Decimal("1.250"), b"\x01", Status.ACTIVE)
    )

    assert converted == {
        "address": str(Pubkey.default()),
        "amount": "1.250",
        "payload": base64.b64encode(b"\x01").decode(),
        "status": "active",
    }


def test_inspect_account_includes_raw_data_for_unrecognized_accounts():
    pubkey = Pubkey.new_unique()
    account = SimpleNamespace(
        owner=Pubkey.default(),
        lamports=900,
        executable=False,
        rent_epoch=0,
        data=b"\x12\x34",
    )
    connection = SimpleNamespace(
        get_account_info=AsyncMock(
            return_value=SimpleNamespace(
                value=account,
                context=SimpleNamespace(slot=123),
            )
        )
    )
    microscope = AccountMicroscope(client=connection)

    inspected = asyncio.run(microscope.inspect_account(pubkey))

    assert inspected["accountType"] is None
    assert inspected["meta"]["slotContext"] == 123
    assert inspected["meta"]["account"]["data"] == [
        base64.b64encode(b"\x12\x34").decode(),
        "base64",
    ]
