import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from solders.pubkey import Pubkey

from account_microscope import AccountMicroscope
from orca_whirlpool.utils import PDAUtil


def test_position_bundle_details_resolves_occupied_indexes_and_skips_missing():
    bundle_mint = Pubkey.new_unique()
    pool = Pubkey.new_unique()
    bundle = SimpleNamespace(
        position_bundle_mint=bundle_mint,
        position_bitmap=[0b00000001] + [0] * 30 + [0b10000000],
    )
    expected_addresses = [
        PDAUtil.get_bundled_position(
            AccountMicroscope(client=object()).program_id,
            bundle_mint,
            index,
        ).pubkey
        for index in (0, 255)
    ]

    microscope = AccountMicroscope(client=object())
    microscope.fetcher.get_token_mint = AsyncMock(return_value=SimpleNamespace(supply=1))
    microscope.fetcher.list_positions = AsyncMock(
        return_value=[
            SimpleNamespace(
                whirlpool=pool,
                tick_lower_index=-10,
                tick_upper_index=10,
                liquidity=5,
            ),
            None,
        ]
    )

    details = asyncio.run(
        microscope.get_position_bundle_details(Pubkey.new_unique(), bundle)
    )

    assert details["occupied"] == 1
    assert details["unoccupied"] == 255
    assert details["positionBundleMintSupply"] == 1
    assert details["bundledPositions"] == [
        {
            "bundleIndex": 0,
            "address": str(expected_addresses[0]),
            "whirlpool": str(pool),
            "tickLowerIndex": -10,
            "tickUpperIndex": 10,
            "liquidity": 5,
        }
    ]
    microscope.fetcher.list_positions.assert_awaited_once_with(expected_addresses, refresh=True)
