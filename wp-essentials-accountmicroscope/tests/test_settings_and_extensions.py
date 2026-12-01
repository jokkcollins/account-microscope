import hashlib

import pytest
from solders.pubkey import Pubkey

from account_microscope import Settings
from account_microscope.client import AccountMicroscope
from account_microscope.token2022 import parse_tlv_extensions, split_token_2022_account


def test_settings_support_dotenv_values_and_validate_input():
    settings = Settings.from_env({
        "SOLANA_RPC_URL": "http://localhost:8899",
        "SOLANA_COMMITMENT": "finalized",
        "HTTP_TIMEOUT_SECONDS": "7.5",
        "WHIRLPOOL_PROGRAM_ID": str(Pubkey.new_unique()),
    })

    assert settings.rpc_url == "http://localhost:8899"
    assert settings.commitment == "finalized"
    assert settings.http_timeout_seconds == 7.5

    with pytest.raises(ValueError, match="SOLANA_COMMITMENT"):
        Settings.from_env({"SOLANA_COMMITMENT": "invalid"})
    with pytest.raises(ValueError, match="WHIRLPOOL_PROGRAM_ID"):
        Settings.from_env({"WHIRLPOOL_PROGRAM_ID": "not-a-pubkey"})


def test_token_2022_tlv_parser_preserves_unknown_and_confidential_types():
    # TransferFeeAmount (8 bytes), ConfidentialTransferFeeAmount (64), unknown (3).
    data = (
        (2).to_bytes(2, "little")
        + (8).to_bytes(2, "little")
        + b"\x01" * 8
        + (17).to_bytes(2, "little")
        + (64).to_bytes(2, "little")
        + b"\x02" * 64
        + (99).to_bytes(2, "little")
        + (3).to_bytes(2, "little")
        + b"\x03" * 3
    )

    parsed = parse_tlv_extensions(data, mint=False)

    assert parsed["extensions"]["transferFeeAmount"]["data"] == b"\x01" * 8
    assert parsed["confidentialTransferExtensions"] == [
        "ConfidentialTransferFeeAmount"
    ]
    assert parsed["unknownExtensions"] == [
        {"type": 99, "length": 3, "data": b"\x03" * 3}
    ]


def test_token_2022_split_checks_the_account_kind():
    mint_data = bytes(82) + bytes(83) + b"\x01" + bytes(4)
    mint_base, mint_extensions = split_token_2022_account(mint_data, mint=True)

    assert len(mint_base) == 82
    assert mint_extensions["unknownExtensions"] == []

    with pytest.raises(ValueError, match="Expected Token-2022 account"):
        split_token_2022_account(mint_data, mint=False)


def test_extended_whirlpool_parser_requires_matching_discriminator():
    microscope = AccountMicroscope(client=object())
    account_data = bytearray(256)
    account_data[:8] = hashlib.sha256(b"account:AdaptiveFeeTier").digest()[:8]
    account_data[8:40] = bytes(Pubkey.new_unique())
    account_data[40:42] = (1025).to_bytes(2, "little")
    account_data[42:44] = (64).to_bytes(2, "little")
    account_data[108:110] = (3000).to_bytes(2, "little")

    parsed = microscope._parse_extended_whirlpool(bytes(account_data))
    assert parsed is not None
    assert parsed[0] == "adaptiveFeeTier"
    assert parsed[1]["feeTierIndex"] == 1025
    assert parsed[1]["defaultBaseFeeRate"] == 3000
    assert microscope._parse_extended_whirlpool(bytes(256)) is None


def test_dynamic_tick_array_parser_reads_bitmap_and_tick_values():
    microscope = AccountMicroscope(client=object())
    account_data = bytearray(60 + 88 * 113)
    account_data[:8] = hashlib.sha256(b"account:DynamicTickArray").digest()[:8]
    account_data[8:12] = (-88).to_bytes(4, "little", signed=True)
    account_data[12:44] = bytes(Pubkey.new_unique())
    account_data[44:60] = (0x1234).to_bytes(16, "little")
    account_data[60] = 1
    account_data[61:77] = (-5).to_bytes(16, "little", signed=True)
    account_data[77:93] = (9).to_bytes(16, "little")

    parsed = microscope._parse_extended_whirlpool(bytes(account_data))

    assert parsed is not None
    assert parsed[0] == "dynamicTickArray"
    assert parsed[1]["startTickIndex"] == -88
    assert parsed[1]["tickBitmap"] == 0x1234
    assert parsed[1]["ticks"][0]["initialized"] is True
    assert parsed[1]["ticks"][0]["liquidity_net"] == -5
    assert parsed[1]["ticks"][0]["liquidity_gross"] == 9
