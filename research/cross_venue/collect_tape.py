"""Collector v2: BTC Up/Down 5m, Polymarket US minute snapshots + Polymarket trade tape.

Per window (both venues resolved) it stores:
  * US: strike, final, outcome, sharesTraded, feeCoefficient and per-minute top of book.
    A US price-history point labelled t is the book at the END of minute [t, t+60), so it is
    stored keyed by the snapshot time tau = t + 60 (seconds from window start):
    up_ask = longPrice, down_ask = shortPrice.
  * Polymarket: strike, final, outcome, volume, fee rate, and every trade within
    +-WIN seconds of each US snapshot, normalised to the taker's economic direction:
      ("U", t, price, size): someone bought Up at `price` (taker BUY Up, or taker SELL Down at 1-price);
      ("D", t, price, size): someone bought Down at `price`.
    A taker fill at price p of size q shows that liquidity of q shares at <= p existed then.
    (Checked: taker buy-Up-equivalent prices sit ~1 tick above sell-equivalents.)

One JSON file per UTC day in data/cross_venue/tape/; finished days are skipped, so the run
can be interrupted and resumed. Read-only public endpoints.

Usage: uv run python research/cross_venue/collect_tape.py --days 45 --workers 10
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

US = "https://gateway.polymarket.us"
GAMMA = "https://gamma-api.polymarket.com/events"
TRADES = "https://data-api.polymarket.com/v2/trades"
STEP = 300
WIN = 15  # seconds of tape kept around each US snapshot
OUT = Path("data/cross_venue/tape")


def sess() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = "curl/8.7.1"
    return s


def get(s, url, params=None):
    for a in range(6):
        try:
            r = s.get(url, params=params, timeout=20)
            if r.status_code == 429 or r.status_code >= 500:
                time.sleep(1 + 2 * a)
                continue
            if r.status_code == 404:
                return None
            return r.json()
        except Exception:  # noqa: BLE001 - retry on network errors
            time.sleep(1 + a)
    raise RuntimeError(f"failed: {url} {params}")


def us_part(s, start):
    slug = "cpc-btc-updown-5m-" + dt.datetime.fromtimestamp(start, dt.UTC).strftime("%Y-%m-%d-%H%Mz")
    j = get(s, f"{US}/v1/market/slug/{slug}")
    m = (j or {}).get("market")
    if not m:
        return None
    a = m.get("assetPriceTerms") or {}
    if m.get("status") != "MARKET_STATUS_RESOLVED" or not a.get("priceToBeat") or not a.get("settlementPrice"):
        return None
    strike, final = float(a["priceToBeat"]["value"]), float(a["settlementPrice"]["value"])
    h = get(s, f"{US}/v1/price-history", {"symbol": slug, "fidelity": 1,
                                         "timestamp.startTimestamp": start - 60,
                                         "timestamp.endTimestamp": start + STEP}) or {}
    snaps = {}
    for x in h.get("history", []):
        tau = int(x["timestamp"]) + 60 - start
        if 0 <= tau < STEP and x.get("longPrice") is not None and x.get("shortPrice") is not None:
            snaps[tau] = (x["longPrice"], x["shortPrice"])
    bbo = (get(s, f"{US}/v1/markets/{slug}/bbo") or {}).get("marketData") or {}
    return {"strike": strike, "final": final, "up_won": final >= strike, "fee_coef": m.get("feeCoefficient"),
            "shares": float(bbo.get("sharesTraded") or 0), "snaps": snaps}


def intl_part(s, start, taus):
    j = get(s, GAMMA, {"slug": f"btc-updown-5m-{start}"})
    if not j:
        return None
    e = j[0]
    m = e["markets"][0]
    if not m.get("closed"):
        return None
    md = e.get("eventMetadata") or {}
    up_tok = json.loads(m["clobTokenIds"])[0]
    lo, hi = start + min(taus) - WIN, start + max(taus) + WIN
    tape, cur = [], None
    while True:
        p = {"condition_id": m["conditionId"], "limit": 1000}
        if cur:
            p["cursor"] = cur
        r = get(s, TRADES, p) or {}
        d = r.get("data") or []
        for x in d:
            t = x["timestamp"]
            if not lo <= t <= hi or not any(abs(t - start - k) <= WIN for k in taus):
                continue
            is_up, buy = x["token_id"] == up_tok, x["side"] == "BUY"
            pr = x["price"]
            if is_up == buy:  # bought Up, or sold Down (= Up at 1-price)
                tape.append(("U", t - start, round(pr if is_up else 1 - pr, 4), x["size"]))
            else:
                tape.append(("D", t - start, round(1 - pr if is_up else pr, 4), x["size"]))
        cur = (r.get("pagination") or {}).get("next_cursor")
        # trades come newest first: stop once past the earliest time we need
        if not cur or not d or d[-1]["timestamp"] < lo:
            break
    fs = m.get("feeSchedule") or {}
    return {"strike": md.get("priceToBeat"), "final": md.get("finalPrice"),
            "up_won": float(json.loads(m["outcomePrices"])[0]) > 0.5, "volume": float(m.get("volume") or 0),
            "fee_rate": fs.get("rate"), "tape": tape}


def window(start):
    s = sess()
    try:
        u = us_part(s, start)
        if not u or not u["snaps"]:
            return {"start": start, "skip": "us"}
        i = intl_part(s, start, list(u["snaps"]))
        if not i:
            return {"start": start, "skip": "intl"}
        return {"start": start, "us": u, "intl": i}
    except RuntimeError as exc:
        return {"start": start, "skip": f"error {exc}"[:200]}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=int, default=45)
    ap.add_argument("--workers", type=int, default=10)
    args = ap.parse_args()
    OUT.mkdir(parents=True, exist_ok=True)
    today = dt.datetime.now(dt.UTC).date()
    with ThreadPoolExecutor(args.workers) as ex:
        for k in range(args.days, 0, -1):  # full past days only, oldest first
            day = today - dt.timedelta(days=k)
            f = OUT / f"{day}.json"
            if f.exists():
                continue
            t0 = int(dt.datetime(day.year, day.month, day.day, tzinfo=dt.UTC).timestamp())
            t = time.time()
            rows = list(ex.map(window, range(t0, t0 + 86400, STEP)))
            ok = sum("us" in r for r in rows)
            if ok == 0 and all(r.get("skip") == "us" for r in rows):
                print(f"{day}: no US markets", flush=True)
            f.write_text(json.dumps(rows))
            print(f"{day}: {ok}/288 windows, {time.time() - t:.0f}s", flush=True)


if __name__ == "__main__":
    main()
