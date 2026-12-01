from __future__ import annotations

from typing import Any


_MINT_EXTENSION_LENGTHS = {
    1: 108,  # TransferFeeConfig
    3: 32,  # MintCloseAuthority
    4: 1,  # ConfidentialTransferMint
    6: 1,  # DefaultAccountState
    9: 0,  # NonTransferable
    10: 52,  # InterestBearingConfig
    12: 32,  # PermanentDelegate
    14: 64,  # TransferHook
    16: 0,  # ConfidentialTransferFeeConfig
    18: 64,  # MetadataPointer
    19: None,  # TokenMetadata variable length
    20: 64,  # GroupPointer
    21: 80,  # TokenGroup
    22: 64,  # GroupMemberPointer
    23: 72,  # TokenGroupMember
    24: 0,  # ConfidentialMintBurn
    25: 56,  # ScaledUiAmountConfig
    26: 33,  # PausableConfig
}
_ACCOUNT_EXTENSION_LENGTHS = {
    2: 8,  # TransferFeeAmount
    4: 295,  # ConfidentialTransferAccount
    7: 0,  # ImmutableOwner
    8: 1,  # MemoTransfer
    11: 1,  # CpiGuard
    13: 0,  # NonTransferableAccount
    15: 1,  # TransferHookAccount
    17: 64,  # ConfidentialTransferFeeAmount
    27: 1,  # PausableAccount
}
_CONFIDENTIAL_MINT = {4, 16, 24}
_CONFIDENTIAL_ACCOUNT = {4, 17}
_MINT_EXTENSION_NAMES = {
    1: "transferFeeConfig",
    3: "mintCloseAuthority",
    6: "defaultAccountState",
    9: "nonTransferable",
    10: "interestBearingConfig",
    12: "permanentDelegate",
    14: "transferHook",
    18: "metadataPointer",
    19: "tokenMetadata",
    20: "tokenGroupPointer",
    21: "tokenGroup",
    22: "tokenGroupMemberPointer",
    23: "tokenGroupMember",
    25: "scaledUiAmountConfig",
    26: "pausableConfig",
}
_ACCOUNT_EXTENSION_NAMES = {
    2: "transferFeeAmount",
    7: "immutableOwner",
    8: "memoTransfer",
    11: "cpiGuard",
    13: "nonTransferableAccount",
    15: "transferHookAccount",
    27: "pausableAccount",
}


def parse_tlv_extensions(data: bytes, *, mint: bool) -> dict[str, Any]:
    """Parse Token-2022 TLV extension records without losing unknown types."""
    known_lengths = _MINT_EXTENSION_LENGTHS if mint else _ACCOUNT_EXTENSION_LENGTHS
    confidential_types = _CONFIDENTIAL_MINT if mint else _CONFIDENTIAL_ACCOUNT
    names = _MINT_EXTENSION_NAMES if mint else _ACCOUNT_EXTENSION_NAMES
    extensions: dict[str, Any] = {}
    unknown: list[dict[str, Any]] = []
    confidential: list[str] = []
    offset = 0

    while offset < len(data):
        if all(byte == 0 for byte in data[offset:]):
            break
        if len(data) - offset < 4:
            raise ValueError("Truncated Token-2022 extension header")

        extension_type = int.from_bytes(data[offset : offset + 2], "little")
        length = int.from_bytes(data[offset + 2 : offset + 4], "little")
        offset += 4
        if length > len(data) - offset:
            raise ValueError(
                f"Token-2022 extension {extension_type} length exceeds account data"
            )
        value = data[offset : offset + length]
        offset += length

        if extension_type in confidential_types:
            confidential.append(
                {
                    4: "ConfidentialTransferMint"
                    if mint
                    else "ConfidentialTransferAccount",
                    16: "ConfidentialTransferFee",
                    17: "ConfidentialTransferFeeAmount",
                    24: "ConfidentialMintBurn",
                }[extension_type]
            )
        elif extension_type in names:
            extensions[names[extension_type]] = {
                "type": extension_type,
                "length": length,
                "data": value,
            }
        elif extension_type in known_lengths:
            # Recognized by the current Token-2022 interface but not expanded.
            if known_lengths[extension_type] is not None and length != known_lengths[extension_type]:
                raise ValueError(
                    f"Token-2022 extension {extension_type} has invalid length {length}"
                )
            extensions[f"extension{extension_type}"] = {
                "type": extension_type,
                "length": length,
                "data": value,
            }
        else:
            unknown.append(
                {"type": extension_type, "length": length, "data": value}
            )

    return {
        "extensions": extensions,
        "unknownExtensions": unknown,
        "confidentialTransferExtensions": confidential or None,
    }


def split_token_2022_account(data: bytes, *, mint: bool) -> tuple[bytes, dict[str, Any]]:
    """Return the packed base account and parsed TLV extension records."""
    if len(data) < 166:
        raise ValueError("Token-2022 account data is shorter than its base layout")
    expected_account_type = 1 if mint else 2
    account_type = data[165]
    if account_type != expected_account_type:
        expected = "mint" if mint else "account"
        actual = {0: "uninitialized", 1: "mint", 2: "account"}.get(
            account_type, f"unknown({account_type})"
        )
        raise ValueError(f"Expected Token-2022 {expected}, found {actual}")
    return data[:82] if mint else data[:165], parse_tlv_extensions(data[166:], mint=mint)
