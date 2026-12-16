"""Polymarket CLOB fee schedules (post-NEX, checked live on 2026-12-16).

Gamma market objects carry the schedule that applies to a market:

    feeType      "crypto_btc_5m_15m_fees" | "crypto_fees_v2" | ...
    feeSchedule  {"rate": 0.05, "exponent": 1, "takerOnly": true, "rebateRate": 0.2}
    feesEnabled  bool

Taker fee per share at price p is rate * (p * (1 - p)) ** exponent. Makers pay nothing
(takerOnly) and receive rebateRate of the taker fee their fills generated.

Values seen live on 2026-12-16:
    BTC Up/Down 5m/15m             rate 0.05  (1.25c per share at p = 0.50)
    ETH/SOL/XRP Up/Down 5m/15m     rate 0.01  (0.25c per share at p = 0.50)
    both                           rebateRate 0.2, exponent 1, takerOnly

Prefer `FeeSchedule.from_gamma(market)` over the constants: schedules change.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True)
class FeeSchedule:
    rate: float = 0.0
    exponent: float = 1.0
    rebate_rate: float = 0.0
    taker_only: bool = True
    enabled: bool = True

    @classmethod
    def from_gamma(cls, market: dict[str, Any]) -> FeeSchedule:
        """Build from a gamma market dict. Missing schedule or feesEnabled=false -> no fee."""
        fs = market.get("feeSchedule") or {}
        enabled = bool(market.get("feesEnabled", bool(fs)))
        if not fs or not enabled:
            return cls(enabled=False)
        return cls(
            rate=float(fs.get("rate", 0.0)),
            exponent=float(fs.get("exponent", 1.0)),
            rebate_rate=float(fs.get("rebateRate", 0.0)),
            taker_only=bool(fs.get("takerOnly", True)),
        )

    def taker_fee(self, p: float) -> float:
        """Taker fee in USD per share bought or sold at price p."""
        if not self.enabled or p <= 0.0 or p >= 1.0:
            return 0.0
        return self.rate * (p * (1.0 - p)) ** self.exponent

    def maker_rebate(self, p: float) -> float:
        """Maker rebate in USD per share filled at price p (share of the taker fee)."""
        return self.rebate_rate * self.taker_fee(p)

    def taker_fee_frac(self, p: float) -> float:
        """Taker fee as a fraction of notional (fee / p)."""
        return self.taker_fee(p) / p if 0.0 < p < 1.0 else 0.0


BTC_UPDOWN = FeeSchedule(rate=0.05, exponent=1.0, rebate_rate=0.2)
CRYPTO_V2 = FeeSchedule(rate=0.01, exponent=1.0, rebate_rate=0.2)
NO_FEE = FeeSchedule(enabled=False)
