from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

from dotenv import load_dotenv
from orca_whirlpool.constants import ORCA_WHIRLPOOL_PROGRAM_ID, ORCA_WHIRLPOOLS_CONFIG
from solders.pubkey import Pubkey
from solana.rpc.commitment import Commitment
from spl.token.constants import TOKEN_PROGRAM_ID, TOKEN_2022_PROGRAM_ID

DEFAULT_RPC_URL = "https://api.mainnet-beta.solana.com"
DEFAULT_IMMUTABLE_WHIRLPOOL_PROGRAM_ID = "iwhrLHdsgrvmnwU8GF2FSmyabSMjfHwFGJAX2ufJ3ZN"
DEFAULT_ORCA_WHIRLPOOL_LIST_URL = "https://api.mainnet.orca.so/v1/whirlpool/list"
DEFAULT_ORCA_TOKEN_LIST_URL = "https://api.mainnet.orca.so/v1/token/list"
DEFAULT_ORCA_POOL_CONFIG_URL = "https://api.orca.so/configs"
DEFAULT_SOLSCAN_HOLDERS_URL = ""


def _pubkey(env: Mapping[str, str], name: str, default: Pubkey | str) -> Pubkey:
    value = env.get(name)
    if value is None or value.strip() == "":
        return default if isinstance(default, Pubkey) else Pubkey.from_string(default)
    try:
        return Pubkey.from_string(value.strip())
    except ValueError as error:
        raise ValueError(f"{name} must be a valid Solana public key") from error


def _http_url(env: Mapping[str, str], name: str, default: str) -> str:
    value = env.get(name, default).strip()
    if not value.startswith(("http://", "https://")):
        raise ValueError(f"{name} must be an HTTP(S) URL")
    return value


@dataclass(frozen=True)
class Settings:
    rpc_url: str
    commitment: Commitment
    whirlpool_program_id: Pubkey
    whirlpools_config: Pubkey
    token_program_id: Pubkey
    token_2022_program_id: Pubkey
    immutable_whirlpool_program_id: Pubkey
    whirlpool_list_url: str
    token_list_url: str
    pool_config_url: str
    solscan_holders_url: str
    http_timeout_seconds: float

    @classmethod
    def from_env(
        cls,
        environ: Mapping[str, str] | None = None,
        *,
        dotenv_path: str | Path | None = None,
    ) -> Settings:
        if environ is None:
            load_dotenv(dotenv_path=dotenv_path, override=False)
            source: Mapping[str, str] = os.environ
        else:
            source = environ

        commitment = source.get("SOLANA_COMMITMENT", "confirmed").strip().lower()
        if commitment not in {"processed", "confirmed", "finalized"}:
            raise ValueError(
                "SOLANA_COMMITMENT must be processed, confirmed, or finalized"
            )

        try:
            timeout = float(source.get("HTTP_TIMEOUT_SECONDS", "20"))
        except ValueError as error:
            raise ValueError("HTTP_TIMEOUT_SECONDS must be a positive number") from error
        if timeout <= 0:
            raise ValueError("HTTP_TIMEOUT_SECONDS must be a positive number")

        holders_url = source.get(
            "SOLSCAN_TOKEN_HOLDERS_URL", DEFAULT_SOLSCAN_HOLDERS_URL
        ).strip()
        if holders_url and not holders_url.startswith(("http://", "https://")):
            raise ValueError("SOLSCAN_TOKEN_HOLDERS_URL must be an HTTP(S) URL")

        return cls(
            rpc_url=_http_url(source, "SOLANA_RPC_URL", DEFAULT_RPC_URL),
            commitment=commitment,  # type: ignore[arg-type]
            whirlpool_program_id=_pubkey(
                source, "WHIRLPOOL_PROGRAM_ID", ORCA_WHIRLPOOL_PROGRAM_ID
            ),
            whirlpools_config=_pubkey(
                source, "WHIRLPOOLS_CONFIG", ORCA_WHIRLPOOLS_CONFIG.SOLANA_MAINNET
            ),
            token_program_id=_pubkey(source, "TOKEN_PROGRAM_ID", TOKEN_PROGRAM_ID),
            token_2022_program_id=_pubkey(
                source, "TOKEN_2022_PROGRAM_ID", TOKEN_2022_PROGRAM_ID
            ),
            immutable_whirlpool_program_id=_pubkey(
                source,
                "IMMUTABLE_WHIRLPOOL_PROGRAM_ID",
                DEFAULT_IMMUTABLE_WHIRLPOOL_PROGRAM_ID,
            ),
            whirlpool_list_url=_http_url(
                source, "ORCA_WHIRLPOOL_LIST_URL", DEFAULT_ORCA_WHIRLPOOL_LIST_URL
            ),
            token_list_url=_http_url(
                source, "ORCA_TOKEN_LIST_URL", DEFAULT_ORCA_TOKEN_LIST_URL
            ),
            pool_config_url=_http_url(
                source, "ORCA_POOL_CONFIG_URL", DEFAULT_ORCA_POOL_CONFIG_URL
            ),
            solscan_holders_url=holders_url,
            http_timeout_seconds=timeout,
        )
