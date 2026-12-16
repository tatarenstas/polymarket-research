"""Statistics for BTC Up/Down 5m, Polymarket US vs Polymarket.

Reads the latest data/cross_venue/updown_us_intl_*.json (from updown_us_vs_intl.py) and,
if present, the latest live_*.jsonl (from live_books.py).

Historical part (per-minute prices; NOT synchronous order books):
  * settlement agreement between the venues (BRTI vs Chainlink, different strikes);
  * the minute-level "box" cost: US ask on one side + intl price (+ half-spread) on the other;
  * realised P&L of buying every box cheaper than a threshold, before and after fees.
Fees: US  Θ·p·(1-p) per share (Θ = market feeCoefficient, 0.11 web tier; --us-theta to override);
      intl rate·p·(1-p) per share (feeSchedule rate 0.05, exponent 1, taker only).

Usage: uv run python research/cross_venue/analyze.py [--intl-half-spread 0.005]
"""

from __future__ import annotations

import argparse
import glob
import json
import statistics as st
from collections import Counter


def fee_us(p: float, theta: float) -> float:
    return theta * p * (1 - p)


def fee_intl(p: float, rate: float) -> float:
    return rate * p * (1 - p)


def best_lag(rows) -> int:
    """Intl bucket timestamps may be shifted against US samples; pick the shift (s) with
    the smallest mean |US mid - intl price|."""
    res = {}
    for lag in (-60, 0, 60):
        d = []
        for r in rows:
            for t, (la, sa) in r["us"]["hist"].items():
                p = r["intl"]["hist"].get(str(int(t) + lag))
                if p is not None and la is not None and sa is not None:
                    d.append(abs((la + 1 - sa) / 2 - p))
        res[lag] = st.mean(d) if d else 9
    print("alignment: mean |US mid - intl| by intl shift:", {k: round(v, 4) for k, v in res.items()})
    return min(res, key=res.get)


def hist_stats(rows, hs: float, us_theta: float | None) -> None:
    both = [r for r in rows if isinstance(r.get("us"), dict)]
    only = Counter(("us" if r.get("us") else "intl") for r in rows if not isinstance(r.get("us"), dict))
    print(f"\nwindows with both venues resolved: {len(both)}   (only one venue: {dict(only)})")
    if not both:
        return
    dis = [r for r in both if r["us"]["up_won"] != r["intl"]["up_won"]]
    print(f"settled DIFFERENTLY: {len(dis)} / {len(both)} = {len(dis) / len(both):.2%}")
    ds = [abs(r["us"]["strike"] - r["intl"]["strike"]) for r in both if r["intl"]["strike"]]
    if ds:
        print(f"|strike US - strike intl|, $: median {st.median(ds):.2f}, p90 {sorted(ds)[int(.9 * len(ds))]:.2f}, max {max(ds):.2f}")
    moves = [abs(r["us"]["final"] - r["us"]["strike"]) for r in dis]
    if moves:
        print(f"  in disagreeing windows |US move| $: median {st.median(moves):.2f}, max {max(moves):.2f}")
    print(f"volume per window: US shares median {st.median(r['us']['shares'] for r in both):,.0f}, "
          f"intl $ median {st.median(r['intl']['volume'] for r in both):,.0f}")

    best_lag(both)  # diagnostic only
    # Checked against the intl trade tape (data-api /v2/trades): an intl 60 s bucket labelled t
    # is the price at t, while a US price-history point labelled t is the price at the END of
    # minute [t, t+60). Simultaneous pairs are therefore US[t] <-> intl[t+60].
    lag = 60
    boxes = []  # (cost, payoff, fees, minute_in_window)
    for r in both:
        u, i = r["us"], r["intl"]
        theta = us_theta if us_theta is not None else (u["fee_coef"] or 0.11)
        rate = i["fee_rate"] or 0.0
        for t, (la, sa) in u["hist"].items():
            t = int(t)
            if not r["start"] <= t < r["start"] + 300 or la is None or sa is None:
                continue
            p = i["hist"].get(str(t + lag))
            if p is None or not 0.02 < p < 0.98:
                continue
            ia, idn = min(1, p + hs), min(1, 1 - p + hs)
            # A: intl Up + US Down ; B: US Up + intl Down
            for cost, pay, fee in (
                (ia + sa, i["up_won"] + (not u["up_won"]), fee_intl(ia, rate) + fee_us(sa, theta)),
                (la + idn, u["up_won"] + (not i["up_won"]), fee_us(la, theta) + fee_intl(idn, rate)),
            ):
                boxes.append((cost, pay, fee, (t - r["start"]) // 60))
    print(f"\nminute-level boxes: {len(boxes)} (intl half-spread assumed {hs})")
    print("cost <   count   share   mean cost   payoff!=1   P&L/box gross   P&L/box net fees")
    for thr in (1.0, 0.98, 0.96, 0.94, 0.90):
        b = [x for x in boxes if x[0] < thr]
        if not b:
            print(f" {thr:.2f}      0")
            continue
        g = st.mean(x[1] - x[0] for x in b)
        n = st.mean(x[1] - x[0] - x[2] for x in b)
        bad = sum(x[1] != 1 for x in b) / len(b)
        print(f" {thr:.2f} {len(b):7d} {len(b) / len(boxes):7.1%} {st.mean(x[0] for x in b):10.3f} "
              f"{bad:10.1%} {g:+15.4f} {n:+15.4f}")
    print("by minute of window (cost < 0.96): ", {m: sum(1 for x in boxes if x[0] < .96 and x[3] == m)
                                                  for m in range(5)})


def live_stats(path: str) -> None:
    with open(path) as fh:
        rows = [json.loads(x) for x in fh]
    ok = [r for r in rows if "err" not in r]
    print(f"\nLIVE {path}: {len(ok)} samples, {len(rows) - len(ok)} errors, "
          f"windows {len({r['start'] for r in ok})}")
    ages = [r.get("us_cache_age", 99) for r in ok]
    print(f"US book cache age, s: median {st.median(ages):.0f}; samples with age <= 2 s: {sum(a <= 2 for a in ages)}")
    for label, sub in (("all samples", ok), ("US age <= 2 s", [r for r in ok if r.get("us_cache_age", 99) <= 2])):
        print(f"-- {label}")
        _boxes(sub)


def _boxes(ok) -> None:
    for side in ("A", "B"):
        v = [(r[side], r[f"{side}_size"]) for r in ok if side in r]
        if not v:
            continue
        print(f"box {side}: n={len(v)} cost median {st.median(c for c, _ in v):.3f}")
        for thr in (1.0, 0.98, 0.96):
            w = [(c, s) for c, s in v if c < thr]
            if w:
                print(f"   cost < {thr}: {len(w) / len(v):.1%} of samples, median size {st.median(s for _, s in w):.0f} sh, "
                      f"median edge {st.median(1 - c for c, _ in w):.3f}")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--intl-half-spread", type=float, default=0.005)
    ap.add_argument("--us-theta", type=float, default=None)
    args = ap.parse_args()
    files = sorted(glob.glob("data/cross_venue/updown_us_intl_*.json"))
    if files:
        print("historical:", files[-1])
        with open(files[-1]) as fh:
            rows = json.load(fh)
        hist_stats(rows, args.intl_half_spread, args.us_theta)
    lives = sorted(glob.glob("data/cross_venue/live_*.jsonl"))
    if lives:
        live_stats(lives[-1])


if __name__ == "__main__":
    main()
