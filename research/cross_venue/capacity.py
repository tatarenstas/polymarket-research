"""Capacity and P&L of the US-vs-intl box on BTC Up/Down 5m, from collect_tape.py output.

Box A = buy Down on Polymarket US (at its ask) + buy Up on Polymarket (intl)
Box B = buy Up on US + buy Down on intl.
Payoff per share = (intl leg wins) + (US leg wins): 1 when the venues agree, 2 or 0 otherwise.

Executable evidence:
  * US: top-of-book ask at each minute snapshot (price-history), size unknown -> --us-cap shares
    per snapshot per side (sensitivity grid).
  * intl: real taker fills in the trade tape within +-dt seconds of the US snapshot. A fill of
    q shares at price p proves q shares were available at <= p. We count only fills whose box
    has a positive edge after fees, and take them cheapest first up to the US cap.
    This is liquidity that someone else took: we would have competed for it.

Step 1 calibrates WHEN the US snapshot is taken inside the minute: the offset d that best
matches the US mid to the intl tape mid at tau+d.

Fees per share: US Θ·p(1-p) (Θ = 0.11 web tier; 0.0695 API with 70% rebate to 31 Dec ≈ 0.021),
intl 0.05·p(1-p) (docs.polymarket.com/trading/fees). Not investment advice.

Usage: uv run python research/cross_venue/capacity.py
"""

from __future__ import annotations

import argparse
import datetime as dt
import glob
import json
import statistics as st
from collections import defaultdict

INTL_RATE = 0.05


def load():
    rows = []
    for f in sorted(glob.glob("data/cross_venue/tape/*.json")):
        with open(f) as fh:
            rows += [r for r in json.load(fh) if "us" in r]
    for r in rows:
        r["us"]["snaps"] = {int(k): v for k, v in r["us"]["snaps"].items()}
    return rows


def intl_mid(tape, t0, half=1):
    """Mid from fills in [t0-half, t0+half]: mean of median Up-buy price and median (1 - Down-buy)."""
    a = [p for s, t, p, _ in tape if s == "U" and abs(t - t0) <= half]
    b = [1 - p for s, t, p, _ in tape if s == "D" and abs(t - t0) <= half]
    if not a or not b:
        return None
    return (st.median(a) + st.median(b)) / 2


def calibrate(rows):
    res = {}
    for d in range(-12, 13, 2):
        err = []
        for r in rows[::3]:
            for tau, (ua, da) in r["us"]["snaps"].items():
                m = intl_mid(r["intl"]["tape"], tau + d)
                if m is not None and 0.05 < m < 0.95:
                    err.append(abs((ua + 1 - da) / 2 - m))
        res[d] = (st.median(err), st.mean(err), len(err)) if err else (9, 9, 0)
    print("US snapshot timing: |US mid - intl tape mid at tau+d|")
    for d, (med, mean, n) in res.items():
        print(f"  d={d:+3d}s  median {med:.4f}  mean {mean:.4f}  n={n}")
    best = min(res, key=lambda k: res[k][1])
    print(f"  -> US snapshot ≈ tau{best:+d}s")
    return best


def calm(tape, c0, span=10, max_range=0.02):
    """True when intl Up-equivalent fill prices within +-span s of c0 stay inside max_range,
    i.e. the price did not move, so a few seconds of timing error cannot create the gap."""
    px = [p if s == "U" else 1 - p for s, t, p, _ in tape if abs(t - c0) <= span]
    return len(px) >= 3 and max(px) - min(px) <= max_range


def simulate(rows, offset, dt_s, cap, theta, min_edge, calm_only=False):
    """Returns per-day dict of P&L, shares, boxes, losses and per-window capital."""
    day = defaultdict(lambda: {"pnl": 0.0, "shares": 0.0, "cost": 0.0, "snaps": 0, "disagree_loss": 0.0})
    cap_win = []
    snaps_total = 0
    for r in rows:
        u, i = r["us"], r["intl"]
        key = dt.datetime.fromtimestamp(r["start"], dt.UTC).date()
        win_cost = 0.0
        for tau, (ua, da) in u["snaps"].items():
            snaps_total += 1
            c0 = tau + offset
            if calm_only and not calm(i["tape"], c0):
                continue
            for us_px, leg, pay in (
                (da, "U", i["up_won"] + (not u["up_won"])),   # A: US Down + intl Up
                (ua, "D", u["up_won"] + (not i["up_won"])),   # B: US Up + intl Down
            ):
                if not 0.01 < us_px < 0.99:
                    continue
                fee_us = theta * us_px * (1 - us_px)
                fills = sorted((p, q) for s, t, p, q in i["tape"] if s == leg and abs(t - c0) <= dt_s)
                left = cap
                took = False
                for p, q in fills:
                    edge = 1 - us_px - p - fee_us - INTL_RATE * p * (1 - p)
                    if edge <= min_edge or left <= 0:
                        break
                    n = min(q, left)
                    left -= n
                    cost = us_px + p + fee_us + INTL_RATE * p * (1 - p)
                    d = day[key]
                    d["pnl"] += n * (pay - cost)
                    d["shares"] += n
                    d["cost"] += n * cost
                    if pay == 0:
                        d["disagree_loss"] += n * cost
                    win_cost += n * cost
                    took = True
                if took:
                    day[key]["snaps"] += 1
        if win_cost:
            cap_win.append(win_cost)
    return day, cap_win, snaps_total


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--theta", type=float, default=0.11, help="US taker Θ (0.11 web; ~0.021 API with rebate)")
    args = ap.parse_args()
    rows = load()
    days = sorted({dt.datetime.fromtimestamp(r["start"], dt.UTC).date() for r in rows})
    print(f"windows with both venues: {len(rows)}, days {days[0]} .. {days[-1]} ({len(days)})")
    dis = sum(r["us"]["up_won"] != r["intl"]["up_won"] for r in rows)
    print(f"settled differently: {dis} ({dis / len(rows):.2%})")
    off = calibrate(rows)

    print(f"\nWEEKLY P&L, $ (mean over {len(days)} days x 7). US Θ={args.theta}, min edge 0")
    print("dt\\cap(sh)" + "".join(f"{c:>10}" for c in (50, 100, 250, 500, 1000, 10**9)))
    for dt_s in (1, 2, 3, 5):
        line = f"±{dt_s}s      "
        for cap in (50, 100, 250, 500, 1000, 10**9):
            d, _, _ = simulate(rows, off, dt_s, cap, args.theta, 0.0)
            line += f"{sum(v['pnl'] for v in d.values()) / len(days) * 7:>10,.0f}"
        print(line)

    print("\nDETAIL at ±2s, cap 250 sh, by min edge")
    for me in (0.0, 0.01, 0.02, 0.03):
        d, cw, n = simulate(rows, off, 2, 250, args.theta, me)
        pnl = sum(v["pnl"] for v in d.values())
        sh = sum(v["shares"] for v in d.values())
        cost = sum(v["cost"] for v in d.values())
        loss = sum(v["disagree_loss"] for v in d.values())
        sn = sum(v["snaps"] for v in d.values())
        print(f" min edge {me:.2f}: {sn / n:6.1%} of snapshot-sides used, {sh / len(days) * 7:>9,.0f} sh/week, "
              f"turnover ${cost / len(days) * 7:>9,.0f}/week, P&L ${pnl / len(days) * 7:>7,.0f}/week "
              f"(ROI on turnover {pnl / cost if cost else 0:.2%}; lost on disagreements ${loss / len(days) * 7:,.0f}/week); "
              f"capital per window p95 ${sorted(cw)[int(.95 * len(cw))] if cw else 0:,.0f}")

    print("\nPLACEBO: same model with the intl tape deliberately shifted in time (±2s, cap 250).")
    print("If 'profit' stays as large at wrong offsets, it comes from price moves, not cross-venue mispricing.")
    for extra in (-60, -30, -10, 0, 10, 30, 60):
        d, _, _ = simulate(rows, off + extra, 2, 250, args.theta, 0.0)
        dc, _, _ = simulate(rows, off + extra, 2, 250, args.theta, 0.0, calm_only=True)
        print(f"  shift {extra:+3d}s: all snapshots ${sum(v['pnl'] for v in d.values()) / len(days) * 7:>9,.0f}/week"
              f"   calm-only ${sum(v['pnl'] for v in dc.values()) / len(days) * 7:>8,.0f}/week")

    print("\nCALM snapshots only (intl price range <= 2c within ±10s): weekly P&L, $")
    print("dt\\cap(sh)" + "".join(f"{c:>10}" for c in (50, 100, 250, 500, 1000, 10**9)))
    for dt_s in (1, 2, 5):
        line = f"±{dt_s}s      "
        for cap in (50, 100, 250, 500, 1000, 10**9):
            d, _, _ = simulate(rows, off, dt_s, cap, args.theta, 0.0, calm_only=True)
            line += f"{sum(v['pnl'] for v in d.values()) / len(days) * 7:>10,.0f}"
        print(line)
    for me in (0.0, 0.01, 0.02):
        d, cw, n = simulate(rows, off, 2, 250, args.theta, me, calm_only=True)
        pnl = sum(v["pnl"] for v in d.values())
        cost = sum(v["cost"] for v in d.values())
        print(f" calm, ±2s, cap 250, min edge {me:.2f}: {sum(v['snaps'] for v in d.values()) / n:6.2%} of snapshot-sides, "
              f"{sum(v['shares'] for v in d.values()) / len(days) * 7:>8,.0f} sh/week, P&L ${pnl / len(days) * 7:,.0f}/week, "
              f"ROI {pnl / cost if cost else 0:.2%}, disagreement loss ${sum(v['disagree_loss'] for v in d.values()) / len(days) * 7:,.0f}/week")

    d, _, _ = simulate(rows, off, 2, 250, args.theta, 0.0, calm_only=True)
    weeks = defaultdict(float)
    for k, v in d.items():
        weeks[k.isocalendar()[:2]] += v["pnl"]
    print("\nCALM by ISO week (±2s, cap 250):", {f"{y}-W{w}": round(p) for (y, w), p in sorted(weeks.items())})
    print("by day:", {str(k): round(v["pnl"]) for k, v in sorted(d.items())})


if __name__ == "__main__":
    main()
