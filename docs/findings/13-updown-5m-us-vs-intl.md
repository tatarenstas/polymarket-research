# 13 — BTC Up/Down 5m: Polymarket US vs Polymarket, same windows

Date: 2026-12-13. Status: tested on 50 days; the edge is small and has mostly disappeared since
mid-November.
Not investment advice.

**Question:** both venues list the same 5-minute BTC Up/Down window. When they price it
differently, does a "box" (Up on one venue + Down on the other, for less than $1) make money?

**Scripts:** `research/cross_venue/collect_tape.py` (main collector: US minute snapshots plus the
intl trade tape), `research/cross_venue/capacity.py` (capacity, P&L, placebo). Earlier versions:
`updown_us_vs_intl.py` + `analyze.py` (minute series only), `live_books.py` (live books).
**Data:** `data/cross_venue/tape/*.json`: 50 days, 2026-10-24 → 12-12, **13,806 windows resolved
on both venues**. US 5m markets start between 45 and 60 days before 12-13. 2026-11-11 is
incomplete because the API stalled: 88 of 288 windows.

## Final answer (50 days)

The method is the box model described below. It keeps only "calm" snapshots, where the
intl price stays within 2¢ for ±10 s, so a timing error of a few seconds cannot create the
gap. Intl fills are taken within ±2 s, and the US cap is 250 shares per snapshot.

| Period | US Θ 0.11 (web) | US Θ ≈ 0.021 (API, 70% rebate) |
| --- | ---: | ---: |
| 50-day average | $115/week | $142/week |
| W43–W46 (24 Oct – 15 Nov) | $68–317/week | $84–379/week |
| **W47–W50 (16 Nov – 12 Dec), current** | **$25–37/week** | **$36–51/week** |

- **Sensitivity:** a cap of 1,000 shares raises the average to $254/week. With no cap, it reaches
  $571/week, but no evidence shows the US book had that depth. A minimum edge of 2¢ lowers the
  average to $54/week.
- **Frequency:** a box with a positive edge after fees appears in 0.7% of snapshot-sides,
  about 8k shares/week. ROI on turnover is 1.4–1.7%.
- **Settlement differences** in calm boxes cost about $10/week. Across all windows the venues
  settle differently in 1.65% of cases (228 of 13,806).
- **US snapshot timing:** calibrated on the intl tape, the US point is taken at about the end
  of the minute + 2 s. The median |US mid − intl mid| is 2.25¢ at that offset.

**Placebo (why the large numbers are not arbitrage):** run on all snapshots, the same model
shows $19k/week. Shifting the intl tape by a deliberately wrong ±10 s raises that to $52–67k/week.
The "profit" therefore comes from price moves between non-synchronous snapshots, not from a
cross-venue mispricing. On calm snapshots every shift gives small numbers ($84–372 against
$115). The +10 s shift gives more than the correct alignment does, so even the calm estimate
still contains some noise. Treat it as an upper bound. The +60 s shift is excluded because it
looks into the future.

**Verdict:** a real but small and shrinking edge. The current run rate is about $30–50/week on a
250-share cap. It requires accounts on both venues, and Polymarket US is for US residents only.
It does not justify building execution. The remaining open question is the non-calm moments,
which need sub-second US data (authenticated WebSocket).

## Sources (public, no auth)

| | Polymarket US | Polymarket (intl) |
| --- | --- | --- |
| Slug | `cpc-btc-updown-5m-YYYY-MM-DD-HHMMz` (event: no `cpc-`) | `btc-updown-5m-{unix_start}` |
| Resolution | CF Benchmarks BRTI, 60 s average | Chainlink BTC/USD stream |
| Strike / final | `assetPriceTerms.priceToBeat / settlementPrice` | `eventMetadata.priceToBeat / finalPrice` |
| Price history | `gateway.polymarket.us/v1/price-history`, 1 point/min, Up ask + Down ask | `data-api.polymarket.com/v2/prices-history`, 60 s buckets, mid |
| Tick data | none public (trades/WebSocket need an API key) | `data-api /v2/trades?condition_id=`, per second |
| Fees (taker) | Θ·p(1−p), Θ = 0.11 web (0.0695 API, 70% rebated to 31 Dec) | 0.05·p(1−p) |

The old CLOB `prices-history` endpoint is retired and now returns an error.

**Time alignment (checked against the intl trade tape):** an intl bucket labelled `t` is the
price at `t`. A US point labelled `t` is the price at the **end** of minute `[t, t+60)`.
Simultaneous pairs are **US[t] ↔ intl[t+60]**. Mean |US mid − intl| is 0.024 with this shift,
0.128 without it. A naive same-timestamp join creates false "arbitrage" everywhere.

## First pass (7 days, minute series only)

1. **The venues settle differently in 1.13% of windows** (22 / 1,954). Strikes differ by a
   median of $2.2 (p90 $6.6, max $24.6) because the index and the averaging differ. Every
   disagreement happens when BTC finishes within about $8 of the strike.
2. **Box cost** at minute snapshots (12,042 boxes, intl half-spread 0.005; US uses real asks):

| Box cost < | Share of snapshots | Mean cost | Venues disagree | P&L/box gross | P&L/box after fees |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 1.00 | 23.3% | 0.971 | 1.7% | +0.020 | −0.009 |
| 0.98 | 8.4% | 0.942 | 2.7% | +0.037 | +0.006 |
| 0.96 | 4.1% | 0.915 | 3.1% | +0.067 | +0.034 |
| 0.94 | 2.2% | 0.887 | 3.7% | +0.090 | +0.058 |

   The result barely changes with an intl half-spread of 0.01 or 0.02. Cheap boxes occur in
   minutes 0–3 and almost never in the last minute.
3. **Liquidity:** median volume per window is about 171k shares on US and about $44k on intl.

## Why this is not yet proof of arbitrage

- **The snapshots are synchronous only to within seconds.** Prices in a 5m window move
  several cents per second near the strike, so part of every gap is a timing gap. A box
  at 0.83 is more likely to be noise than a fill you could get.
- **US price history is the top of the book only, with no depth.** The public US REST book
  sits behind a 30 s Cloudflare cache (`cache-control: max-age=30`; median age 16 s at
  read). Real-time US data needs the authenticated WebSocket.
- **Both legs must fill within the same second or two.** Each venue needs its own account
  and its own capital, and Polymarket US accepts US residents only.
- **Settlement-disagreement risk grows exactly where the boxes are cheap** (3–4% against
  1.1% overall). This happens when BTC is near the strike, which is also when the two
  indexes disagree.

**Next step:** synchronous sub-second data. Pair the intl per-second trade tape with a US
WebSocket feed (needs an API key), then recompute box costs with depth.
