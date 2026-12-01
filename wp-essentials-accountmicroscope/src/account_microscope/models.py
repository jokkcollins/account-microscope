from __future__ import annotations

import base64
from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class AccountSnapshot:
    pubkey: str
    owner: str
    lamports: int
    executable: bool
    rent_epoch: int
    data: bytes
    slot: int | None = None

    def to_json(self, include_slot: bool = True) -> dict[str, Any]:
        account = {
            "pubkey": self.pubkey,
            "account": {
                "executable": self.executable,
                "lamports": self.lamports,
                "owner": self.owner,
                "rentEpoch": self.rent_epoch,
                "data": [base64.b64encode(self.data).decode("ascii"), "base64"],
            },
        }
        if include_slot and self.slot is not None:
            account["slotContext"] = self.slot
        return account
