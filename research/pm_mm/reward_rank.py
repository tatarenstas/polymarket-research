"""Rank liquidity-reward markets by reward minus historical adverse selection, with risk flags.

Inputs (from reward_sampler.py and reward_history.py):
  data/pm_mm/sampler/<run>/sweeps.jsonl + meta_*.json   reward share of a --capital quote, per sweep
  data/pm_mm/history/trades_<cid>.json.gz               last 30 days of taker trades, YES axis

Per market:
  reward/day   = rate * median share over sweeps (join at touch, and one tick behind)
  share_stab   = fraction of sweeps where share >= half the median (competition stability)
  taker $/day  over the observed history (<= 30 days)
  mo1h, mo24h  = passive maker markout per $ of maker capital: the maker is on the other side of
                 every taker trade, PnL = -d * (p(t+h) - p), p(t+h) = first trade at or after t+h,
                 else the current mid; capital = p if the maker is long YES, else 1 - p
  jumps        = hours with a >= 10c move of the last trade price within the hour (30 days)
  max24        = largest 24 h move of the YES price (c)
  worst_day    = worst day of maker 24 h markout PnL as % of that day's maker capital
  our fills    = taker $/day * our share of the quoted depth within v: sh / (sh + mean(bidv, askv))
  loss/day     = our fills * (-mo24h)  (negative = we earn on fills)
  net %/day    = (reward/day - loss/day) / capital
A market is "working" when: days left >= --min-days, mid in [0.10, 0.90], share_stab >= 0.7,
jumps <= 1, max24 <= 15c, mo24h > -2%, net %/day > 0, enough sweeps.
Usage: python research/pm_mm/reward_rank.py [--capital 300] [--mode back1]
"""

from __future__ import annotations

import argparse
import bisect
import datetime as dt
import glob
import gzip
import json
import statistics as st
import time
from collections import defaultdict
from pathlib import Path


def days_left(end, now):
    if not end:
        return None
    try:
        e = dt.datetime.fromisoformat(end.replace(" ", "T").replace("Z", "+00:00"))
    except ValueError:
        return None
    if e.tzinfo is None:
        e = e.replace(tzinfo=dt.UTC)
    return (e - now).total_seconds() / 86400


def markouts(tr, mid_now, now):
    ts = [r[0] for r in tr]
    res = {}
    for h in (3600, 86400):
        pnl = cap = 0.0
        day = defaultdict(lambda: [0.0, 0.0])
        for t, p, d, sz in tr:
            j = bisect.bisect_left(ts, t + h)
            if j < len(tr):
                ph = tr[j][1]
            elif mid_now is not None and now - t >= 600:
                ph = mid_now
            else:
                continue
            c = sz * (p if d == -1 else 1 - p)
            x = -d * (ph - p) * sz
            pnl += x
            cap += c
            if h == 86400:
                k = int(t // 86400)
                day[k][0] += x
                day[k][1] += c
        res[h] = pnl / cap if cap else None
        if h == 86400:
            res["worst_day"] = min((a / c for a, c in day.values() if c > 50), default=None)
            res["pos_days"] = (sum(a > 0 for a, c in day.values() if c > 50) / max(1, sum(c > 50 for a, c in day.values())))
    return res


def jumps(tr):
    if len(tr) < 2:
        return 0, 0.0
    hourly = {}
    for t, p, d, sz in tr:
        hourly[int(t // 3600)] = p
    hs = sorted(hourly)
    filled, last = {}, None
    for h in range(hs[0], hs[-1] + 1):
        last = hourly.get(h, last)
        filled[h] = last
    j = sum(abs(filled[h] - filled[h - 1]) >= 0.10 for h in filled if h - 1 in filled)
    m24 = max((abs(filled[h] - filled[h - 24]) for h in filled if h - 24 in filled), default=0.0)
    return j, m24 * 100


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--capital", type=float, default=300)
    ap.add_argument("--mode", default="back1", choices=["join", "back1"])
    ap.add_argument("--min-days", type=float, default=7)
    ap.add_argument("--top", type=int, default=40)
    ap.add_argument("--out", default="data/pm_mm/rank.json")
    args = ap.parse_args()
    run = sorted(glob.glob("data/pm_mm/sampler/*/"))[-1]
    meta = {m["condition_id"]: m for m in json.load(open(sorted(glob.glob(run + "meta_*.json"))[-1]))}
    sw = defaultdict(list)
    for line in open(run + "sweeps.jsonl"):
        r = json.loads(line)
        sw[r["cid"]].append(r)
    nsweeps = len({r["t"] for v in sw.values() for r in v})
    now_dt = dt.datetime.now(dt.UTC)
    now = time.time()
    key = "sh_" + args.mode
    rows = []
    for cid, m in meta.items():
        f = Path(f"data/pm_mm/history/trades_{cid}.json.gz")
        if not f.exists() or not sw.get(cid):
            continue
        s = sw[cid]
        shares = [r.get(key) or 0.0 for r in s]
        med = st.median(shares)
        stab = sum(x >= 0.5 * med for x in shares) / len(shares) if med > 0 else 0.0
        last = s[-1]
        mid = last.get("mid")
        tr = json.load(gzip.open(f, "rt"))
        span = max(1.0, min(30.0, (now - tr[0][0]) / 86400)) if tr else 30.0
        taker = sum(sz * (p if d == 1 else 1 - p) for t, p, d, sz in tr) / span
        mo = markouts(tr, mid, now) if tr else {3600: None, 86400: None, "worst_day": None, "pos_days": None}
        jn, m24 = jumps(tr)
        sh_q = args.capital / max(0.05, 1 - ((last.get("ba") or 1) - (last.get("bb") or 0)))
        depth = st.median([((r.get("bidv") or 0) + (r.get("askv") or 0)) / 2 for r in s])
        fshare = sh_q / (sh_q + depth) if args.mode == "join" else 0.5 * sh_q / (sh_q + depth)
        fills = taker * fshare
        loss = -(mo[86400] or 0.0) * fills
        rew = m["rate"] * med
        rows.append({
            "cid": cid, "q": m["question"], "event": m.get("event_slug"), "rate": m["rate"],
            "v": m["rewards_max_spread"], "min": m["rewards_min_size"], "mid": mid,
            "days_left": days_left(m.get("end_date"), now_dt), "since": (m.get("rewards_config") or [{}])[0].get("start_date"),
            "share": med, "stab": stab, "rew": rew, "taker": taker, "span": span, "mo1h": mo[3600], "mo24": mo[86400],
            "worst_day": mo["worst_day"], "pos_days": mo["pos_days"], "jumps": jn, "max24": m24,
            "fills": fills, "loss": loss, "net": rew - loss, "net_pct": (rew - loss) / args.capital * 100,
            "n_sweeps": len(s),
        })

    def working(r):
        return (r["days_left"] is not None and r["days_left"] >= args.min_days and r["mid"] is not None
                and 0.10 <= r["mid"] <= 0.90 and r["stab"] >= 0.7 and r["jumps"] <= 1 and r["max24"] <= 15
                and (r["mo24"] is None or r["mo24"] > -0.02) and r["net"] > 0 and r["n_sweeps"] >= 0.8 * nsweeps)

    for r in rows:
        r["working"] = working(r)
    Path(args.out).write_text(json.dumps(rows))
    W = sorted((r for r in rows if r["working"]), key=lambda r: -r["net"])
    print(f"sampler {run} sweeps {nsweeps}; markets ranked {len(rows)}; mode {args.mode}, ${args.capital:.0f} per market")
    print(f"working: {len(W)} markets, reward ${sum(r['rew'] for r in W):,.0f}/day, net ${sum(r['net'] for r in W):,.0f}/day "
          f"on ${args.capital * len(W):,.0f} ({sum(r['net'] for r in W) / max(1, args.capital * len(W)) * 100:.2f}%/day)")
    fails = defaultdict(int)
    for r in rows:
        if r["working"]:
            continue
        if r["days_left"] is None or r["days_left"] < args.min_days:
            fails["days_left<min"] += 1
        elif r["mid"] is None or not 0.10 <= r["mid"] <= 0.90:
            fails["mid outside 0.10-0.90"] += 1
        elif r["stab"] < 0.7:
            fails["share unstable"] += 1
        elif r["jumps"] > 1 or r["max24"] > 15:
            fails["jumpy"] += 1
        elif r["mo24"] is not None and r["mo24"] <= -0.02:
            fails["toxic flow"] += 1
        elif r["net"] <= 0:
            fails["net<=0"] += 1
        else:
            fails["too few sweeps"] += 1
    print("excluded:", dict(fails))
    hdr = f"{'net$/d':>7}{'%/d':>6}{'rew$':>6}{'loss$':>6}{'share':>6}{'stab':>5}{'pool':>5}{'mid':>5}{'days':>5}{'tk$/d':>7}{'mo24':>7}{'worst':>7}{'jmp':>4}{'mx24':>5}  question"
    print(hdr)
    for r in W[: args.top]:
        print(f"{r['net']:>7.2f}{r['net_pct']:>6.2f}{r['rew']:>6.1f}{r['loss']:>6.1f}{r['share']:>6.0%}{r['stab']:>5.0%}{r['rate']:>5.0f}"
              f"{r['mid']:>5.2f}{r['days_left']:>5.0f}{r['taker']:>7.0f}{(r['mo24'] or 0):>+7.1%}{(r['worst_day'] or 0):>+7.1%}{r['jumps']:>4}{r['max24']:>5.0f}  {r['q'][:58]}")


if __name__ == "__main__":
    main()
