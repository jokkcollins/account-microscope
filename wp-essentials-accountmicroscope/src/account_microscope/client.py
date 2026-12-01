from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import struct
import urllib.request
import zipfile
from decimal import Decimal
from datetime import datetime, timezone
from io import BytesIO
from typing import Any, Protocol, Sequence

from orca_whirlpool.accounts import AccountFetcher, AccountFinder, AccountParser
from orca_whirlpool.constants import (
    MAX_TICK_INDEX,
    MIN_TICK_INDEX,
    ORCA_WHIRLPOOL_PROGRAM_ID,
    ORCA_WHIRLPOOLS_CONFIG,
    TICK_ARRAY_SIZE,
)
from orca_whirlpool.quote import (
    CollectFeesQuoteParams,
    CollectRewardsQuoteParams,
    QuoteBuilder,
)
from orca_whirlpool.utils import (
    DecimalUtil,
    LiquidityMath,
    PDAUtil,
    PoolUtil,
    PositionBundleUtil,
    PositionUtil,
    PriceMath,
    TickArrayUtil,
    TickUtil,
    TokenUtil,
)
from solana.rpc.async_api import AsyncClient
from solana.rpc.types import MemcmpOpts, TokenAccountOpts
from solders.pubkey import Pubkey
from spl.token.core import ACCOUNT_LAYOUT, MINT_LAYOUT
from spl.token.instructions import get_associated_token_address

from .models import AccountSnapshot
from .formatting import hexdump, inspect_bytes
from .serialization import to_jsonable
from .settings import DEFAULT_RPC_URL, Settings
from .token2022 import split_token_2022_account


class PositionBundleLike(Protocol):
    position_bundle_mint: Pubkey
    position_bitmap: Sequence[int]


class AccountNotFoundError(LookupError):
    pass


class AccountMicroscope:
    """Fetch and inspect Solana accounts using Whirlpool Essentials."""

    def __init__(
        self,
        rpc_url: str | None = None,
        *,
        client: AsyncClient | None = None,
        program_id: Pubkey | None = None,
        settings: Settings | None = None,
    ):
        self.settings = settings or Settings.from_env()
        self._owns_client = client is None
        self.connection = (
            client
            if client is not None
            else AsyncClient(
                rpc_url or self.settings.rpc_url,
                commitment=self.settings.commitment,
            )
        )
        self.program_id = program_id or self.settings.whirlpool_program_id
        self.commitment = self.settings.commitment
        self.token_program_id = self.settings.token_program_id
        self.token_2022_program_id = self.settings.token_2022_program_id
        self.fetcher = AccountFetcher(self.connection)
        self.finder = AccountFinder(self.connection)

    async def __aenter__(self) -> AccountMicroscope:
        return self

    async def __aexit__(self, *_: object) -> None:
        await self.close()

    async def close(self) -> None:
        if self._owns_client:
            await self.connection.close()

    @staticmethod
    def _pubkey(address: str | Pubkey) -> Pubkey:
        return address if isinstance(address, Pubkey) else Pubkey.from_string(address)

    async def get_account(self, address: str | Pubkey) -> AccountSnapshot:
        pubkey = self._pubkey(address)
        response = await self.connection.get_account_info(
            pubkey,
            commitment=self.commitment,
        )
        if response.value is None:
            raise AccountNotFoundError(f"Account {pubkey} was not found")

        account = response.value
        return AccountSnapshot(
            pubkey=str(pubkey),
            owner=str(account.owner),
            lamports=account.lamports,
            executable=account.executable,
            rent_epoch=account.rent_epoch,
            data=bytes(account.data),
            slot=response.context.slot,
        )

    async def inspect_account(self, address: str | Pubkey) -> dict[str, Any]:
        snapshot = await self.get_account(address)
        account_owner = Pubkey.from_string(snapshot.owner)
        parsed_type, parsed = self._parse_account(snapshot.data, account_owner, snapshot.pubkey)
        result: dict[str, Any] = {
            "meta": snapshot.to_json(),
            "accountType": parsed_type,
            "parsed": to_jsonable(parsed),
        }
        if parsed_type == "positionBundle":
            result["derived"] = await self.get_position_bundle_details(
                self._pubkey(snapshot.pubkey),
                parsed,
            )
        elif parsed_type in {"tokenMint", "token2022Mint"}:
            result["derived"] = await self._mint_details(snapshot)
        elif parsed_type in {"tokenAccount", "token2022Account"}:
            token = parsed["base"] if parsed_type == "token2022Account" else parsed
            result["derived"] = await self._token_account_details(snapshot, token)
        elif parsed_type == "whirlpool":
            result["derived"] = await self.get_whirlpool_details(snapshot.pubkey, parsed)
        elif parsed_type == "position":
            result["derived"] = await self.get_position_details(snapshot.pubkey, parsed)
        elif parsed_type == "tickArray":
            result["derived"] = await self.get_tick_array_details(snapshot.pubkey, parsed)
        elif parsed_type == "dynamicTickArray":
            result["derived"] = await self.get_dynamic_tick_array_details(snapshot.pubkey, parsed)
        elif parsed_type == "whirlpoolsConfig":
            result["derived"] = await self.get_whirlpools_config_details(snapshot.pubkey, parsed)
        elif parsed_type == "tokenBadge":
            mint = await self.fetcher.get_token_mint(parsed.token_mint, refresh=True)
            result["derived"] = {
                "tokenProgram": str(mint.token_program_id) if mint else None,
            }
        elif parsed_type == "feeTier":
            result["derived"] = {
                "defaultFeeRatePercent": Decimal(parsed.default_fee_rate) / 10_000,
            }
        elif parsed_type == "adaptiveFeeTier":
            result["derived"] = {
                "defaultBaseFeeRatePercent": Decimal(parsed["defaultBaseFeeRate"]) / 10_000,
            }
        elif parsed_type == "oracle":
            result["derived"] = {
                "tradeEnableTimestampUtc": self._utc_timestamp(parsed["tradeEnableTimestamp"]),
                "lastReferenceUpdateTimestampUtc": self._utc_timestamp(parsed["adaptiveFeeVariables"]["lastReferenceUpdateTimestamp"]),
                "lastMajorSwapTimestampUtc": self._utc_timestamp(parsed["adaptiveFeeVariables"]["lastMajorSwapTimestamp"]),
            }
        elif parsed_type == "lockConfig":
            result["derived"] = {
                "lockedTimestampUtc": self._utc_timestamp(parsed["lockedTimestamp"]),
            }
        else:
            result["hexdump"] = hexdump(snapshot.data)
        return result

    @staticmethod
    def _utc_timestamp(timestamp: int) -> str | None:
        if timestamp < 0 or timestamp > 253402300799:
            return None
        return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()

    async def get_position_bundle_details(
        self,
        address: str | Pubkey,
        bundle: PositionBundleLike | None = None,
    ) -> dict[str, Any]:
        bundle_address = self._pubkey(address)
        if bundle is None:
            bundle = await self.fetcher.get_position_bundle(bundle_address, refresh=True)
        if bundle is None:
            raise ValueError(f"Account {bundle_address} is not a valid Whirlpool position bundle")

        indexes = PositionBundleUtil.get_occupied_bundle_indexes(bundle)
        position_addresses = [
            PDAUtil.get_bundled_position(
                self.program_id,
                bundle.position_bundle_mint,
                index,
            ).pubkey
            for index in indexes
        ]
        positions = await self.fetcher.list_positions(position_addresses, refresh=True)
        bundled_positions = []
        for index, position_address, position in zip(indexes, position_addresses, positions):
            if position is None:
                continue
            bundled_positions.append(
                {
                    "bundleIndex": index,
                    "address": str(position_address),
                    "whirlpool": str(position.whirlpool),
                    "tickLowerIndex": position.tick_lower_index,
                    "tickUpperIndex": position.tick_upper_index,
                    "liquidity": position.liquidity,
                }
            )

        mint = await self.fetcher.get_token_mint(bundle.position_bundle_mint, refresh=True)
        if mint is None:
            raise ValueError(
                f"Position bundle mint {bundle.position_bundle_mint} was not found"
            )
        return {
            "occupied": len(bundled_positions),
            "unoccupied": len(bundle.position_bitmap) * 8 - len(bundled_positions),
            "bundledPositions": bundled_positions,
            "positionBundleMintSupply": mint.supply,
        }

    async def get_program_accounts(
        self,
        program_id: str | Pubkey,
        *,
        filters: list[MemcmpOpts | int] | None = None,
    ) -> list[AccountSnapshot]:
        owner = self._pubkey(program_id)
        response = await self.connection.get_program_accounts(
            owner,
            commitment=self.commitment,
            encoding="base64",
            filters=filters,
        )
        return [
            AccountSnapshot(
                pubkey=str(item.pubkey),
                owner=str(item.account.owner),
                lamports=item.account.lamports,
                executable=item.account.executable,
                rent_epoch=item.account.rent_epoch,
                data=bytes(item.account.data),
            )
            for item in response.value
        ]

    async def get_token_accounts_by_owner(
        self,
        owner: str | Pubkey,
        token_program_id: str | Pubkey | None = None,
    ) -> list[AccountSnapshot]:
        owner_key = self._pubkey(owner)
        program_key = self._pubkey(token_program_id or self.token_program_id)
        response = await self.connection.get_token_accounts_by_owner(
            owner_key,
            TokenAccountOpts(program_id=program_key, encoding="base64"),
            commitment=self.commitment,
        )
        return [
            AccountSnapshot(
                pubkey=str(item.pubkey),
                owner=str(item.account.owner),
                lamports=item.account.lamports,
                executable=item.account.executable,
                rent_epoch=item.account.rent_epoch,
                data=bytes(item.account.data),
            )
            for item in response.value
        ]

    async def find_positions_by_pool(self, pool: str | Pubkey) -> list[dict[str, Any]]:
        positions = await self.finder.find_positions_by_whirlpool(
            self.program_id,
            self._pubkey(pool),
        )
        return to_jsonable(positions)

    async def find_positions_by_owner(
        self,
        owner: str | Pubkey,
        *,
        include_token_2022: bool = True,
    ) -> list[dict[str, Any]]:
        token_programs = [self.token_program_id]
        if include_token_2022:
            token_programs.append(self.token_2022_program_id)
        positions = []
        for token_program in token_programs:
            positions.extend(
                await self.finder.find_positions_by_owner(
                    self.program_id,
                    self._pubkey(owner),
                    token_program,
                )
            )
        return to_jsonable(positions)

    async def find_position_bundles_by_owner(self, owner: str | Pubkey) -> list[dict[str, Any]]:
        bundles = await self.finder.find_position_bundles_by_owner(
            self.program_id,
            self._pubkey(owner),
        )
        return to_jsonable(bundles)

    async def find_whirlpools_by_config(self, config: str | Pubkey) -> list[dict[str, Any]]:
        pools = await self.finder.find_whirlpools_by_whirlpools_config(
            self.program_id,
            self._pubkey(config),
        )
        return to_jsonable(pools)

    async def resolve_account_type(self, address: str | Pubkey) -> dict[str, str | None]:
        snapshot = await self.get_account(address)
        account_owner = Pubkey.from_string(snapshot.owner)
        account_type, _ = self._parse_account(snapshot.data, account_owner, snapshot.pubkey)
        return {"pubkey": snapshot.pubkey, "owner": snapshot.owner, "accountType": account_type}

    async def inspect_bytes(
        self,
        address: str | Pubkey,
        offset: int,
        *,
        little_endian: bool = True,
    ) -> dict[str, Any]:
        snapshot = await self.get_account(address)
        if offset < 0:
            raise ValueError("offset must be non-negative")
        return inspect_bytes(snapshot.data, offset, little_endian=little_endian)

    async def _mint_details(self, snapshot: AccountSnapshot) -> dict[str, Any]:
        mint_address = self._pubkey(snapshot.pubkey)
        mint = AccountParser.parse_token_mint(
            snapshot.data[:82],
            Pubkey.from_string(snapshot.owner),
        )
        if mint is None:
            raise ValueError(f"Unable to decode mint account {mint_address}")

        position_address = PDAUtil.get_position(self.program_id, mint_address).pubkey
        bundle_address = PDAUtil.get_position_bundle(self.program_id, mint_address).pubkey
        position, bundle = await asyncio.gather(
            self.fetcher.get_position(position_address, refresh=True),
            self.fetcher.get_position_bundle(bundle_address, refresh=True),
        )
        scale = Decimal(10) ** mint.decimals
        token_2022 = Pubkey.from_string(snapshot.owner) == self.token_2022_program_id
        extensions = (
            split_token_2022_account(snapshot.data, mint=True)[1]
            if token_2022 and len(snapshot.data) > 82
            else None
        )
        fluxbeam_program = Pubkey.from_string(
            "META4s4fSmpkTbZoUsgC1oBnWB31vQcmnN8giPw51Zu"
        )
        metadata_fluxbeam, _ = Pubkey.find_program_address(
            [b"metadata", bytes(fluxbeam_program), bytes(mint_address)],
            fluxbeam_program,
        )
        token_badge = PDAUtil.get_token_badge(
            self.program_id,
            self.settings.whirlpools_config,
            mint_address,
        ).pubkey
        token_badge_data = await self.fetcher.get_token_badge(
            token_badge,
            refresh=True,
        )
        return {
            "supply": Decimal(mint.supply) / scale,
            "metadata": str(PDAUtil.get_position_metadata(mint_address).pubkey),
            "metadataFluxbeam": str(metadata_fluxbeam),
            "whirlpoolPosition": str(position_address) if position else None,
            "whirlpoolPositionBundle": str(bundle_address) if bundle else None,
            "tokenBadge": str(token_badge),
            "isTokenBadgeInitialized": token_badge_data is not None,
            "tokenExtensions": extensions,
        }

    async def get_token_mint_details(self, address: str | Pubkey) -> dict[str, Any]:
        snapshot = await self.get_account(address)
        owner = Pubkey.from_string(snapshot.owner)
        parsed_type, parsed = self._parse_account(snapshot.data, owner, snapshot.pubkey)
        if parsed_type not in {"tokenMint", "token2022Mint"}:
            raise ValueError(f"Account {snapshot.pubkey} is not a supported token mint")
        derived = await self._mint_details(snapshot)
        result = {
            "meta": snapshot.to_json(),
            "accountType": parsed_type,
            "parsed": to_jsonable(parsed),
            "derived": to_jsonable(derived),
        }
        return result

    async def get_token_holders(self, mint: str | Pubkey) -> list[dict[str, Any]]:
        if not self.settings.solscan_holders_url:
            raise ValueError("Set SOLSCAN_TOKEN_HOLDERS_URL to enable token holder lookup")
        url = self.settings.solscan_holders_url + str(self._pubkey(mint))
        payload = await self._fetch_json(url)
        holders = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(holders, list):
            raise ValueError("Solscan returned an unexpected token holder response")
        result = []
        for holder in holders:
            decimals = int(holder["decimals"])
            amount = int(holder["amount"])
            result.append({
                "rank": int(holder["rank"]),
                "address": holder["address"],
                "owner": holder["owner"],
                "amount": amount,
                "decimals": decimals,
                "decimalAmount": Decimal(amount) / (Decimal(10) ** decimals),
            })
        return result

    async def _token_account_details(self, snapshot: AccountSnapshot, token: Any) -> dict[str, Any]:
        mint = await self.fetcher.get_token_mint(token.mint, refresh=True)
        if mint is None:
            raise ValueError(f"Token mint {token.mint} was not found")
        account_owner = Pubkey.from_string(snapshot.owner)
        ata = TokenUtil.derive_ata(token.owner, token.mint, account_owner)
        token_2022 = account_owner == self.token_2022_program_id
        extensions = (
            split_token_2022_account(snapshot.data, mint=False)[1]
            if token_2022 and len(snapshot.data) > 165
            else None
        )
        return {
            "decimals": mint.decimals,
            "amount": Decimal(token.amount) / (Decimal(10) ** mint.decimals),
            "isATA": ata == self._pubkey(snapshot.pubkey),
            "tokenExtensions": extensions,
        }

    async def get_whirlpool_details(
        self,
        address: str | Pubkey,
        whirlpool: Any | None = None,
    ) -> dict[str, Any]:
        pool_address = self._pubkey(address)
        if whirlpool is None:
            whirlpool = await self.fetcher.get_whirlpool(pool_address, refresh=True)
        if whirlpool is None:
            raise ValueError(f"Account {pool_address} is not a valid Whirlpool")

        mint_addresses = [
            whirlpool.token_mint_a,
            whirlpool.token_mint_b,
            *(reward.mint for reward in whirlpool.reward_infos),
        ]
        mints = await self.fetcher.list_token_mints(mint_addresses, refresh=True)
        decimals = [mint.decimals if mint else None for mint in mints]
        if decimals[0] is None or decimals[1] is None:
            raise ValueError(f"Whirlpool {pool_address} has an unavailable token mint")
        decimals_a, decimals_b = decimals[:2]
        price = PriceMath.sqrt_price_x64_to_price(
            whirlpool.sqrt_price,
            decimals_a,
            decimals_b,
        )
        fee_tier_index = whirlpool.tick_spacing
        oracle = PDAUtil.get_oracle(self.program_id, pool_address).pubkey
        ticks_in_array = whirlpool.tick_spacing * TICK_ARRAY_SIZE
        start = TickUtil.get_start_tick_index(
            whirlpool.tick_current_index,
            whirlpool.tick_spacing,
        )
        neighborhood = []
        for offset in range(-9, 10):
            try:
                start_tick = TickUtil.get_start_tick_index(
                    whirlpool.tick_current_index,
                    whirlpool.tick_spacing,
                    offset,
                )
            except ValueError:
                continue
            if start_tick + ticks_in_array <= MIN_TICK_INDEX or start_tick > MAX_TICK_INDEX:
                continue
            tick_address = PDAUtil.get_tick_array(
                self.program_id,
                pool_address,
                start_tick,
            ).pubkey
            tick_array = await self.fetcher.get_tick_array(tick_address)
            neighborhood.append(
                {
                    "pubkey": str(tick_address),
                    "startTickIndex": start_tick,
                    "startPrice": PriceMath.tick_index_to_price(
                        start_tick,
                        decimals_a,
                        decimals_b,
                    ),
                    "isInitialized": tick_array is not None,
                    "isDynamic": None,
                    "hasTickCurrentIndex": start_tick == start,
                }
            )
        vault_addresses = [
            whirlpool.token_vault_a,
            whirlpool.token_vault_b,
            *(reward.vault for reward in whirlpool.reward_infos),
        ]
        vaults = await self.fetcher.list_token_accounts(vault_addresses, refresh=True)
        vault_amounts = [
            Decimal(vault.amount) / (Decimal(10) ** decimals[index])
            if vault and decimals[index] is not None
            else None
            for index, vault in enumerate(vaults)
        ]
        return {
            "price": price,
            "invertedPrice": Decimal(1) / price if price else None,
            "feeTierIndex": fee_tier_index,
            "adaptiveFeeEnabled": fee_tier_index >= 1024,
            "feeRatePercent": Decimal(whirlpool.fee_rate) / Decimal(10_000),
            "protocolFeeRatePercent": Decimal(whirlpool.protocol_fee_rate) / Decimal(10_000),
            "decimals": decimals,
            "tokenPrograms": [str(mint.token_program_id) if mint else None for mint in mints],
            "vaultAmounts": vault_amounts,
            "rewardWeeklyEmissions": [
                Decimal(reward.emissions_per_second_x64)
                * Decimal(604800)
                / (Decimal(2) ** 64)
                / (Decimal(10) ** decimals[i + 2])
                if decimals[i + 2] is not None
                else None
                for i, reward in enumerate(whirlpool.reward_infos)
            ],
            "rewardLastUpdatedTimestamp": whirlpool.reward_last_updated_timestamp,
            "oracle": str(oracle),
            "neighboringTickArrays": neighborhood,
        }

    async def get_position_details(
        self,
        address: str | Pubkey,
        position: Any | None = None,
    ) -> dict[str, Any]:
        position_address = self._pubkey(address)
        if position is None:
            position = await self.fetcher.get_position(position_address, refresh=True)
        if position is None:
            raise ValueError(f"Account {position_address} is not a valid Whirlpool position")
        whirlpool = await self.fetcher.get_whirlpool(position.whirlpool, refresh=True)
        if whirlpool is None:
            raise ValueError(f"Position Whirlpool {position.whirlpool} was not found")
        mints = await self.fetcher.list_token_mints(
            [whirlpool.token_mint_a, whirlpool.token_mint_b, position.position_mint],
            refresh=True,
        )
        mint_a, mint_b, position_mint = mints
        if mint_a is None or mint_b is None or position_mint is None:
            raise ValueError("Position mint account data is incomplete")
        status = PositionUtil.get_position_status(
            whirlpool.tick_current_index,
            position.tick_lower_index,
            position.tick_upper_index,
        )
        lower_tick_array = PDAUtil.get_tick_array(
            self.program_id,
            position.whirlpool,
            TickUtil.get_start_tick_index(position.tick_lower_index, whirlpool.tick_spacing),
        ).pubkey
        upper_tick_array = PDAUtil.get_tick_array(
            self.program_id,
            position.whirlpool,
            TickUtil.get_start_tick_index(position.tick_upper_index, whirlpool.tick_spacing),
        ).pubkey
        tick_arrays = await self.fetcher.list_tick_arrays(
            [lower_tick_array, upper_tick_array],
            refresh=True,
        )
        if tick_arrays[0] is None or tick_arrays[1] is None:
            raise ValueError("Position boundary tick array account was not found")
        tick_lower = TickArrayUtil.get_tick_from_array(
            tick_arrays[0],
            position.tick_lower_index,
            whirlpool.tick_spacing,
        )
        tick_upper = TickArrayUtil.get_tick_from_array(
            tick_arrays[1],
            position.tick_upper_index,
            whirlpool.tick_spacing,
        )
        fee_quote = QuoteBuilder.collect_fees(
            CollectFeesQuoteParams(whirlpool, position, tick_lower, tick_upper)
        )
        block_timestamp = await self.fetcher.get_latest_block_timestamp()
        rewards_quote = QuoteBuilder.collect_rewards(
            CollectRewardsQuoteParams(
                whirlpool,
                position,
                tick_lower,
                tick_upper,
                latest_block_timestamp=block_timestamp.timestamp,
            )
        )
        lower_price = PriceMath.tick_index_to_price(
            position.tick_lower_index, mint_a.decimals, mint_b.decimals
        )
        upper_price = PriceMath.tick_index_to_price(
            position.tick_upper_index, mint_a.decimals, mint_b.decimals
        )
        amounts = LiquidityMath.get_token_amounts_from_liquidity(
            position.liquidity,
            whirlpool.sqrt_price,
            PriceMath.tick_index_to_sqrt_price_x64(position.tick_lower_index),
            PriceMath.tick_index_to_sqrt_price_x64(position.tick_upper_index),
            False,
        )
        derived_position = PDAUtil.get_position(
            self.program_id, position.position_mint
        ).pubkey
        bundled = derived_position != position_address
        status_name = getattr(status, "value", str(status))
        return {
            "priceLower": lower_price,
            "priceUpper": upper_price,
            "invertedPriceLower": Decimal(1) / upper_price,
            "invertedPriceUpper": Decimal(1) / lower_price,
            "amountA": Decimal(amounts.token_a) / (Decimal(10) ** mint_a.decimals),
            "amountB": Decimal(amounts.token_b) / (Decimal(10) ** mint_b.decimals),
            "feeQuote": to_jsonable(fee_quote),
            "rewardsQuote": to_jsonable(rewards_quote),
            "status": status_name,
            "sharePercentOfLiquidity": (
                Decimal(position.liquidity) * 100 / Decimal(whirlpool.liquidity)
                if status_name.lower().replace(" ", "").endswith("inrange") and whirlpool.liquidity
                else Decimal(0)
            ),
            "tickCurrentIndex": whirlpool.tick_current_index,
            "currentPrice": PriceMath.sqrt_price_x64_to_price(
                whirlpool.sqrt_price, mint_a.decimals, mint_b.decimals
            ),
            "poolLiquidity": whirlpool.liquidity,
            "poolTickSpacing": whirlpool.tick_spacing,
            "lowerTickArray": str(lower_tick_array),
            "upperTickArray": str(upper_tick_array),
            "isBundledPosition": bundled,
            "positionBundle": (
                str(PDAUtil.get_position_bundle(self.program_id, position.position_mint).pubkey)
                if bundled
                else None
            ),
            "isFullRange": TickUtil.is_full_range(
                whirlpool.tick_spacing,
                position.tick_lower_index,
                position.tick_upper_index,
            ),
            "positionMintSupply": position_mint.supply,
            "isTokenExtensionsBased": position_mint.token_program_id == self.token_2022_program_id,
        }

    async def get_tick_array_details(
        self,
        address: str | Pubkey,
        tick_array: Any | None = None,
    ) -> dict[str, Any]:
        tick_array_key = self._pubkey(address)
        if tick_array is None:
            tick_array = await self.fetcher.get_tick_array(tick_array_key, refresh=True)
        if tick_array is None:
            raise ValueError(f"Account {tick_array_key} is not a valid TickArray")
        whirlpool = await self.fetcher.get_whirlpool(tick_array.whirlpool, refresh=True)
        if whirlpool is None:
            raise ValueError(f"TickArray Whirlpool {tick_array.whirlpool} was not found")
        ticks_in_array = whirlpool.tick_spacing * TICK_ARRAY_SIZE
        return {
            "tickArrayType": "fixed",
            "numInitializedTicks": sum(tick.initialized for tick in tick_array.ticks),
            "prevTickArray": str(PDAUtil.get_tick_array(
                self.program_id,
                tick_array.whirlpool,
                tick_array.start_tick_index - ticks_in_array,
            ).pubkey),
            "nextTickArray": str(PDAUtil.get_tick_array(
                self.program_id,
                tick_array.whirlpool,
                tick_array.start_tick_index + ticks_in_array,
            ).pubkey),
            "tickCurrentIndex": whirlpool.tick_current_index,
            "tickSpacing": whirlpool.tick_spacing,
            "ticksInArray": ticks_in_array,
            "ticks": [
                {
                    "offset": index,
                    "tickIndex": tick_array.start_tick_index + index * whirlpool.tick_spacing,
                    **to_jsonable(tick),
                }
                for index, tick in enumerate(tick_array.ticks)
            ],
        }

    async def get_dynamic_tick_array_details(
        self,
        address: str | Pubkey,
        tick_array: dict[str, Any],
    ) -> dict[str, Any]:
        whirlpool_key = self._pubkey(tick_array["whirlpool"])
        whirlpool = await self.fetcher.get_whirlpool(whirlpool_key, refresh=True)
        if whirlpool is None:
            raise ValueError(f"Dynamic TickArray Whirlpool {whirlpool_key} was not found")
        ticks_in_array = whirlpool.tick_spacing * TICK_ARRAY_SIZE
        start_tick = tick_array["startTickIndex"]
        return {
            "tickArrayType": "dynamic",
            "tickBitmap": tick_array["tickBitmap"],
            "numInitializedTicks": sum(tick["initialized"] for tick in tick_array["ticks"]),
            "prevTickArray": str(PDAUtil.get_tick_array(
                self.program_id, whirlpool_key, start_tick - ticks_in_array
            ).pubkey),
            "nextTickArray": str(PDAUtil.get_tick_array(
                self.program_id, whirlpool_key, start_tick + ticks_in_array
            ).pubkey),
            "tickCurrentIndex": whirlpool.tick_current_index,
            "tickSpacing": whirlpool.tick_spacing,
            "ticksInArray": ticks_in_array,
            "ticks": tick_array["ticks"],
        }

    async def get_whirlpools_config_details(
        self,
        address: str | Pubkey,
        config: Any | None = None,
    ) -> dict[str, Any]:
        config_key = self._pubkey(address)
        if config is None:
            snapshot = await self.get_account(config_key)
            config = AccountParser.parse_whirlpools_config(snapshot.data)
        if config is None:
            raise ValueError(f"Account {config_key} is not a valid WhirlpoolsConfig")

        static_spacings = {1, 2, 4, 8, 16, 32, 64, 96, 128, 256, 512, 32896}
        static_spacings.update(2**power for power in range(16))
        ordered_spacings = sorted(static_spacings)
        permissionless_indexes = list(range(1025, 1055))
        permissioned_indexes = list(range(2049, 2079))
        addresses: list[tuple[str, int, Pubkey]] = []
        for spacing in ordered_spacings:
            addresses.append((
                "static",
                spacing,
                PDAUtil.get_fee_tier(self.program_id, config_key, spacing).pubkey,
            ))
        for index in permissionless_indexes + permissioned_indexes:
            addresses.append((
                "adaptive",
                index,
                PDAUtil.get_fee_tier(self.program_id, config_key, index).pubkey,
            ))
        extension = PDAUtil.get_whirlpools_config_extension(self.program_id, config_key).pubkey
        fee_infos = await self.connection.get_multiple_accounts(
            [entry[2] for entry in addresses] + [extension],
            commitment=self.commitment,
        )
        static_fees = []
        permissionless = []
        permissioned = []
        for (kind, index, pubkey), account in zip(addresses, fee_infos.value):
            record: dict[str, Any] = {
                "pubkey": str(pubkey),
                "index": index,
                "isInitialized": account is not None,
            }
            if account is not None:
                data = bytes(account.data)
                parsed_fee = AccountParser.parse_fee_tier(data)
                if kind == "static" and parsed_fee is not None:
                    record.update({
                        "tickSpacing": index,
                        "defaultFeeRatePercent": Decimal(parsed_fee.default_fee_rate) / 10_000,
                    })
                elif kind == "adaptive":
                    parsed_adaptive = self._parse_extended_whirlpool(data)
                    adaptive = parsed_adaptive[1] if parsed_adaptive else {}
                    record.update({
                        "tickSpacing": adaptive.get("tickSpacing"),
                        "defaultBaseFeeRatePercent": (
                            Decimal(adaptive["defaultBaseFeeRate"]) / 10_000
                            if "defaultBaseFeeRate" in adaptive
                            else None
                        ),
                    })
            if kind == "static":
                static_fees.append(record)
            elif index in permissionless_indexes:
                permissionless.append(record)
            else:
                permissioned.append(record)
        return {
            "defaultProtocolFeeRatePercent": Decimal(config.default_protocol_fee_rate) / 10_000,
            "configExtension": str(extension),
            "feeTiers": static_fees,
            "adaptiveFeeTiersPermissionless": permissionless,
            "adaptiveFeeTiersPermissioned": permissioned,
        }

    async def list_pool_positions(self, pool: str | Pubkey) -> dict[str, Any]:
        pool_address = self._pubkey(pool)
        whirlpool = await self.fetcher.get_whirlpool(pool_address, refresh=True)
        if whirlpool is None:
            raise ValueError(f"Account {pool_address} is not a valid Whirlpool")
        positions = await self.finder.find_positions_by_whirlpool(self.program_id, pool_address)
        mint_a, mint_b = await self.fetcher.list_token_mints(
            [whirlpool.token_mint_a, whirlpool.token_mint_b],
            refresh=True,
        )
        if mint_a is None or mint_b is None:
            raise ValueError(f"Whirlpool {pool_address} has an unavailable token mint")
        lower, upper = TickUtil.get_full_range_tick_index(whirlpool.tick_spacing)
        records = []
        for position in positions:
            amounts = LiquidityMath.get_token_amounts_from_liquidity(
                position.liquidity,
                whirlpool.sqrt_price,
                PriceMath.tick_index_to_sqrt_price_x64(position.tick_lower_index),
                PriceMath.tick_index_to_sqrt_price_x64(position.tick_upper_index),
                False,
            )
            status = PositionUtil.get_position_status(
                whirlpool.tick_current_index,
                position.tick_lower_index,
                position.tick_upper_index,
            )
            records.append({
                "meta": {"pubkey": str(position.pubkey)},
                "parsed": to_jsonable(position),
                "derived": {
                    "priceLower": PriceMath.tick_index_to_price(position.tick_lower_index, mint_a.decimals, mint_b.decimals),
                    "priceUpper": PriceMath.tick_index_to_price(position.tick_upper_index, mint_a.decimals, mint_b.decimals),
                    "amountA": Decimal(amounts.token_a) / (Decimal(10) ** mint_a.decimals),
                    "amountB": Decimal(amounts.token_b) / (Decimal(10) ** mint_b.decimals),
                    "status": getattr(status, "value", str(status)),
                    "isBundledPosition": PDAUtil.get_position(self.program_id, position.position_mint).pubkey != position.pubkey,
                    "isFullRange": position.tick_lower_index == lower and position.tick_upper_index == upper,
                },
            })
        records.sort(key=lambda item: (
            item["parsed"]["tick_lower_index"], item["parsed"]["tick_upper_index"]
        ))
        summary = {
            "numPositions": len(records),
            "numZeroLiquidityPositions": sum(item["parsed"]["liquidity"] == 0 for item in records),
            "numFullRangePositions": sum(item["derived"]["isFullRange"] for item in records),
        }
        for status in ("InRange", "AboveRange", "BelowRange"):
            summary[f"numStatusPriceIs{status}Positions"] = sum(
                item["derived"]["status"].lower().replace(" ", "").endswith(status.lower())
                for item in records
            )
        return {
            "whirlpool": to_jsonable(whirlpool),
            "positions": records,
            "positionSummary": summary,
        }

    async def list_token_accounts(self, owner: str | Pubkey) -> list[dict[str, Any]]:
        owner_key = self._pubkey(owner)
        snapshots = []
        for program_id in (self.token_program_id, self.token_2022_program_id):
            snapshots.extend(await self.get_token_accounts_by_owner(owner_key, program_id))
        records = []
        candidates = []
        for snapshot in snapshots:
            parsed_type, token = self._parse_account(
                snapshot.data, Pubkey.from_string(snapshot.owner), snapshot.pubkey
            )
            if parsed_type != "tokenAccount" or token is None:
                continue
            mint = await self.fetcher.get_token_mint(token.mint, refresh=True)
            if mint is None:
                continue
            amount = Decimal(token.amount) / (Decimal(10) ** mint.decimals)
            is_ata = TokenUtil.derive_ata(token.owner, token.mint, mint.token_program_id) == self._pubkey(snapshot.pubkey)
            records.append({
                "address": snapshot.pubkey,
                "mint": str(token.mint),
                "decimals": mint.decimals,
                "amount": token.amount,
                "uiAmount": amount,
                "isATA": is_ata,
                "extension": {},
            })
            if mint.decimals == 0 and token.amount == 1:
                candidates.append((len(records) - 1, token.mint))
        for index, mint in candidates:
            position = PDAUtil.get_position(self.program_id, mint).pubkey
            bundle = PDAUtil.get_position_bundle(self.program_id, mint).pubkey
            position_data, bundle_data = await asyncio.gather(
                self.fetcher.get_position(position, refresh=True),
                self.fetcher.get_position_bundle(bundle, refresh=True),
            )
            if position_data is not None:
                records[index]["extension"]["whirlpool"] = {"position": str(position)}
            if bundle_data is not None:
                records[index]["extension"].setdefault("whirlpool", {})["positionBundle"] = str(bundle)
        return records

    async def get_token_list(self) -> list[dict[str, Any]]:
        return await self._fetch_json(self.settings.token_list_url, "tokens")

    async def get_whirlpool_list(self) -> list[dict[str, Any]]:
        return await self._fetch_json(self.settings.whirlpool_list_url, "whirlpools")

    async def search_whirlpools(
        self,
        query: str = "",
        *,
        pool_type: str = "all",
        order_by: str = "volume-desc",
    ) -> list[dict[str, Any]]:
        if pool_type not in {"all", "concentrated", "splash"}:
            raise ValueError("pool_type must be all, concentrated, or splash")
        sorters = {
            "volume-desc": lambda pool: -Decimal(str(pool.get("volume", {}).get("day", 0) or 0)),
            "volume-asc": lambda pool: Decimal(str(pool.get("volume", {}).get("day", 0) or 0)),
            "tvl-desc": lambda pool: -Decimal(str(pool.get("tvl", 0) or 0)),
            "tvl-asc": lambda pool: Decimal(str(pool.get("tvl", 0) or 0)),
            "name-asc": lambda pool: (
                str(pool.get("tokenA", {}).get("symbol", "")),
                str(pool.get("tokenB", {}).get("symbol", "")),
                int(pool.get("tickSpacing", 0)),
            ),
        }
        if order_by not in sorters:
            raise ValueError(f"Unsupported Whirlpool ordering: {order_by}")
        needle = query.casefold()
        pools = await self.get_whirlpool_list()
        filtered = []
        for pool in pools:
            spacing = int(pool["tickSpacing"])
            if pool_type == "concentrated" and spacing >= 32768:
                continue
            if pool_type == "splash" and spacing < 32768:
                continue
            token_a, token_b = pool.get("tokenA", {}), pool.get("tokenB", {})
            searchable = " ".join(
                str(part)
                for part in (
                    token_a.get("symbol"),
                    token_b.get("symbol"),
                    pool.get("address"),
                    token_a.get("mint"),
                    token_b.get("mint"),
                    spacing,
                )
                if part is not None
            ).casefold()
            if needle and needle not in searchable:
                continue
            filtered.append(pool)
        return sorted(filtered, key=sorters[order_by])

    async def get_liquidity_distribution(self, pool: str | Pubkey) -> list[dict[str, Any]]:
        pool_key = self._pubkey(pool)
        whirlpool = await self.fetcher.get_whirlpool(pool_key, refresh=True)
        if whirlpool is None:
            raise ValueError(f"Account {pool_key} is not a valid Whirlpool")
        tick_arrays = await self.finder.find_tick_arrays_by_whirlpool(self.program_id, pool_key)
        return to_jsonable(PoolUtil.get_liquidity_distribution(whirlpool, tick_arrays))

    async def simulate_position(
        self,
        address: str | Pubkey,
        tick_index: int,
    ) -> dict[str, Any]:
        position_key = self._pubkey(address)
        position = await self.fetcher.get_position(position_key, refresh=True)
        if position is None:
            raise ValueError(f"Account {position_key} is not a valid Whirlpool position")
        whirlpool = await self.fetcher.get_whirlpool(position.whirlpool, refresh=True)
        if whirlpool is None:
            raise ValueError(f"Whirlpool {position.whirlpool} was not found")
        if not position.tick_lower_index <= tick_index <= position.tick_upper_index:
            raise ValueError("tick_index must be inside the position range")
        mint_a, mint_b = await self.fetcher.list_token_mints(
            [whirlpool.token_mint_a, whirlpool.token_mint_b],
            refresh=True,
        )
        if mint_a is None or mint_b is None:
            raise ValueError("Whirlpool token mint information is unavailable")
        sqrt_price_x64 = PriceMath.tick_index_to_sqrt_price_x64(tick_index)
        amounts = LiquidityMath.get_token_amounts_from_liquidity(
            position.liquidity,
            sqrt_price_x64,
            PriceMath.tick_index_to_sqrt_price_x64(position.tick_lower_index),
            PriceMath.tick_index_to_sqrt_price_x64(position.tick_upper_index),
            False,
        )
        price = PriceMath.tick_index_to_price(
            tick_index,
            mint_a.decimals,
            mint_b.decimals,
        )
        sqrt_price = Decimal("1.0001") ** (Decimal(tick_index) / 2)
        lower_sqrt_price = Decimal("1.0001") ** (Decimal(position.tick_lower_index) / 2)
        upper_sqrt_price = Decimal("1.0001") ** (Decimal(position.tick_upper_index) / 2)
        p_a = Decimal(1) - sqrt_price / upper_sqrt_price
        amount_b_ratio = Decimal(1) - lower_sqrt_price / sqrt_price
        total_ratio = p_a + amount_b_ratio
        return {
            "tickIndex": tick_index,
            "price": price,
            "invertedPrice": Decimal(1) / price,
            "withdrawableA": Decimal(amounts.token_a) / (Decimal(10) ** mint_a.decimals),
            "withdrawableB": Decimal(amounts.token_b) / (Decimal(10) ** mint_b.decimals),
            "ratioA": p_a / total_ratio * 100 if total_ratio else None,
            "ratioB": amount_b_ratio / total_ratio * 100 if total_ratio else None,
        }

    async def get_pool_config(self, address_or_mint: str | Pubkey) -> dict[str, Any] | None:
        address = str(self._pubkey(address_or_mint))
        configs = await self.get_pool_configs()
        for pool_name, pool in configs.get("pools", {}).items():
            if address in {pool.get("account"), pool.get("poolTokenMint")}:
                return {"name": pool_name, **pool}
        for farm in configs.get("aquafarms", {}).values():
            if address in {farm.get("account"), farm.get("baseTokenMint"), farm.get("farmTokenMint")}:
                return {"type": "aquafarm", **farm}
        for farm in configs.get("doubleDips", {}).values():
            if address in {farm.get("account"), farm.get("baseTokenMint"), farm.get("farmTokenMint")}:
                return {"type": "doubleDip", **farm}
        return None

    async def derive_pool_list(
        self,
        query: str = "",
        *,
        pool_type: str = "all",
        order_by: str = "volume-desc",
    ) -> list[dict[str, Any]]:
        pools = await self.search_whirlpools(query, pool_type=pool_type, order_by=order_by)
        result = []
        for pool in pools:
            token_a = pool.get("tokenA", {})
            token_b = pool.get("tokenB", {})
            result.append({
                "address": pool["address"],
                "name": f"{token_a.get('symbol', token_a.get('mint', ''))}/{token_b.get('symbol', token_b.get('mint', ''))}({pool['tickSpacing']})",
                "invertedName": f"{token_b.get('symbol', token_b.get('mint', ''))}/{token_a.get('symbol', token_a.get('mint', ''))}({pool['tickSpacing']})",
                "symbolA": token_a.get("symbol"),
                "symbolB": token_b.get("symbol"),
                "mintA": token_a.get("mint"),
                "mintB": token_b.get("mint"),
                "tickSpacing": pool["tickSpacing"],
                "price": pool.get("price"),
                "usdTVL": pool.get("tvl") or 0,
                "usdVolumeDay": pool.get("volume", {}).get("day", 0),
            })
        return result

    async def get_pool_configs(self) -> dict[str, Any]:
        return await self._fetch_json(self.settings.pool_config_url)

    async def _fetch_json(self, url: str, key: str | None = None) -> Any:
        def fetch() -> Any:
            request = urllib.request.Request(url, headers={"User-Agent": "account-microscope"})
            with urllib.request.urlopen(request, timeout=self.settings.http_timeout_seconds) as response:
                payload = json.load(response)
            return payload[key] if key else payload

        return await asyncio.to_thread(fetch)

    async def derive_associated_token_address(
        self,
        owner: str | Pubkey,
        mint: str | Pubkey,
        *,
        token_program_id: str | Pubkey | None = None,
    ) -> str:
        program_id = self._pubkey(token_program_id or self.token_program_id)
        return str(
            get_associated_token_address(
                self._pubkey(owner),
                self._pubkey(mint),
                program_id,
            )
        )

    async def create_associated_token_account_json(
        self,
        owner: str | Pubkey,
        mint_address: str | Pubkey,
        amount: int,
        *,
        token_program_id: str | Pubkey | None = None,
    ) -> dict[str, Any]:
        if not 0 <= amount < 2**64:
            raise ValueError("amount must fit in an unsigned 64-bit integer")
        owner_key = self._pubkey(owner)
        mint = self._pubkey(mint_address)
        token_program = self._pubkey(token_program_id or self.token_program_id)
        ata = get_associated_token_address(owner_key, mint, token_program)
        data = bytearray(ACCOUNT_LAYOUT.sizeof())
        data[0:32] = bytes(mint)
        data[32:64] = bytes(owner_key)
        struct.pack_into("<Q", data, 64, amount)
        data[108] = 1
        rent = await self.connection.get_minimum_balance_for_rent_exemption(len(data))
        return AccountSnapshot(
            pubkey=str(ata),
            owner=str(token_program),
            lamports=rent.value,
            executable=False,
            rent_epoch=0,
            data=bytes(data),
        ).to_json(include_slot=False)

    def rewrite_mint_authority_json(
        self,
        snapshot: AccountSnapshot,
        new_authority: str | Pubkey,
    ) -> dict[str, Any]:
        if Pubkey.from_string(snapshot.owner) not in (
            self.token_program_id,
            self.token_2022_program_id,
        ):
            raise ValueError("Account is not owned by a supported token program")
        data = bytearray(snapshot.data)
        if len(data) < MINT_LAYOUT.sizeof():
            raise ValueError("Mint account data is shorter than its base layout")
        data[0:4] = (1).to_bytes(4, "little")
        data[4:36] = bytes(self._pubkey(new_authority))
        return AccountSnapshot(
            pubkey=snapshot.pubkey,
            owner=snapshot.owner,
            lamports=snapshot.lamports,
            executable=snapshot.executable,
            rent_epoch=snapshot.rent_epoch,
            data=bytes(data),
            slot=snapshot.slot,
        ).to_json()

    async def clone_whirlpool(
        self,
        pool_address: str | Pubkey,
        *,
        with_config: bool = True,
        with_fee_tier: bool = True,
        with_tick_arrays: bool = True,
        tick_array_selection: str = "neighborhood",
        with_mints: bool = True,
        with_vaults: bool = True,
        with_positions: bool = False,
    ) -> dict[str, Any]:
        pool_key = self._pubkey(pool_address)
        pool_snapshot = await self.get_account(pool_key)
        if Pubkey.from_string(pool_snapshot.owner) != self.program_id:
            raise ValueError(f"Account {pool_key} is not owned by the configured Whirlpool program")
        pool = AccountParser.parse_whirlpool(pool_snapshot.data)
        if pool is None:
            raise ValueError(f"Account {pool_key} is not a valid Whirlpool")
        result: dict[str, Any] = {
            "slotContext": pool_snapshot.slot,
            "whirlpool": pool_snapshot.to_json(),
        }
        if with_config:
            result["whirlpoolsConfig"] = (await self.get_account(pool.whirlpools_config)).to_json()
        fee_tier = PDAUtil.get_fee_tier(
            self.program_id, pool.whirlpools_config, pool.tick_spacing
        ).pubkey
        if with_fee_tier:
            result["feeTier"] = (await self.get_account(fee_tier)).to_json()
        if with_mints:
            mint_keys = list(dict.fromkeys(
                [pool.token_mint_a, pool.token_mint_b]
                + [reward.mint for reward in pool.reward_infos if PoolUtil.is_reward_initialized(reward)]
            ))
            result["mintAccounts"] = [
                (await self.get_account(key)).to_json() for key in mint_keys
            ]
        if with_vaults:
            vault_keys = [
                pool.token_vault_a,
                pool.token_vault_b,
                *(reward.vault for reward in pool.reward_infos if PoolUtil.is_reward_initialized(reward)),
            ]
            result["vaultTokenAccounts"] = [
                (await self.get_account(key)).to_json() for key in vault_keys
            ]
        if with_tick_arrays:
            if tick_array_selection not in {"neighborhood", "all"}:
                raise ValueError("tick_array_selection must be 'neighborhood' or 'all'")
            if tick_array_selection == "neighborhood":
                starts = []
                for offset in range(-3, 4):
                    try:
                        starts.append(TickUtil.get_start_tick_index(
                            pool.tick_current_index, pool.tick_spacing, offset
                        ))
                    except ValueError:
                        continue
                tick_keys = [
                    PDAUtil.get_tick_array(self.program_id, pool_key, start).pubkey
                    for start in starts
                ]
                result["tickArrays"] = []
                for key in tick_keys:
                    try:
                        result["tickArrays"].append((await self.get_account(key)).to_json())
                    except AccountNotFoundError:
                        continue
            else:
                from orca_whirlpool.internal.constants import ACCOUNT_SIZE_TICK_ARRAY

                tick_accounts = await self.get_program_accounts(
                    self.program_id,
                    filters=[
                        ACCOUNT_SIZE_TICK_ARRAY,
                        MemcmpOpts(9956, str(pool_key)),
                    ],
                )
                result["tickArrays"] = [account.to_json() for account in tick_accounts]
        if with_positions:
            from orca_whirlpool.internal.constants import ACCOUNT_SIZE_POSITION

            positions = await self.get_program_accounts(
                self.program_id,
                filters=[
                    ACCOUNT_SIZE_POSITION,
                    MemcmpOpts(8, str(pool_key)),
                ],
            )
            result["positions"] = [account.to_json() for account in positions]
        return result

    @staticmethod
    def pack_clone_zip(
        clone: dict[str, Any],
        *,
        append_filename_prefix: bool = False,
    ) -> bytes:
        filename_map = {
            "whirlpool": "whirlpool",
            "whirlpoolsConfig": "config",
            "feeTier": "feetier",
            "tickArrays": "tickarray",
            "vaultTokenAccounts": "vault",
            "mintAccounts": "mint",
            "positions": "position",
        }
        output = BytesIO()
        with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED, compresslevel=5) as archive:
            for key, prefix in filename_map.items():
                value = clone.get(key)
                if value is None:
                    continue
                accounts = value if isinstance(value, list) else [value]
                for account in accounts:
                    account_prefix = f"{prefix}." if append_filename_prefix else ""
                    filename = f"{account_prefix}{account['pubkey']}.json"
                    archive.writestr(
                        filename,
                        json.dumps(account, indent=2, ensure_ascii=False),
                    )
        return output.getvalue()

    @staticmethod
    def get_minimum_balance_for_rent_exemption(data_length: int) -> int:
        if data_length < 0:
            raise ValueError("data_length must be non-negative")
        return (128 + data_length) * 3480 * 2

    @staticmethod
    def token_amount_to_base_units(amount: str | Decimal, decimals: int) -> int:
        value = Decimal(str(amount))
        if value < 0 or value * (Decimal(10) ** decimals) != (value * (Decimal(10) ** decimals)).to_integral_value():
            raise ValueError("amount must be non-negative and fit the mint's decimal precision")
        base_units = int(value * (Decimal(10) ** decimals))
        if base_units >= 2**64:
            raise ValueError("amount exceeds the maximum u64 token amount")
        return base_units

    def _parse_account(
        self,
        data: bytes,
        owner: Pubkey,
        address: str | Pubkey | None = None,
    ) -> tuple[str | None, Any | None]:
        if owner in (self.program_id, self.settings.immutable_whirlpool_program_id):
            whirlpool_parsers = (
                ("whirlpool", AccountParser.parse_whirlpool),
                ("position", AccountParser.parse_position),
                ("positionBundle", AccountParser.parse_position_bundle),
                ("tickArray", AccountParser.parse_tick_array),
                ("whirlpoolsConfig", AccountParser.parse_whirlpools_config),
                ("whirlpoolsConfigExtension", AccountParser.parse_whirlpools_config_extension),
                ("feeTier", AccountParser.parse_fee_tier),
                ("tokenBadge", AccountParser.parse_token_badge),
            )
            for account_type, parser in whirlpool_parsers:
                parsed = parser(data)
                if parsed is not None:
                    return account_type, parsed
            extended = self._parse_extended_whirlpool(data)
            if extended is not None:
                return extended

        if owner in (self.token_program_id, self.token_2022_program_id):
            token_data = data
            extensions = None
            if owner == self.token_2022_program_id and len(data) > 165 and data[165] == 1:
                token_data, extensions = split_token_2022_account(data, mint=True)
            elif owner == self.token_2022_program_id and len(data) > 165 and data[165] == 2:
                token_data, extensions = split_token_2022_account(data, mint=False)
            if len(token_data) == MINT_LAYOUT.sizeof():
                parsed_mint = AccountParser.parse_token_mint(token_data, owner)
                if parsed_mint is not None:
                    if extensions:
                        return "token2022Mint", {
                            "base": parsed_mint,
                            **extensions,
                        }
                    return "tokenMint", parsed_mint
            if len(token_data) == ACCOUNT_LAYOUT.sizeof():
                parsed_account = AccountParser.parse_token_account(token_data, owner)
                if parsed_account is not None:
                    if extensions:
                        return "token2022Account", {
                            "base": parsed_account,
                            **extensions,
                        }
                    return "tokenAccount", parsed_account

        return None, None

    @staticmethod
    def _parse_extended_whirlpool(data: bytes) -> tuple[str, dict[str, Any]] | None:
        if len(data) < 8:
            return None

        def is_account(name: str) -> bool:
            return data[:8] == hashlib.sha256(f"account:{name}".encode()).digest()[:8]

        def public_key(offset: int) -> str:
            return str(Pubkey.from_bytes(data[offset : offset + 32]))

        def number(offset: int, size: int, signed: bool = False) -> int:
            return int.from_bytes(data[offset : offset + size], "little", signed=signed)

        # Whirlpool Essentials currently has no parsers for these newer account types.
        if len(data) == 256 and is_account("AdaptiveFeeTier"):
            return "adaptiveFeeTier", {
                "whirlpoolsConfig": public_key(8),
                "feeTierIndex": number(40, 2),
                "tickSpacing": number(42, 2),
                "initializePoolAuthority": public_key(44),
                "delegatedFeeAuthority": public_key(76),
                "defaultBaseFeeRate": number(108, 2),
                "filterPeriod": number(110, 2),
                "decayPeriod": number(112, 2),
                "reductionFactor": number(114, 2),
                "adaptiveFeeControlFactor": number(116, 4),
                "maxVolatilityAccumulator": number(120, 4),
                "tickGroupSize": number(124, 2),
                "majorSwapThresholdTicks": number(126, 2),
            }
        if len(data) == 241 and is_account("LockConfig"):
            return "lockConfig", {
                "position": public_key(8),
                "positionOwner": public_key(40),
                "whirlpool": public_key(72),
                "lockedTimestamp": number(104, 8),
                "lockTypeRaw": data[112:].hex(),
            }
        if len(data) == 254 and is_account("Oracle"):
            return "oracle", {
                "whirlpool": public_key(8),
                "tradeEnableTimestamp": number(40, 8),
                "adaptiveFeeConstants": {
                    "filterPeriod": number(48, 2),
                    "decayPeriod": number(50, 2),
                    "reductionFactor": number(52, 2),
                    "adaptiveFeeControlFactor": number(54, 4),
                    "maxVolatilityAccumulator": number(58, 4),
                    "tickGroupSize": number(62, 2),
                    "majorSwapThresholdTicks": number(64, 2),
                },
                "adaptiveFeeVariables": {
                    "lastReferenceUpdateTimestamp": number(80, 8),
                    "lastMajorSwapTimestamp": number(88, 8),
                    "volatilityReference": number(96, 4),
                    "tickGroupIndexReference": number(100, 4, signed=True),
                    "volatilityAccumulator": number(104, 4),
                },
            }
        if len(data) >= 60 + TICK_ARRAY_SIZE * 113 and is_account("DynamicTickArray"):
            start_tick_index = number(8, 4, signed=True)
            whirlpool_address = public_key(12)
            tick_bitmap = number(44, 16)
            ticks = []
            offset = 60
            for _ in range(TICK_ARRAY_SIZE):
                initialized = bool(data[offset])
                liquidity_net = number(offset + 1, 16, signed=True)
                liquidity_gross = number(offset + 17, 16)
                fee_growth_outside_a = number(offset + 33, 16)
                fee_growth_outside_b = number(offset + 49, 16)
                reward_growths_outside = [
                    number(offset + 65 + i * 16, 16) for i in range(3)
                ]
                ticks.append({
                    "initialized": initialized,
                    "liquidity_net": liquidity_net,
                    "liquidity_gross": liquidity_gross,
                    "fee_growth_outside_a": fee_growth_outside_a,
                    "fee_growth_outside_b": fee_growth_outside_b,
                    "reward_growths_outside": reward_growths_outside,
                })
                offset += 113
            return "dynamicTickArray", {
                "startTickIndex": start_tick_index,
                "whirlpool": whirlpool_address,
                "tickBitmap": tick_bitmap,
                "tickBitmapArray": list(tick_bitmap.to_bytes(16, "little")),
                "ticks": ticks,
            }
        return None
