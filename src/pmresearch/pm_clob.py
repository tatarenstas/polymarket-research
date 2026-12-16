"""Read-only helpers for Polymarket's public CLOB REST API and market WS (no auth, no orders).

Post-NEX notes (Polymarket's Rust matching engine, live 2026-12-14):
  * `/ws/market` messages carry `timestamp` (exchange ms). Fan-out lag (receive time minus
    that stamp) is ~16 ms p50 / ~70 ms p99 from Helsinki in quiet hours, but it rises to
    ~200 ms during CEX moves and stayed at 4-5 s p95 during the 2026-12-15 00:00-03:15 UTC
    incident, when the server closed sockets with 1013 "server delivery lag, please
    reconnect". The engine itself kept matching, so a client trusting a stale feed acts on
    quotes that no longer exist. `FeedLag` measures this; pull quotes while it is stale.
  * CLOB `/prices-history` is retired (HTTP 410); use data-api `/v2/prices-history`
    (`token_id`, `start`, `end`, `bucket_seconds`).
  * Fees: see pmresearch.pm_fees (read gamma `feeSchedule`).
"""

from __future__ import annotations

import datetime as dt
import time
from collections import deque

import requests

API = "https://clob.polymarket.com"
WS_MARKET = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
# close codes after which reconnecting at once is right (server restart / delivery lag)
WS_FAST_RECONNECT = {1001, 1012, 1013}


def exch_lag_ms(event: dict, rx_s: float) -> float | None:
    """Receive time minus the exchange `timestamp` of a live WS event, in ms. None for unstamped
    events and for `book` snapshots: the snapshot sent on subscribe carries the time of the
    book's last change, which in a quiet market can be minutes old."""
    if event.get("event_type") == "book":
        return None
    ts = event.get("timestamp")
    try:
        return rx_s * 1000.0 - float(ts) if ts is not None else None
    except (TypeError, ValueError):
        return None


class FeedLag:
    """Rolling fan-out lag of the public market WS. `stale()` is True while the `q`-quantile of
    the lag over the last `window_s` seconds exceeds `threshold_ms`. Note that it compares our
    clock with the exchange clock, so keep the host NTP-synced.

    Keep one per market: in the 2026-12-15 incident the feed-wide median stayed ~20 ms while
    20-40% of messages were 1-5 s late, concentrated in some markets (28 of our 114 had most
    of their messages late, 57 had almost none) and in bursts. A feed-wide median gate
    would never have fired."""

    def __init__(self, threshold_ms: float = 1000.0, window_s: float = 5.0, q: float = 0.5) -> None:
        self.threshold_ms = threshold_ms
        self.window_s = window_s
        self.q = q
        self.obs: deque[tuple[float, float]] = deque()
        self.all: deque[float] = deque(maxlen=20000)

    def observe(self, lag_ms: float, now: float) -> None:
        self.obs.append((now, lag_ms))
        self.all.append(lag_ms)
        while self.obs and now - self.obs[0][0] > self.window_s:
            self.obs.popleft()

    def stale(self, now: float) -> bool:
        while self.obs and now - self.obs[0][0] > self.window_s:
            self.obs.popleft()
        if not self.obs:
            return False
        v = sorted(x for _, x in self.obs)
        return v[min(len(v) - 1, int(len(v) * self.q))] > self.threshold_ms

    def summary(self) -> str:
        if not self.all:
            return "lag n/a"
        v = sorted(self.all)
        return f"lag p50 {v[len(v) // 2]:.0f} p99 {v[int(len(v) * 0.99)]:.0f} ms"


def session() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = "curl/8.7.1"  # the default python UA gets 403 on some endpoints
    return s


def reward_markets(s: requests.Session, min_rate: float) -> list[dict]:
    """Markets with liquidity rewards, highest daily rate first, down to `min_rate` $/day.
    Adds m["rate"] = sum of rewards_config rate_per_day."""
    out, cur = [], None
    while True:
        q = {"page_size": 500, "order_by": "rate_per_day", "position": "DESC"}
        if cur:
            q["next_cursor"] = cur
        j = s.get(f"{API}/rewards/markets/multi", params=q, timeout=30).json()
        d = j.get("data") or []
        for m in d:
            m["rate"] = sum(c["rate_per_day"] for c in m.get("rewards_config") or [])
        out += [m for m in d if m["rate"] >= min_rate]
        cur = j.get("next_cursor")
        if not d or not cur or cur == "LTE=" or d[-1]["rate"] < min_rate:
            return out


def books(s: requests.Session, token_ids: list[str]) -> dict[str, dict]:
    """Batch order books keyed by token id (100 per request, 3 tries each)."""
    res = {}
    for i in range(0, len(token_ids), 100):
        chunk = token_ids[i:i + 100]
        for a in range(3):
            try:
                r = s.post(f"{API}/books", json=[{"token_id": t} for t in chunk], timeout=30)
                for b in r.json():
                    res[b["asset_id"]] = b
                break
            except Exception:
                time.sleep(1 + a)
    return res


def days_left(end_date: str | None, now: dt.datetime) -> float | None:
    if not end_date:
        return None
    try:
        end = dt.datetime.fromisoformat(end_date.replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    if end.tzinfo is None:
        end = end.replace(tzinfo=dt.UTC)
    return (end - now).total_seconds() / 86400
