"""Test A: can a signal known at a BTC Up/Down 5m window's open predict its outcome?

Inputs (server): series5m_all.json (Polymarket outcomes, Chainlink resolution), btc1m.parquet (Binance 1m).
For each window starting at T, features use only Binance bars that closed at or before T.
Every rule gives a direction d in {-1, 0, +1} ("buy Down / skip / buy Up").

Reported per rule: n trades, hit rate in the first 60% of history (train) and the last 40% (test),
z of the test hit rate against 50%, and test PnL per $1 staked when buying at 0.50 + 1c spread
+ taker fee 0.05*p*(1-p) (breakeven hit ~52.2%). A rule with hit < 50% is listed as-is: its
mirror would have hit 1-h, so look at |hit-50%|.

usage: signals_pre.py series5m_all.json btc1m.parquet [out.csv]
"""
import json
import math
import os
import sys

import numpy as np
import pandas as pd

from pmresearch.pm_fees import BTC_UPDOWN

PRICE = 0.51
FEE = BTC_UPDOWN.taker_fee(PRICE)
COST = PRICE + FEE           # per share; win pays 1
# SHIFT=n: use only bars that closed n minutes before the window opens (the Chainlink strike has
# matched Binance ~30 s before the nominal open since Aug 2026, so SHIFT=1 removes that look-ahead).
SHIFT = int(os.environ.get("SHIFT", "0"))
# PERIOD=pre|post: windows before / from 2026-08-01 only.
PERIOD = os.environ.get("PERIOD", "")
AUG = 1785542400
BREAKEVEN = COST


def load(series_path, k_path):
    s = json.load(open(series_path))
    w = pd.DataFrame({"T": [x["ts"] for x in s], "up": [int(x["up"]) for x in s]})
    w = w.drop_duplicates("T").sort_values("T").reset_index(drop=True)
    k = pd.read_parquet(k_path)
    grid = np.arange(k.t.min(), k.t.max() + 60, 60)
    k = k.set_index("t").reindex(grid)
    k["c"] = k["c"].ffill()
    for c in ("o", "h", "l"):
        k[c] = k[c].fillna(k["c"])
    k[["v", "tbv"]] = k[["v", "tbv"]].fillna(0)
    k.index.name = "t"
    return w, k.reset_index()


def rsi(c, n=14):
    d = np.diff(c, prepend=c[0])
    up = pd.Series(np.clip(d, 0, None)).ewm(alpha=1 / n, adjust=False).mean().values
    dn = pd.Series(np.clip(-d, 0, None)).ewm(alpha=1 / n, adjust=False).mean().values
    return 100 - 100 / (1 + up / np.maximum(dn, 1e-12))


def bars5(k):
    """5m bars aligned to window boundaries (open time multiple of 300)."""
    g = k.assign(b=(k.t // 300) * 300).groupby("b")
    b = pd.DataFrame({"o": g.o.first(), "h": g.h.max(), "l": g.l.min(), "c": g.c.last(),
                      "v": g.v.sum(), "tbv": g.tbv.sum(), "n": g.t.size()})
    return b[b.n == 5].drop(columns="n")


def build(w, k):
    t1 = k.t.values
    o, h, l, c, v, tbv = (k[x].values for x in ("o", "h", "l", "c", "v", "tbv"))
    pos = {t: i for i, t in enumerate(t1)}
    # i = index of last 1m bar that closed at T (opened at T-60)
    w = w[w["T"].isin(set(t1 + 60))].copy()
    w["i"] = [pos[T - 60] - SHIFT for T in w["T"]]
    if PERIOD == "pre":
        w = w[w["T"] < AUG]
    elif PERIOD == "post":
        w = w[w["T"] >= AUG]
    w = w[w.i > 2000].reset_index(drop=True)
    I = w.i.values
    F = {}
    cl = c[I]

    # --- momentum / reversal over k minutes
    for m in (1, 3, 5, 15, 30, 60, 240, 1440):
        F[f"ret_{m}m"] = cl / c[I - m] - 1

    # --- rolling highs/lows for sweep/breakout rules
    hs, ls = pd.Series(h), pd.Series(l)
    sig = {}
    for L in (15, 60, 240, 1440):
        ph = hs.rolling(L).max().values   # max high over bars [j-L+1, j]
        pl = ls.rolling(L).min().values
        for R in (1, 5):
            prior_h = ph[I - R]          # level formed before the last R bars
            prior_l = pl[I - R]
            hi_R = hs.rolling(R).max().values[I]
            lo_R = ls.rolling(R).min().values[I]
            took_h, took_l = hi_R > prior_h, lo_R < prior_l
            bear_sweep = took_h & (cl < prior_h)
            bull_sweep = took_l & (cl > prior_l)
            d = np.where(bear_sweep & ~bull_sweep, -1, np.where(bull_sweep & ~bear_sweep, 1, 0))
            sig[f"sweep_rev L{L}m R{R}m"] = d
            brk_up = took_h & (cl > prior_h)
            brk_dn = took_l & (cl < prior_l)
            sig[f"breakout_cont L{L}m R{R}m"] = np.where(brk_up & ~brk_dn, 1, np.where(brk_dn & ~brk_up, -1, 0))

    # --- previous UTC day high/low and Asia range (00-08 UTC) sweeps
    day = (t1 // 86400)
    kd = pd.DataFrame({"day": day, "h": h, "l": l})
    dh = kd.groupby("day").h.max()
    dl = kd.groupby("day").l.min()
    Td = (w["T"].values - 1) // 86400
    pdh, pdl = dh.reindex(Td - 1).values, dl.reindex(Td - 1).values
    hi5, lo5 = hs.rolling(5).max().values[I], ls.rolling(5).min().values[I]
    sig["sweep_rev prevday R5m"] = np.where((hi5 > pdh) & (cl < pdh), -1, np.where((lo5 < pdl) & (cl > pdl), 1, 0))
    sig["breakout_cont prevday R5m"] = np.where((hi5 > pdh) & (cl > pdh), 1, np.where((lo5 < pdl) & (cl < pdl), -1, 0))
    hour = (w["T"].values % 86400) // 3600
    asia = kd.assign(hr=(t1 % 86400) // 3600)
    asia = asia[asia.hr < 8]
    ah, al = asia.groupby("day").h.max().reindex(Td).values, asia.groupby("day").l.min().reindex(Td).values
    lon = (hour >= 8) & (hour < 16)
    sig["sweep_rev asia-range R5m (08-16 UTC)"] = np.where(lon & (hi5 > ah) & (cl < ah), -1,
                                                           np.where(lon & (lo5 < al) & (cl > al), 1, 0))

    # --- 5m-bar structure: FVG, order block, BOS/CHoCH
    b = bars5(k)
    bt = b.index.values
    bpos = {t: j for j, t in enumerate(bt)}
    J = np.array([bpos.get(T - 300, -1) for T in w["T"]])
    ok = J > 50
    bo, bh, bl, bc = (b[x].values for x in ("o", "h", "l", "c"))
    fvg = np.zeros(len(w), int)
    jj = J[ok]
    fvg_ok = np.where(bl[jj] > bh[jj - 2], 1, np.where(bh[jj] < bl[jj - 2], -1, 0))
    fvg[ok] = fvg_ok
    sig["fvg_formed_5m cont"] = fvg
    # 1m FVG
    sig["fvg_formed_1m cont"] = np.where(l[I] > h[I - 2], 1, np.where(h[I] < l[I - 2], -1, 0))

    tr = np.maximum(bh - bl, np.maximum(abs(bh - np.roll(bc, 1)), abs(bl - np.roll(bc, 1))))
    atr = pd.Series(tr).rolling(14).mean().values
    in_fvg = np.zeros(len(w), int)
    in_ob = np.zeros(len(w), int)
    bos = np.zeros(len(w), int)
    choch = np.zeros(len(w), int)
    # swing points: fractal 2 bars each side (confirmed 2 bars later)
    sh = np.zeros(len(b), bool)
    sl_ = np.zeros(len(b), bool)
    for x in range(2, len(b) - 2):
        sh[x] = bh[x] > max(bh[x - 2], bh[x - 1], bh[x + 1], bh[x + 2])
        sl_[x] = bl[x] < min(bl[x - 2], bl[x - 1], bl[x + 1], bl[x + 2])
    for n_, j in enumerate(J):
        if j <= 50:
            continue
        px = bc[j]
        # unfilled FVG in the last 24 bars that price is now inside
        for x in range(j - 1, j - 24, -1):
            if bl[x] > bh[x - 2]:          # bullish gap zone [bh[x-2], bl[x]]
                lo_, hi_ = bh[x - 2], bl[x]
                if bl[x + 1:j].min(initial=np.inf) > lo_ and lo_ <= px <= hi_:
                    in_fvg[n_] = 1
                    break
            if bh[x] < bl[x - 2]:
                lo_, hi_ = bh[x], bl[x - 2]
                if bh[x + 1:j].max(initial=-np.inf) < hi_ and lo_ <= px <= hi_:
                    in_fvg[n_] = -1
                    break
        # order block: last opposite candle before a displacement bar (|body| > 2 ATR) in last 24 bars
        for x in range(j - 1, j - 24, -1):
            body = bc[x] - bo[x]
            if atr[x] > 0 and abs(body) > 2 * atr[x]:
                dsgn = 1 if body > 0 else -1
                y = x - 1
                while y > x - 6 and np.sign(bc[y] - bo[y]) == dsgn:
                    y -= 1
                lo_, hi_ = bl[y], bh[y]
                after_l, after_h = bl[x + 1:j + 1].min(initial=np.inf), bh[x + 1:j + 1].max(initial=-np.inf)
                broken = after_l < lo_ if dsgn > 0 else after_h > hi_
                if not broken and lo_ <= px <= hi_:
                    in_ob[n_] = dsgn
                break
        # BOS / CHoCH: bar j closes beyond the latest confirmed swing (confirmed => index <= j-3)
        xs_h = np.flatnonzero(sh[max(0, j - 100):j - 2]) + max(0, j - 100)
        xs_l = np.flatnonzero(sl_[max(0, j - 100):j - 2]) + max(0, j - 100)
        if len(xs_h) and len(xs_l):
            lh, ll_ = bh[xs_h[-1]], bl[xs_l[-1]]
            prev_trend = 1 if xs_h[-1] > xs_l[-1] and bc[j - 1] > ll_ else -1
            if bc[j] > lh >= bc[j - 1]:
                (bos if prev_trend > 0 else choch)[n_] = 1
            elif bc[j] < ll_ <= bc[j - 1]:
                (bos if prev_trend < 0 else choch)[n_] = -1
    sig["in_unfilled_fvg_5m react"] = in_fvg
    sig["in_order_block_5m react"] = in_ob
    sig["bos_5m cont"] = bos
    sig["choch_5m cont"] = choch

    # --- oscillators / mean reversion
    r1 = rsi(c)[I]
    r5 = np.full(len(w), 50.0)
    r5[ok] = rsi(bc)[J[ok]]
    for name, r in (("rsi14_1m", r1), ("rsi14_5m", r5)):
        for th in (70, 80):
            sig[f"{name} >{th}/<{100 - th} rev"] = np.where(r > th, -1, np.where(r < 100 - th, 1, 0))
    sma = pd.Series(bc).rolling(20).mean().values
    sd = pd.Series(bc).rolling(20).std().values
    z = np.zeros(len(w))
    z[ok] = ((bc - sma) / np.where(sd > 0, sd, np.nan))[J[ok]]
    F["boll_z_5m"] = np.nan_to_num(z)
    for th in (2, 3):
        sig[f"bollinger_5m |z|>{th} rev"] = np.where(z > th, -1, np.where(z < -th, 1, 0))

    # --- order flow: taker-buy share and volume spikes
    vs, tbs = pd.Series(v), pd.Series(tbv)
    imb5 = (tbs.rolling(5).sum() / vs.rolling(5).sum()).values[I] - 0.5
    F["takerbuy_imb_5m"] = np.nan_to_num(imb5)
    q = np.nanquantile(imb5, [0.05, 0.95])
    sig["takerbuy_imb_5m top/bottom 5% cont"] = np.where(imb5 > q[1], 1, np.where(imb5 < q[0], -1, 0))
    vr = (vs.rolling(5).sum() / (vs.rolling(240).sum() / 48)).values[I]
    F["vol_ratio"] = np.nan_to_num(vr)
    r5m = F["ret_5m"]
    for th in (3, 5):
        sig[f"volume_spike x{th} cont"] = np.where(vr > th, np.sign(r5m), 0).astype(int)

    # --- simple momentum/reversal extremes
    for m in (1, 5, 15, 60, 240):
        r = F[f"ret_{m}m"]
        qq = np.nanquantile(r, [0.02, 0.1, 0.9, 0.98])
        sig[f"ret_{m}m sign cont"] = np.sign(r).astype(int)
        sig[f"ret_{m}m top/bottom 10% cont"] = np.where(r > qq[2], 1, np.where(r < qq[1], -1, 0))
        sig[f"ret_{m}m top/bottom 2% cont"] = np.where(r > qq[3], 1, np.where(r < qq[0], -1, 0))

    # --- previous windows (Polymarket outcomes)
    up = w.up.values
    prev = np.r_[np.nan, up[:-1]]
    streak = np.zeros(len(w), int)
    for x in range(1, len(w)):
        if w["T"].values[x] - w["T"].values[x - 1] != 300:
            continue
        streak[x] = (streak[x - 1] + 1) if x >= 2 and up[x - 1] == up[x - 2] and streak[x - 1] > 0 else 1
    pd_ = np.where(prev == 1, 1, -1)
    for s_ in (1, 3, 5, 7):
        sig[f"streak>={s_} cont"] = np.where(streak >= s_, pd_, 0)

    # --- calendar / levels
    sig["above daily open cont"] = np.sign(cl - c[np.maximum(I - ((w['T'].values % 86400) // 60) + 1, 0)]).astype(int)
    rn = np.round(cl / 1000) * 1000
    dist = (cl - rn) / cl
    sig["near round 1000 (<0.05%) bounce"] = np.where(abs(dist) < 0.0005, np.sign(dist), 0).astype(int)
    for hr in range(24):
        sig[f"hour {hr:02d} UTC always Up"] = np.where(hour == hr, 1, 0)
    dow = ((w["T"].values // 86400) + 4) % 7  # 0=Mon
    for d_ in range(7):
        sig[f"weekday {'MTWTFSS'[d_]}{d_} always Up"] = np.where(dow == d_, 1, 0)
    sig["always Up"] = np.ones(len(w), int)

    for name, a in F.items():
        w[name] = a
    return w, sig


def evaluate(w, sig):
    y = w.up.values
    cut = int(len(w) * 0.6)
    rows = []
    for name, d in sig.items():
        d = np.asarray(d)
        res = {"rule": name}
        for part, sl in (("train", slice(0, cut)), ("test", slice(cut, None))):
            dd, yy = d[sl], y[sl]
            m = dd != 0
            n = int(m.sum())
            hit = float(((dd[m] == 1) == (yy[m] == 1)).mean()) if n else float("nan")
            res[f"n_{part}"] = n
            res[f"hit_{part}"] = hit
            if part == "test":
                res["z_test"] = (hit - 0.5) / math.sqrt(0.25 / n) if n else 0.0
                res["pnl_per$_test"] = (hit - COST) / COST if n else float("nan")
                # best direction chosen on train, applied to test
                flip = res["hit_train"] < 0.5
                h2 = 1 - hit if flip else hit
                res["hit_test_trainside"] = h2
                res["pnl_per$_trainside"] = (h2 - COST) / COST if n else float("nan")
        rows.append(res)
    return pd.DataFrame(rows)


def main():
    w, k = load(sys.argv[1], sys.argv[2])
    w, sig = build(w, k)
    r = evaluate(w, sig)
    n_rules = len(r)
    zcrit = 3.3  # ~ Bonferroni for ~150 two-sided tests at 5%
    pd.set_option("display.width", 250, "display.max_rows", 400)
    print(f"windows {len(w)} from {pd.to_datetime(w['T'].min(), unit='s')} to {pd.to_datetime(w['T'].max(), unit='s')}; "
          f"Up rate {w.up.mean():.4f}; rules {n_rules}; cost/share {COST:.4f} -> breakeven hit {BREAKEVEN:.2%}")
    r["absdev"] = (r.hit_test - 0.5).abs()
    print(r.sort_values("absdev", ascending=False).drop(columns="absdev").to_string(
        index=False, float_format=lambda x: f"{x:.4f}"))
    sigs = r[(r.z_test.abs() > zcrit) & ((r.hit_train - 0.5) * (r.hit_test - 0.5) > 0)]
    print(f"\nrules with |z_test|>{zcrit} and same sign in train and test: {len(sigs)}")
    print(sigs.to_string(index=False, float_format=lambda x: f"{x:.4f}"))
    if len(sys.argv) > 3:
        r.to_csv(sys.argv[3], index=False)
        w.to_parquet(sys.argv[3].replace(".csv", "_features.parquet"))
        pd.DataFrame({k_: np.asarray(v_) for k_, v_ in sig.items()}).assign(T=w["T"].values).to_parquet(
            sys.argv[3].replace(".csv", "_signals.parquet"))


if __name__ == "__main__":
    main()
