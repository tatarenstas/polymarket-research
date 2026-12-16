"""Test B: inside a BTC Up/Down 5m window, does a signal beat the market price?

Inputs (server): tape_btc-up-or-down-5m.jsonl (Polymarket taker prints per window: s, outcome idx,
side, price, size, wallet; plus up / ptb), btc1s.parquet (Binance 1s klines).

At decision second s (15..285) each rule says buy Up (+1), buy Down (-1) or skip. Execution price is
the median Up-probability of Polymarket prints in (s+1, s+6] (a 1-5 s delay), plus a 0.5c half-spread
and the taker fee 0.05*p*(1-p). Edge per share = d*(y - q) - 0.005 - fee, where q is the Up price
(for Down, cost is 1-q). If the market price already contains the signal, the edge is just -costs.

Reported per rule: trades, mean gross edge (before costs, in cents/share), net edge, t (clustered by
window), separately for the first 60% (train) and last 40% (test) of windows.

usage: signals_inwindow.py tape.jsonl btc1s.parquet [out.csv]
"""
import json
import math
import os
import sys
from collections import defaultdict

import numpy as np
import pandas as pd

from pmresearch.pm_fees import BTC_UPDOWN

S_GRID = (15, 30, 60, 90, 120, 150, 180, 210, 240, 270, 285)
HALF_SPREAD = 0.005
# Since Aug 2026 the Chainlink strike/final match Binance ~LEAD s before the nominal open/close.
LEAD = int(os.environ.get("LEAD", "32"))


def Phi(z):
    return 0.5 * (1 + math.erf(z / math.sqrt(2)))


def main():
    tape_path, k_path = sys.argv[1], sys.argv[2]
    k = pd.read_parquet(k_path, columns=["t", "h", "l", "c", "v", "tbv"])
    t0 = int(k.t.min())
    n = int(k.t.max()) - t0 + 1
    C = np.full(n, np.nan)
    H = np.full(n, np.nan)
    Lo = np.full(n, np.nan)
    C[k.t.values - t0] = k.c.values
    H[k.t.values - t0] = k.h.values
    Lo[k.t.values - t0] = k.l.values
    C = pd.Series(C).ffill().values
    H = np.where(np.isnan(H), C, H)
    Lo = np.where(np.isnan(Lo), C, Lo)
    del k
    logC = np.log(C)
    r1 = np.diff(logC, prepend=logC[0])

    def idx(t):
        x = t - t0
        return x if 1800 <= x < n - 400 else None

    rows = []   # (T, s, rule, d, y, q)
    wins = []
    for line in open(tape_path):
        w = json.loads(line)
        T, y = w["ts"], w["up"]
        i0 = idx(T)
        if i0 is None:
            continue
        tr = w["trades"]
        if len(tr) < 20:
            continue
        ts = np.array([x[0] for x in tr], float)
        qup = np.array([x[3] if x[1] == 0 else 1 - x[3] for x in tr], float)
        size = np.array([x[4] * x[3] for x in tr], float)                # $ notional
        buy_up = np.array([(1 if x[1] == 0 else -1) * x[2] for x in tr], float)  # +1 = taker bet on Up
        wins.append(T)
        p_open = C[i0]
        # realized 1s vol over the previous 30 min
        sig1 = np.std(r1[i0 - 1800:i0]) or 1e-5
        prev_h, prev_l = H[i0 - 300:i0].max(), Lo[i0 - 300:i0].min()  # previous window's range
        for s in S_GRID:
            i = i0 + s
            m_ex = (ts > s + 1) & (ts <= s + 6)
            if not m_ex.any():
                continue
            q = float(np.median(qup[m_ex]))
            if not 0.02 <= q <= 0.98:
                continue
            m_past = (ts > s - 30) & (ts <= s)
            q_past = qup[(ts <= s)][-1] if (ts <= s).any() else q
            d_open = logC[i] - math.log(p_open)
            fv = Phi(d_open / (sig1 * math.sqrt(300 - s)))
            R = {}
            for lag in (5, 10, 30, 60):
                mom = logC[i] - logC[i - lag]
                R[f"binance_mom_{lag}s cont"] = int(np.sign(mom)) if abs(mom) > 2 * sig1 * math.sqrt(lag) else 0
                R[f"binance_mom_{lag}s rev"] = -R[f"binance_mom_{lag}s cont"]
            for th in (0.05, 0.10, 0.20):
                R[f"fv_model gap>{th:.2f}"] = int(np.sign(fv - q)) if abs(fv - q) > th else 0
            # oracle-aware fair value: strike = Binance at T-LEAD, horizon ends at T+300-LEAD
            d_or = logC[i] - logC[i0 - LEAD]
            rem = 300 - LEAD - s
            fv_or = Phi(d_or / (sig1 * math.sqrt(rem))) if rem > 0 else (0.999 if d_or > 0 else 0.001)
            for th in (0.03, 0.05, 0.10, 0.20):
                R[f"fv_oracle gap>{th:.2f}"] = int(np.sign(fv_or - q)) if abs(fv_or - q) > th else 0
            # sweep of previous window's high/low within the last 30/60 s, then back inside
            for Rs in (30, 60):
                hi, lo = H[i - Rs:i + 1].max(), Lo[i - Rs:i + 1].min()
                bear = hi > prev_h and C[i] < prev_h
                bull = lo < prev_l and C[i] > prev_l
                R[f"sweep_prevwin R{Rs}s rev"] = (-1 if bear else 0) + (1 if bull else 0)
                brk_u = hi > prev_h and C[i] > prev_h
                brk_d = lo < prev_l and C[i] < prev_l
                R[f"break_prevwin R{Rs}s cont"] = (1 if brk_u else 0) - (1 if brk_d else 0)
                # sweep of this window's own running high/low (made before the last Rs seconds)
                if s > Rs + 10:
                    wh, wl = H[i0:i - Rs].max(), Lo[i0:i - Rs].min()
                    b2 = hi > wh and C[i] < wh
                    u2 = lo < wl and C[i] > wl
                    R[f"sweep_winextreme R{Rs}s rev"] = (-1 if b2 else 0) + (1 if u2 else 0)
                # open price re-cross: price crossed the strike in the last Rs s
                was = np.sign(logC[i - Rs] - math.log(p_open))
                now = np.sign(d_open)
                R[f"strike_cross R{Rs}s cont"] = int(now) if was != now and now != 0 else 0
            # Polymarket order flow
            fl = buy_up[m_past] * size[m_past]
            tot = size[m_past].sum()
            R["pm_taker_flow_30s cont"] = int(np.sign(fl.sum())) if tot > 500 and abs(fl.sum()) > 0.5 * tot else 0
            R["pm_taker_flow_30s rev"] = -R["pm_taker_flow_30s cont"]
            big = m_past & (size > 2000)
            R["pm_whale>$2k_30s follow"] = int(np.sign((buy_up[big] * size[big]).sum())) if big.any() else 0
            R["pm_whale>$2k_30s fade"] = -R["pm_whale>$2k_30s follow"]
            # Polymarket price momentum vs Binance (who leads)
            dq = q_past - (qup[(ts <= s - 30)][-1] if (ts <= s - 30).any() else q_past)
            R["pm_price_mom_30s cont"] = int(np.sign(dq)) if abs(dq) > 0.05 else 0
            R["pm_price_mom_30s rev"] = -R["pm_price_mom_30s cont"]
            # price-bucket rules (calibration): favourite / longshot
            fav = 1 if q > 0.5 else -1
            for lo_, hi_ in ((0.55, 0.70), (0.70, 0.85), (0.85, 0.95), (0.95, 0.98)):
                pf = max(q, 1 - q)
                R[f"buy favourite {lo_:.2f}-{hi_:.2f}"] = fav if lo_ <= pf < hi_ else 0
                R[f"buy longshot {1 - hi_:.2f}-{1 - lo_:.2f}"] = -fav if lo_ <= pf < hi_ else 0
            R["coinflip zone (0.45-0.55) buy Up"] = 1 if 0.45 <= q <= 0.55 else 0
            for name, d in R.items():
                if d:
                    rows.append((T, s, name, d, y, q))
    df = pd.DataFrame(rows, columns=["T", "s", "rule", "d", "y", "q"])
    cost = np.where(df.d > 0, df.q, 1 - df.q)
    df["gross"] = df.d * (df.y - df.q)                        # $ per share
    df["net"] = df.gross - HALF_SPREAD - BTC_UPDOWN.rate * cost * (1 - cost)  # vectorised BTC_UPDOWN.taker_fee
    df["net_per$"] = df.net / (cost + HALF_SPREAD)
    cut = sorted(wins)[int(len(wins) * 0.6)]
    df["part"] = np.where(df["T"] < cut, "train", "test")
    out = []
    for (rule, part), g in df.groupby(["rule", "part"]):
        per_w = g.groupby("T").net.sum()
        nw = len(per_w)
        t = per_w.mean() / (per_w.std(ddof=1) / math.sqrt(nw)) if nw > 2 and per_w.std() > 0 else 0
        out.append({"rule": rule, "part": part, "trades": len(g), "windows": nw,
                    "gross_c": 100 * g.gross.mean(), "net_c": 100 * g.net.mean(),
                    "net_per$": g["net_per$"].mean(), "t_net": t})
    r = pd.DataFrame(out).pivot(index="rule", columns="part")
    r.columns = [f"{a}_{b}" for a, b in r.columns]
    r = r[[c for c in ("trades_train", "trades_test", "gross_c_train", "gross_c_test", "net_c_train",
                       "net_c_test", "net_per$_test", "t_net_train", "t_net_test") if c in r.columns]]
    pd.set_option("display.width", 250, "display.max_rows", 400)
    print(f"windows {len(wins)} ({pd.to_datetime(min(wins), unit='s')} .. {pd.to_datetime(max(wins), unit='s')}), "
          f"split at {pd.to_datetime(cut, unit='s')}")
    print(r.sort_values("net_c_test", ascending=False).to_string(float_format=lambda x: f"{x:.3f}"))
    # by decision second, for the top rules
    best = r.sort_values("net_c_test", ascending=False).head(8).index
    print("\nnet c/share by decision second (all windows):")
    print(df[df.rule.isin(best)].pivot_table(index="rule", columns="s", values="net", aggfunc="mean")
          .mul(100).to_string(float_format=lambda x: f"{x:.2f}"))
    if len(sys.argv) > 3:
        r.to_csv(sys.argv[3])
        df.to_parquet(sys.argv[3].replace(".csv", "_rows.parquet"))


if __name__ == "__main__":
    main()
