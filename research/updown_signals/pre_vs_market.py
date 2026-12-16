"""Test A2: do the pre-window rules of signals_pre.py still win once you pay the real market price?

For each window in the Polymarket tape and each rule (signals parquet written by signals_pre.py; use
SHIFT=1 so the rule only knows bars that closed by T-60), buy the predicted side at the median
Up-probability of the prints in an execution slot relative to the nominal open T:
  early  [-55, -35) s   (just after the information cut-off, before the strike is fixed ~T-32)
  late   [-30,   0) s
  open   [  0,  10) s
Edge per share = d*(y - q) - 0.005 half-spread - taker fee 0.05*c*(1-c).

usage: pre_vs_market.py tape.jsonl signals.parquet
"""
import json
import math
import sys

import numpy as np
import pandas as pd

from pmresearch.pm_fees import BTC_UPDOWN

SLOTS = {"early": (-55, -35), "late": (-30, 0), "open": (0, 10)}


def main():
    sig = pd.read_parquet(sys.argv[2]).set_index("T")
    rules = [c for c in sig.columns if not c.startswith(("hour ", "weekday "))]
    rows = []
    for line in open(sys.argv[1]):
        w = json.loads(line)
        T = w["ts"]
        if T not in sig.index:
            continue
        tr = w["trades"]
        s = np.array([x[0] for x in tr], float)
        q = np.array([x[3] if x[1] == 0 else 1 - x[3] for x in tr], float)
        qs = {}
        for k, (a, b) in SLOTS.items():
            m = (s >= a) & (s < b)
            qs[k] = float(np.median(q[m])) if m.sum() >= 3 else np.nan
        r = sig.loc[T, rules]
        for rule, d in r.items():
            if d:
                rows.append((T, rule, int(d), w["up"], qs["early"], qs["late"], qs["open"]))
    df = pd.DataFrame(rows, columns=["T", "rule", "d", "y", "early", "late", "open"])
    out = []
    for rule, g in df.groupby("rule"):
        res = {"rule": rule, "n": len(g), "hit": ((g.d > 0) == (g.y == 1)).mean()}
        for k in SLOTS:
            gg = g.dropna(subset=[k])
            c = np.where(gg.d > 0, gg[k], 1 - gg[k])
            gross = gg.d * (gg.y - gg[k])
            net = gross - 0.005 - BTC_UPDOWN.taker_fee(c)
            res[f"px_{k}"] = c.mean()
            res[f"gross_c_{k}"] = 100 * gross.mean()
            res[f"net_c_{k}"] = 100 * net.mean()
            res[f"t_{k}"] = net.mean() / (net.std(ddof=1) / math.sqrt(len(net))) if len(net) > 2 else 0
        out.append(res)
    r = pd.DataFrame(out).sort_values("net_c_early", ascending=False)
    pd.set_option("display.width", 250, "display.max_rows", 200)
    print(f"windows in tape with signals: {df['T'].nunique()} "
          f"({pd.to_datetime(df['T'].min(), unit='s')} .. {pd.to_datetime(df['T'].max(), unit='s')})")
    print("px_* = average price paid for the predicted side; gross/net in cents per share")
    print(r.to_string(index=False, float_format=lambda x: f"{x:.3f}"))


if __name__ == "__main__":
    main()
