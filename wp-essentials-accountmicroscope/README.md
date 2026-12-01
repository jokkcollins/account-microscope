# Account Microscope

Account Microscope is a reusable Python library and command-line tool for
inspecting Solana accounts, with Whirlpool account decoding powered by
[Whirlpool Essentials](https://github.com/everlastingsong/whirlpool-essentials).
The existing Svelte browser UI is retained in the repository but is not required
by the Python package or terminal interface.

## Install

```bash
python -m pip install .
```

The package requires Python 3.10 or newer. To run its tests:

```bash
python -m pip install '.[test]'
python -m pytest
```

Copy `.env.example` to `.env` to configure the RPC endpoint, account program
IDs, Orca metadata URLs, and HTTP timeout. Defaults are provided for all fields
except the optional Solscan holder endpoint; set that variable only when using
a compatible endpoint. Do not put private keys or other secrets in this file.

## Use as a Python module

All RPC methods are asynchronous. Pass an existing `AsyncClient` to share a
connection with your application, or provide an RPC URL and let
`AccountMicroscope` manage its client:

```python
import asyncio
import json

from account_microscope import AccountMicroscope

POSITION_BUNDLE = "POSITION_BUNDLE_ADDRESS"


async def main():
    async with AccountMicroscope("https://api.mainnet-beta.solana.com") as microscope:
        bundle = await microscope.inspect_account(POSITION_BUNDLE)
        print(json.dumps(bundle, indent=2))


asyncio.run(main())
```

The returned position-bundle data includes the raw account metadata and base64
account bytes, the decoded bitmap, occupied and unoccupied slot counts, mint
supply, and each fetched bundled position's index, address, Whirlpool, tick
range, and liquidity.

The main reusable methods are:

- `get_account(address)` — fetch account metadata and raw bytes.
- `inspect_account(address)` — fetch the account and decode supported Whirlpool
  and SPL Token account types.
- `get_position_bundle_details(address)` — resolve occupied bundle indexes to
  bundled-position PDAs and fetch their positions.
- `get_program_accounts(program_id)` — fetch all accounts owned by a program.
- `get_token_accounts_by_owner(owner, token_program_id=...)`.
- `find_positions_by_pool(pool)` and `find_positions_by_owner(owner)`.
- `find_position_bundles_by_owner(owner)`.
- `find_whirlpools_by_config(config)`.

Use `AccountSnapshot.to_json()` to export a raw account in the familiar Solana
CLI JSON shape. The `to_jsonable()` helper converts parsed library objects,
public keys, byte strings, decimals, and enums into JSON-compatible values.

## Terminal interface

```bash
account-microscope inspect POSITION_BUNDLE_ADDRESS
account-microscope inspect POSITION_BUNDLE_ADDRESS --output bundle.json
account-microscope program-accounts PROGRAM_ID --output accounts.json
account-microscope positions WHIRLPOOL_ADDRESS
account-microscope owner-positions WALLET_ADDRESS
account-microscope owner-bundles WALLET_ADDRESS
account-microscope token-accounts WALLET_ADDRESS
account-microscope mint TOKEN_MINT_ADDRESS
account-microscope token-holders TOKEN_MINT_ADDRESS
account-microscope pools --type all --order volume-desc
account-microscope simulate POSITION_ADDRESS TICK_INDEX
account-microscope clone WHIRLPOOL_ADDRESS --tick-arrays neighborhood
account-microscope derive-ata OWNER_ADDRESS TOKEN_MINT_ADDRESS
account-microscope create-ata-json OWNER_ADDRESS TOKEN_MINT_ADDRESS RAW_AMOUNT
account-microscope rewrite-mint-authority TOKEN_MINT_ADDRESS NEW_AUTHORITY
account-microscope bytes ACCOUNT_ADDRESS OFFSET
account-microscope pool-config POOL_ADDRESS_OR_MINT
account-microscope tokens
```

Set `SOLANA_RPC_URL` or pass `--rpc-url` to select an endpoint. Pass
`--program-id` when inspecting accounts from a non-default Whirlpool deployment.
The CLI prints indented JSON to the terminal; `--output` writes the complete
JSON result to a file.

Account decoding is provided for Whirlpool, Position, PositionBundle,
TickArray, WhirlpoolsConfig, WhirlpoolsConfigExtension, FeeTier, TokenBadge,
AdaptiveFeeTier, Oracle, LockConfig, dynamic TickArray, and SPL Token/Token-2022
mint and token-account layouts. Token-2022 extensions are preserved as raw TLV
records, including unknown types; confidential extension types are identified
without exposing their contents as decoded fields. Unrecognized account types
still return their raw metadata and data.

Position quotes use Whirlpool Essentials. Its quote functions do not account
for nonzero Token-2022 transfer fees, so quote results involving those mints
may differ from executed token amounts.
