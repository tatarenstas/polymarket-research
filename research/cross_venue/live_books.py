"""Live sampler: synchronous top-of-book for BTC Up/Down 5m on Polymarket US and Polymarket.

Every --every seconds, reads both public order books for the current 5-minute window and
logs the executable cross-venue cost of a "box": buy Up on one venue + Down on the other.
  A = intl Up ask + US Down ask      (US Down ask = 1 - US Up best bid)
  B = US Up ask   + intl Down ask    (intl Down ask = 1 - intl Up best bid)
A box costing < 1 pays 1 if both venues settle the same way (2 or 0 if they disagree).
Sizes are the shares available at the best level on both legs (min of the two).

The public US gateway is behind a 30 s Cloudflare cache (cache-control max-age=30), so a
US book can be up to 30 s old; us_cache_age (the `age` header) records that. Real-time US
data needs the authenticated WebSocket.

Read-only, public endpoints, no orders.
Usage: uv run python research/cross_venue/live_books.py --minutes 60
Output: data/cross_venue/live_<UTC>.jsonl (one line per sample).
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
CLOB = "https://clob.polymarket.com/book"
STEP = 300


def sess() -> requests.Session:
    s = requests.Session()
    s.headers["User-Agent"] = "curl/8.7.1"
    return s


def us_book(s, start: int):
    slug = "cpc-btc-updown-5m-" + dt.datetime.fromtimestamp(start, dt.UTC).strftime("%Y-%m-%d-%H%Mz")
    r = s.get(f"{US}/v1/markets/{slug}/book", timeout=5)
    d = r.json()["marketData"]
    bids = sorted(((float(x["px"]["value"]), float(x["qty"])) for x in d.get("bids") or []), reverse=True)
    asks = sorted((float(x["px"]["value"]), float(x["qty"])) for x in d.get("offers") or [])
    return bids, asks, int(r.headers.get("age") or 0)


def intl_book(s, tok: str):
    d = s.get(CLOB, params={"token_id": tok}, timeout=5).json()
    bids = sorted(((float(x["price"]), float(x["size"])) for x in d.get("bids") or []), reverse=True)
    asks = sorted((float(x["price"]), float(x["size"])) for x in d.get("asks") or [])
    return bids, asks, d.get("timestamp")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=60)
    ap.add_argument("--every", type=float, default=2.0)
    args = ap.parse_args()
    out = Path("data/cross_venue")
    out.mkdir(parents=True, exist_ok=True)
    f = (out / f"live_{dt.datetime.now(dt.UTC):%Y%m%dT%H%M}.jsonl").open("a")
    su, si = sess(), sess()
    tokens: dict[int, str] = {}
    stop = time.time() + args.minutes * 60
    ex = ThreadPoolExecutor(2)
    n = 0
    while time.time() < stop:
        t = time.time()
        start = int(t) // STEP * STEP
        try:
            if start not in tokens:
                e = si.get(GAMMA, params={"slug": f"btc-updown-5m-{start}"}, timeout=10).json()
                tokens[start] = json.loads(e[0]["markets"][0]["clobTokenIds"])[0]
            fu = ex.submit(us_book, su, start)
            fi = ex.submit(intl_book, si, tokens[start])
            (ub, ua, uts), (ib, ia, its) = fu.result(), fi.result()
            row = {"t": round(t, 2), "start": start, "us_cache_age": uts, "intl_ts": its,
                   "us_bid": ub[:1] and ub[0], "us_ask": ua[:1] and ua[0],
                   "intl_bid": ib[:1] and ib[0], "intl_ask": ia[:1] and ia[0]}
            if ia and ub:
                row["A"] = round(ia[0][0] + 1 - ub[0][0], 4)
                row["A_size"] = min(ia[0][1], ub[0][1])
            if ua and ib:
                row["B"] = round(ua[0][0] + 1 - ib[0][0], 4)
                row["B_size"] = min(ua[0][1], ib[0][1])
            f.write(json.dumps(row) + "\n")
            f.flush()
            n += 1
        except Exception as exc:  # noqa: BLE001 - keep sampling through transient errors
            f.write(json.dumps({"t": round(t, 2), "err": str(exc)[:200]}) + "\n")
        time.sleep(max(0.0, args.every - (time.time() - t)))
    print(f"{n} samples")


if __name__ == "__main__":
    main()
