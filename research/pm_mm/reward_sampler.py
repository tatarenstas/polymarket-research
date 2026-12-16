"""Sample the whole liquidity-reward universe repeatedly: how stable is our reward share?

Every --every seconds: all markets with rate >= --min-rate, their YES books, and our estimated
reward share for a two-sided quote of --capital USD at the touch ("join") and one tick behind
("back1"), against the current book (src/pmresearch/pm_rewards.py). One JSON line per market
per sweep, plus the market metadata once per sweep in meta_<sweep>.json (first sweep only, then
every 6 h). Read-only public endpoints.

Output: data/pm_mm/sampler/<start>/sweeps.jsonl
  {"t", "cid", "rate", "v", "min", "mid", "bb", "ba", "sh_join", "sh_back1", "rw_join", "rw_back1",
   "depth_v": competitor Q_min, "bidv", "askv": shares within v of mid}
Usage: python research/pm_mm/reward_sampler.py --hours 24 --every 300
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import time
from pathlib import Path

from pmresearch.pm_clob import books, reward_markets, session
from pmresearch.pm_rewards import adjusted_mid, competitor_qmin, parse_book, qmin, score, side_q


def est(bids, asks, mid, v, mn, cap, tick, back):
    if not bids or not asks:
        return None
    b, a = bids[0][0] - back * tick, asks[0][0] + back * tick
    if b <= 0 or a >= 1:
        return None
    sh = cap / max(1e-9, 1 - (a - b))
    if sh < mn:
        return 0.0
    ours = qmin(score(v, abs(mid - b) * 100) * sh, score(v, abs(a - mid) * 100) * sh, mid)
    comp = competitor_qmin(side_q(bids, mid, v, mn), side_q(asks, mid, v, mn), mid)
    return ours / (ours + comp) if ours > 0 else 0.0


def sweep(s, args, out, meta_dir, write_meta):
    t = time.time()
    mk = reward_markets(s, args.min_rate)
    yes = {m["condition_id"]: m["tokens"][0]["token_id"] for m in mk if m.get("tokens")}
    bk = books(s, list(yes.values()))
    if write_meta:
        (meta_dir / f"meta_{int(t)}.json").write_text(json.dumps(mk))
    n = 0
    with open(out, "a") as f:
        for m in mk:
            b = bk.get(yes.get(m["condition_id"], ""))
            if not b:
                continue
            v, mn = float(m["rewards_max_spread"]), float(m["rewards_min_size"])
            tick = float(b.get("tick_size") or 0.01)
            bids, asks = parse_book(b)
            mid = adjusted_mid(bids, asks, mn)
            row = {"t": round(t), "cid": m["condition_id"], "rate": m["rate"], "v": v, "min": mn, "mid": mid,
                   "bb": bids[0][0] if bids else None, "ba": asks[0][0] if asks else None}
            if mid is not None:
                sj, sb = est(bids, asks, mid, v, mn, args.capital, tick, 0), est(bids, asks, mid, v, mn, args.capital, tick, 1)
                row.update(sh_join=sj, sh_back1=sb,
                           depth_v=round(competitor_qmin(side_q(bids, mid, v, mn), side_q(asks, mid, v, mn), mid), 1),
                           bidv=round(sum(q for p, q in bids if (mid - p) * 100 < v), 1),
                           askv=round(sum(q for p, q in asks if (p - mid) * 100 < v), 1))
            f.write(json.dumps(row) + "\n")
            n += 1
    return len(mk), n, time.time() - t


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--every", type=float, default=300)
    ap.add_argument("--min-rate", type=float, default=10)
    ap.add_argument("--capital", type=float, default=300)
    ap.add_argument("--out", default="data/pm_mm/sampler")
    args = ap.parse_args()
    d = Path(args.out) / dt.datetime.now(dt.UTC).strftime("%Y%m%dT%H%M%SZ")
    d.mkdir(parents=True, exist_ok=True)
    (d / "config.json").write_text(json.dumps(vars(args)))
    s = session()
    end = time.time() + args.hours * 3600
    last_meta = 0.0
    while time.time() < end:
        t0 = time.time()
        try:
            wm = t0 - last_meta > 6 * 3600
            nm, nr, took = sweep(s, args, d / "sweeps.jsonl", d, wm)
            if wm:
                last_meta = t0
            print(f"{dt.datetime.now(dt.UTC):%m-%d %H:%M:%S} markets {nm} rows {nr} took {took:.0f}s", flush=True)
        except Exception as e:  # keep sampling through transient API errors
            print(f"{dt.datetime.now(dt.UTC):%m-%d %H:%M:%S} error {e!r}", flush=True)
            s = session()
        time.sleep(max(5.0, args.every - (time.time() - t0)))


if __name__ == "__main__":
    main()
