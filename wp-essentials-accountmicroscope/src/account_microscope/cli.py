from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any

from rich.console import Console
from solders.pubkey import Pubkey

from .client import AccountMicroscope
from .serialization import to_jsonable
from .settings import Settings


def _parser(settings: Settings) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="account-microscope",
        description="Inspect Solana accounts and Orca Whirlpool data.",
    )
    parser.add_argument(
        "--rpc-url",
        default=settings.rpc_url,
        help="Solana JSON-RPC endpoint (default: SOLANA_RPC_URL or mainnet)",
    )
    parser.add_argument(
        "--program-id",
        default=None,
        help="Whirlpool program ID to use instead of the standard deployment",
    )
    commands = parser.add_subparsers(dest="command", required=True)

    inspect = commands.add_parser("inspect", help="inspect and decode one account")
    inspect.add_argument("address")

    program_accounts = commands.add_parser(
        "program-accounts",
        help="fetch every account owned by a program",
    )
    program_accounts.add_argument("program_id")

    positions = commands.add_parser(
        "positions",
        help="list positions belonging to a Whirlpool pool",
    )
    positions.add_argument("pool")

    owner_positions = commands.add_parser(
        "owner-positions",
        help="find Whirlpool positions owned by a wallet",
    )
    owner_positions.add_argument("owner")

    owner_bundles = commands.add_parser(
        "owner-bundles",
        help="find Whirlpool position bundles owned by a wallet",
    )
    owner_bundles.add_argument("owner")

    token_accounts = commands.add_parser(
        "token-accounts",
        help="list a wallet's Token and Token-2022 accounts",
    )
    token_accounts.add_argument("owner")

    mint_info = commands.add_parser("mint", help="inspect an SPL mint and related Whirlpool PDAs")
    mint_info.add_argument("address")

    holders = commands.add_parser(
        "token-holders",
        help="look up top token holders using the configured Solscan endpoint",
    )
    holders.add_argument("mint")

    pools = commands.add_parser("pools", help="search and sort Orca Whirlpool pools")
    pools.add_argument("query", nargs="?", default="")
    pools.add_argument("--type", choices=("all", "concentrated", "splash"), default="all")
    pools.add_argument(
        "--order",
        choices=("volume-desc", "volume-asc", "tvl-desc", "tvl-asc", "name-asc"),
        default="volume-desc",
    )

    pool_positions = commands.add_parser(
        "pool-positions",
        help="show derived position information and a summary for a pool",
    )
    pool_positions.add_argument("pool")

    liquidity = commands.add_parser(
        "liquidity-distribution",
        help="show initialized tick-array liquidity distribution",
    )
    liquidity.add_argument("pool")

    simulate = commands.add_parser(
        "simulate",
        help="simulate position token amounts at a virtual tick index",
    )
    simulate.add_argument("position")
    simulate.add_argument("tick_index", type=int)

    clone = commands.add_parser(
        "clone",
        help="download accounts required to reproduce a Whirlpool pool",
    )
    clone.add_argument("pool")
    clone.add_argument("--tick-arrays", choices=("none", "neighborhood", "all"), default="neighborhood")
    clone.add_argument("--positions", action="store_true")
    clone.add_argument("--no-config", action="store_true")
    clone.add_argument("--no-fee-tier", action="store_true")
    clone.add_argument("--no-mints", action="store_true")
    clone.add_argument("--no-vaults", action="store_true")
    clone.add_argument("--append-filename-prefix", action="store_true")

    derive_ata = commands.add_parser("derive-ata", help="derive an associated token account address")
    derive_ata.add_argument("owner")
    derive_ata.add_argument("mint")
    derive_ata.add_argument("--token-program")

    create_ata = commands.add_parser(
        "create-ata-json",
        help="generate an account JSON snapshot for an associated token account",
    )
    create_ata.add_argument("owner")
    create_ata.add_argument("mint")
    create_ata.add_argument("amount", type=int, help="raw token amount in base units")
    create_ata.add_argument("--token-program")

    rewrite = commands.add_parser(
        "rewrite-mint-authority",
        help="export mint account JSON with a replacement mint authority",
    )
    rewrite.add_argument("mint")
    rewrite.add_argument("authority")

    byte_inspect = commands.add_parser(
        "bytes",
        help="interpret bytes at an offset in a raw Solana account",
    )
    byte_inspect.add_argument("address")
    byte_inspect.add_argument("offset", type=int)
    byte_inspect.add_argument("--big-endian", action="store_true")

    config = commands.add_parser("pool-config", help="look up Orca legacy pool/farm configuration")
    config.add_argument("address_or_mint")

    token_list = commands.add_parser("tokens", help="show the Orca token list")

    for command in commands.choices.values():
        command.add_argument(
            "--output",
            "-o",
            type=Path,
            help="write the full result as JSON to this file",
        )
    return parser


def _render(result: Any) -> str:
    return json.dumps(to_jsonable(result), indent=2, ensure_ascii=False)


def _render_terminal(command: str, result: Any) -> str:
    if command == "inspect" and isinstance(result, dict):
        result = dict(result)
        meta = dict(result.get("meta", {}))
        account = dict(meta.get("account", {}))
        data = account.get("data")
        if isinstance(data, list) and data and isinstance(data[0], str):
            byte_count = len(data[0]) * 3 // 4 - data[0].count("=")
            account["data"] = f"<omitted from terminal; {byte_count} bytes>"
            meta["account"] = account
            result["meta"] = meta
    return _render(result)


async def _run(args: argparse.Namespace, settings: Settings) -> Any:
    program_id = (
        Pubkey.from_string(args.program_id)
        if args.program_id
        else None
    )
    async with AccountMicroscope(
        args.rpc_url,
        program_id=program_id,
        settings=settings,
    ) as microscope:
        if args.command == "inspect":
            return await microscope.inspect_account(args.address)
        if args.command == "program-accounts":
            accounts = await microscope.get_program_accounts(args.program_id)
            return [account.to_json() for account in accounts]
        if args.command == "positions":
            return await microscope.find_positions_by_pool(args.pool)
        if args.command == "owner-positions":
            return await microscope.find_positions_by_owner(args.owner)
        if args.command == "owner-bundles":
            return await microscope.find_position_bundles_by_owner(args.owner)
        if args.command == "token-accounts":
            return await microscope.list_token_accounts(args.owner)
        if args.command == "mint":
            return await microscope.get_token_mint_details(args.address)
        if args.command == "token-holders":
            return await microscope.get_token_holders(args.mint)
        if args.command == "pools":
            return await microscope.derive_pool_list(
                args.query,
                pool_type=args.type,
                order_by=args.order,
            )
        if args.command == "pool-positions":
            return await microscope.list_pool_positions(args.pool)
        if args.command == "liquidity-distribution":
            return await microscope.get_liquidity_distribution(args.pool)
        if args.command == "simulate":
            return await microscope.simulate_position(args.position, args.tick_index)
        if args.command == "clone":
            clone_result = await microscope.clone_whirlpool(
                args.pool,
                with_config=not args.no_config,
                with_fee_tier=not args.no_fee_tier,
                with_tick_arrays=args.tick_arrays != "none",
                tick_array_selection=args.tick_arrays if args.tick_arrays != "none" else "neighborhood",
                with_mints=not args.no_mints,
                with_vaults=not args.no_vaults,
                with_positions=args.positions,
            )
            return {
                "__zip__": microscope.pack_clone_zip(
                    clone_result,
                    append_filename_prefix=args.append_filename_prefix,
                ),
                "slotContext": clone_result["slotContext"],
                "pool": args.pool,
            }
        if args.command == "derive-ata":
            return {
                "address": await microscope.derive_associated_token_address(
                    args.owner, args.mint, token_program_id=args.token_program
                )
            }
        if args.command == "create-ata-json":
            return await microscope.create_associated_token_account_json(
                args.owner,
                args.mint,
                args.amount,
                token_program_id=args.token_program,
            )
        if args.command == "rewrite-mint-authority":
            snapshot = await microscope.get_account(args.mint)
            return microscope.rewrite_mint_authority_json(snapshot, args.authority)
        if args.command == "bytes":
            return await microscope.inspect_bytes(
                args.address,
                args.offset,
                little_endian=not args.big_endian,
            )
        if args.command == "pool-config":
            return await microscope.get_pool_config(args.address_or_mint)
        if args.command == "tokens":
            return await microscope.get_token_list()
    raise ValueError(f"Unknown command: {args.command}")


def main() -> int:
    try:
        settings = Settings.from_env()
        args = _parser(settings).parse_args()
        result = asyncio.run(_run(args, settings))
        if args.command == "clone":
            zip_data = result.pop("__zip__")
            output_path = args.output or Path(
                f"{args.pool}.{result['slotContext']}.zip"
            )
            output_path.write_bytes(zip_data)
            print(f"Wrote {output_path}")
            return 0
        if args.output:
            args.output.write_text(_render(result) + "\n", encoding="utf-8")
            print(f"Wrote {args.output}")
        else:
            Console().print_json(_render_terminal(args.command, result))
        return 0
    except (ValueError, LookupError, OSError) as error:
        print(f"account-microscope: {error}", file=sys.stderr)
        return 1
    except Exception as error:
        print(f"account-microscope: RPC or decoding error: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
