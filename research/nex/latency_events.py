"""Event study on a latency_probe.py capture: after a sharp Binance move, how long until the live
BTC Up/Down 5m Up-token quote moves the same way?

A Binance event = the first trade at which BTC has moved >= --bps within the previous 1000 ms (trade
clock T), events at least 2 s apart. Response = the first Polymarket price_change on the live window's
Up token whose best bid (for an up move) or best ask (for a down move) moves in the move's direction,
within 3 s. Measured on server clocks (Binance T vs Polymarket message timestamp) and on our receive
clock (what a bot in this location sees). Comparable to the pre-Nex study 2607.26245 (median 347 ms
response to large Binance moves, collector clock).

usage: latency_events.py probe.jsonl [--bps 3 5 8]
"""
import argparse
import bisect
import statistics as st

import orjson


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("path")
    ap.add_argument("--bps", type=float, nargs="+", default=[3, 5, 8])
    a = ap.parse_args()
    bn, pm = [], []
    for line in open(a.path, "rb"):
        r = orjson.loads(line)
        if r["k"] == "bn":
            bn.append((r["ts"], r["rt"], r["p"]))
        elif r["k"] == "pm":
            pm.append((r["ts"], r["rt"], r["a"], r["bb"], r["ba"]))
    bn.sort()
    # live Up token per 5-minute slot: the one with the most updates in that slot
    by_slot = {}
    for ts, rt, asset, bb, ba in pm:
        by_slot.setdefault(int(ts) // 300, {}).setdefault(asset, 0)
        by_slot[int(ts) // 300][asset] += 1
    live = {s: max(d, key=d.get) for s, d in by_slot.items()}
    quotes = {}
    for ts, rt, asset, bb, ba in pm:
        if live.get(int(ts) // 300) == asset:
            quotes.setdefault(int(ts) // 300, []).append((ts, rt, bb, ba))
    for s in quotes:
        quotes[s].sort()
    print(f"capture: {len(bn)} Binance trades, {sum(map(len, quotes.values()))} live Up-token quote updates")
    for bps in a.bps:
        events, j, last = [], 0, -9
        for i, (t, rt, p) in enumerate(bn):
            while bn[j][0] < t - 1.0:
                j += 1
            ref = bn[j][2]
            mv = (p / ref - 1) * 1e4
            if abs(mv) >= bps and t - last > 2:
                events.append((t, rt, 1 if mv > 0 else -1))
                last = t
        srv, rcv, miss = [], [], 0
        for t, rt, d in events:
            q = quotes.get(int(t) // 300)
            if not q or t - (int(t) // 300) * 300 < 5 or t - (int(t) // 300) * 300 > 290:
                continue
            k = bisect.bisect_left(q, (t,))
            if k == 0:
                continue
            b0, a0 = q[k - 1][2], q[k - 1][3]
            if not 0.05 < (b0 + a0) / 2 < 0.95:
                continue
            hit = None
            for ts, qrt, bb, ba in q[k:]:
                if ts > t + 3:
                    break
                if (d > 0 and bb > b0) or (d < 0 and ba < a0):
                    hit = (ts, qrt)
                    break
            if hit is None:
                miss += 1
                continue
            srv.append((hit[0] - t) * 1e3)
            rcv.append((hit[1] - rt) * 1e3)

        def q_(xs):
            xs = sorted(xs)
            return " ".join(f"p{p} {xs[int(len(xs) * p / 100)]:6.0f}" for p in (10, 25, 50, 75, 90)) if xs else "-"
        print(f"\nBinance move >= {bps} bps in 1 s: {len(events)} events, {len(srv)} with a same-direction "
              f"Up-quote response within 3 s, {miss} without")
        print(f"  server clocks  (PM ts - Binance T), ms: {q_(srv)}")
        print(f"  receive clocks (our receipt of PM - our receipt of Binance), ms: {q_(rcv)}")
        if srv:
            print(f"  mean server-clock response {st.mean(srv):.0f} ms")


if __name__ == "__main__":
    main()
