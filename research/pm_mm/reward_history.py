"""Last --days of taker trades for every liquidity-reward market (rate >= --min-rate), from the
latest reward_sampler meta file. Read-only: data-api v2 /trades (newest first, paginated until
older than the window or --max-pages).

Output: data/pm_mm/history/trades_<cid>.json.gz  [[ts, yes_price, d_yes, size], ...] oldest first,
  where d_yes = +1 if the taker bought YES (or sold NO), -1 otherwise, and yes_price is the trade
  price on the YES axis.
Usage: python research/pm_mm/reward_history.py --days 30 --min-rate 20
"""

from __future__ import annotations

import argparse
import glob
import gzip
import json
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

API = "https://data-api.polymarket.com/v2/trades"


def fetch(cid: str, since: float, max_pages: int, out: Path) -> tuple[str, int, bool]:
    f = out / f"trades_{cid}.json.gz"
    if f.exists():
        return cid, -1, False
    s = requests.Session()
    s.headers["User-Agent"] = "curl/8.7.1"
    rows, cur, capped = [], None, False
    for page in range(max_pages):
        q = {"condition": cid, "taker_only": "true", "limit": 1000}
        if cur:
            q["cursor"] = cur
        j = None
        for a in range(5):
            try:
                j = s.get(API, params=q, timeout=60).json()
                break
            except Exception:
                time.sleep(1.5 * (a + 1))
        if j is None:
            return cid, -2, False
        d = j.get("data") or []
        for t in d:
            if t["timestamp"] < since:
                continue
            yes = t["outcome_index"] == 0
            buy = t["side"] == "BUY"
            rows.append([t["timestamp"], t["price"] if yes else round(1 - t["price"], 6),
                         1 if buy == yes else -1, t["size"]])
        pg = j.get("pagination") or {}
        if not d or d[-1]["timestamp"] < since or not pg.get("has_more"):
            break
        cur = pg["next_cursor"]
    else:
        capped = True
    rows.sort()
    with gzip.open(f, "wt") as g:
        json.dump(rows, g)
    return cid, len(rows), capped


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--days", type=float, default=30)
    ap.add_argument("--min-rate", type=float, default=20)
    ap.add_argument("--max-pages", type=int, default=40)
    ap.add_argument("--out", default="data/pm_mm/history")
    args = ap.parse_args()
    meta = sorted(glob.glob("data/pm_mm/sampler/*/meta_*.json"))[-1]
    mk = [m for m in json.load(open(meta)) if m["rate"] >= args.min_rate]
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    since = time.time() - args.days * 86400
    print(f"{len(mk)} markets from {meta}", flush=True)
    with ThreadPoolExecutor(8) as ex:
        for i, (cid, n, capped) in enumerate(ex.map(lambda m: fetch(m["condition_id"], since, args.max_pages, out), mk)):
            if i % 100 == 0 or capped:
                print(f"{time.strftime('%H:%M:%S')} {i} {cid[:10]} trades {n}{' CAPPED' if capped else ''}", flush=True)
    print("DONE", flush=True)


if __name__ == "__main__":
    main()
