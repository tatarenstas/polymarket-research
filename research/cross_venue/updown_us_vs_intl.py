"""BTC Up/Down 5m: Polymarket US vs Polymarket (international), same windows.

Question: when the two venues price the same 5-minute window differently, is that an
arbitrage (buy Up on one, Down on the other, for < $1 total), and what does it earn after
fees and after the two venues settling differently?

Data (public, read-only, no auth):
  * Polymarket US gateway  `cpc-btc-updown-5m-YYYY-MM-DD-HHMMz`
      - /v1/market/slug/{slug}: assetPriceTerms.priceToBeat / settlementPrice (CF BRTI,
        60 s average), status, feeCoefficient;
      - /v1/markets/{slug}/bbo: sharesTraded;
      - /v1/price-history (fidelity 1): per-minute longPrice = Up best ask,
        shortPrice = 1 - Up best bid = Down ask. Executable top-of-book prices.
  * Polymarket (international)  `btc-updown-5m-{unix_start}`
      - Gamma events: eventMetadata.priceToBeat / finalPrice (Chainlink BTC/USD stream),
        outcomePrices, volume, Up token;
      - data-api /v2/prices-history (60 s buckets): per-minute Up price. This is a mid / last price,
        not an ask: the script adds an assumed half-spread (--intl-half-spread).

Usage: uv run python research/cross_venue/updown_us_vs_intl.py --days 7
Output: data/cross_venue/updown_us_intl_<UTC>.json (raw per-window rows) + printed stats.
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
HIST = "https://data-api.polymarket.com/v2/prices-history"
STEP = 300


def sess() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = "curl/8.7.1"
    return s


def get(s: requests.Session, url: str, params: dict | None = None):
    for a in range(5):
        try:
            r = s.get(url, params=params, timeout=20)
            if r.status_code == 429:
                time.sleep(1 + 2 * a)
                continue
            if r.status_code == 404:
                return None
            return r.json()
        except Exception:  # noqa: BLE001 - retry on network errors
            time.sleep(1 + a)
    return None


def us_slug(start: int) -> str:
    return "cpc-btc-updown-5m-" + dt.datetime.fromtimestamp(start, dt.UTC).strftime("%Y-%m-%d-%H%Mz")


def fetch_us(s, start: int) -> dict | None:
    slug = us_slug(start)
    j = get(s, f"{US}/v1/market/slug/{slug}")
    if not j or "market" not in j:
        return None
    m = j["market"]
    a = m.get("assetPriceTerms") or {}
    ptb, fin = a.get("priceToBeat"), a.get("settlementPrice")
    if m.get("status") != "MARKET_STATUS_RESOLVED" or not ptb or not fin:
        return None
    strike, final = float(ptb["value"]), float(fin["value"])
    h = get(s, f"{US}/v1/price-history", {"symbol": slug, "fidelity": 1,
                                          "timestamp.startTimestamp": start - 60,
                                          "timestamp.endTimestamp": start + STEP}) or {}
    bbo = (get(s, f"{US}/v1/markets/{slug}/bbo") or {}).get("marketData") or {}
    return {
        "strike": strike, "final": final, "up_won": final >= strike,
        "fee_coef": m.get("feeCoefficient"),
        "shares": float(bbo.get("sharesTraded") or 0),
        "hist": {int(x["timestamp"]): (x.get("longPrice"), x.get("shortPrice")) for x in h.get("history", [])},
    }


def fetch_intl(s, start: int) -> dict | None:
    j = get(s, GAMMA, {"slug": f"btc-updown-5m-{start}"})
    if not j:
        return None
    e = j[0]
    m = e["markets"][0]
    if not m.get("closed"):
        return None
    md = e.get("eventMetadata") or {}
    out = json.loads(m["outcomePrices"])
    tok = json.loads(m["clobTokenIds"])[0]
    fs = m.get("feeSchedule") or {}
    h = get(s, HIST, {"token_id": tok, "start": start - 60, "end": start + STEP, "bucket_seconds": 60}) or {}
    return {
        "strike": md.get("priceToBeat"), "final": md.get("finalPrice"),
        "up_won": float(out[0]) > 0.5, "volume": float(m.get("volume") or 0),
        "fee_rate": fs.get("rate"), "fee_exp": fs.get("exponent"),
        "hist": {int(x["timestamp"]): x["price"] for x in h.get("data", [])},
    }


def fetch(start: int) -> dict | None:
    s = sess()
    u, i = fetch_us(s, start), fetch_intl(s, start)
    if not u or not i:
        return {"start": start, "us": bool(u), "intl": bool(i)} if (u or i) else None
    return {"start": start, "us": u, "intl": i}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=7)
    ap.add_argument("--workers", type=int, default=6)
    args = ap.parse_args()
    now = int(time.time())
    t0 = now - int(args.days * 86400)
    starts = list(range((t0 // STEP + 1) * STEP, now - 2 * STEP, STEP))
    print(f"fetching {len(starts)} windows ...", flush=True)
    rows = []
    with ThreadPoolExecutor(args.workers) as ex:
        for k, r in enumerate(ex.map(fetch, starts), 1):
            if r:
                rows.append(r)
            if k % 200 == 0:
                print(f"  {k}/{len(starts)}", flush=True)
    out = Path("data/cross_venue")
    out.mkdir(parents=True, exist_ok=True)
    f = out / f"updown_us_intl_{dt.datetime.now(dt.UTC):%Y%m%dT%H%M}.json"
    f.write_text(json.dumps(rows))
    both = sum(1 for r in rows if isinstance(r.get("us"), dict))
    print(f"saved {len(rows)} rows ({both} with both venues) -> {f}")


if __name__ == "__main__":
    main()
