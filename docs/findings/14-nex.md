# 14 — NEX: what Polymarket's new matching engine changes for this repo

*Written 2026-12-16, two days after launch. Our own checks were run from the Helsinki
research server; third-party numbers are marked as such. Not investment advice.*

## 1. What NEX is

NEX is Polymarket's new matching engine, rewritten in Rust and running in AWS eu-west-2
(London). It replaced the old CLOB engine on **2026-12-14**:
- maintenance from ~07:55 UTC, during which the CLOB returned HTTP 403 "exchange is in maintenance mode";
- live from ~08:30 UTC.

Announced: order placement up to ~200× faster, cancels ~180× faster, 10× throughput, a
reliable cancel-all, and changes to some private order queries.

**The change that matters most economically is the taker hold.** Taker (marketable) orders
wait **150 ms** before they match, and this drops to **100 ms on 2026-12-18**. Maker cancels
are not delayed (~20 ms). A maker who watches CEX feeds can therefore cancel a stale quote
before a sniper's order executes. That removes much of the latency race behind our pre-NEX
conclusion that Up/Down market making needs London co-location.

## 2. Endpoint audit (2026-12-16)

Every Polymarket endpoint this repo uses was called live:

| Endpoint | Status | Action taken |
| --- | --- | --- |
| CLOB `GET /prices-history` | **410 Gone** ("CLOB price history has been retired") | `research/pm_signal/updown_futures.py` moved to data-api `/v2/prices-history` (`token_id`, `start`, `end`, `bucket_seconds`) |
| data-api `GET /trades` (v1) | 410 Gone | Not used; we already use `/v2/trades` |
| data-api `/v2/trades`, `/v2/prices-history` | OK | — |
| Gamma `/events`, `/events/keyset` | OK. Markets now expose `feeSchedule`, `feeType`, `makerRebatesFeeShareBps` | Fees read from here, see §3 |
| CLOB `/book`, `POST /books`, `/markets/{cid}`, `/midpoint`, `/tick-size`, `/fee-rate`, `/rewards/markets/multi`, `/time` | OK, same fields. Books add `version: "v2"` | — |
| WS `/ws/market` | OK, same event types. `price_change` adds `best_bid`, `best_ask`, `epoch` | Staleness gate added, see §4 |
| Perps `/v1/info/tickers`, WS | OK | — |

## 3. Fees (live gamma `feeSchedule`, 2026-12-16)

The taker fee per share at price p is `rate · p(1 − p)`. Makers pay nothing and get back a
share of that fee as a rebate.

| Markets | feeType | rate | Fee at p = 0.50 | Maker rebate |
| --- | --- | --- | --- | --- |
| BTC Up/Down 5m, 15m | `crypto_btc_5m_15m_fees` | 0.05 | 1.25¢ per share (2.5% of notional) | 20% of the taker fee (0.25¢) |
| ETH, SOL, XRP Up/Down 5m, 15m | `crypto_fees_v2` | 0.01 | 0.25¢ per share | 20% (0.05¢) |

- Earlier notes assumed tiered rebates of 3–15%. Gamma now reports `rebateRate 0.2`.
- The BTC fee is 5× the alt fee. Per third-party measurements (tickzero), net-of-fee taker markouts turned positive on ETH 15m but stayed negative on BTC 5m. For a maker, BTC is the better market: there are more losing takers and a larger rebate.
- `src/pmresearch/pm_fees.py` reads the schedule from a gamma market (`FeeSchedule.from_gamma`). Its constants `BTC_UPDOWN` and `CRYPTO_V2` replace the `0.05·p(1−p)` that was hard-coded in `research/updown_signals/`.

## 4. Feed latency and the 2026-12-15 incident

**Our measurement (Helsinki → `/ws/market`, receive time minus the exchange `timestamp`):**
- quiet hours: ~16–20 ms p50, ~30–70 ms p99;
- during the incident (2026-12-15 00:00–03:15 UTC): the median stayed ~20 ms, but
  **20–40% of messages arrived 1–5 s late** (p95 4.2–4.9 s).

The lateness was concentrated:
- 28 of our 114 markets had most messages late, while 57 had almost none;
- it came in bursts.

The server dropped sockets ("1013 server delivery lag" per tickzero; our recorder saw
`no close frame` and `1001 going away` reconnects). The engine kept matching throughout, so
a client trusting the feed would have acted on quotes that no longer existed.

**Changes made:**
- `pm_clob.exch_lag_ms` and `pm_clob.FeedLag` measure the lag. `book` snapshots are excluded, because the snapshot sent on subscribe is stamped with the book's last change.
- `run_paper.py` keeps **one gate per market**: it pulls that market's quotes when the median lag over 5 s exceeds 1 s, and requotes after 10 s without a stale reading.
  - A feed-wide median gate would never have fired in this incident.
  - Replayed on our recorded raw feed:

    | Hour | Market time paused | Notes |
    | --- | --- | --- |
    | 2026-12-15 01:00 (incident) | 22% | 59 markets affected |
    | 2026-12-15 10:00 | 2.6% | — |
    | 2026-12-16 08:00 (normal) | ~0% | — |
- Reconnects after close codes 1001, 1012 and 1013 now happen at once (0.2 s) instead of after 2 s.
- `PaperMaker.pull()` models the immediate cancel-all.
- The running 7-day `pm-paper` service (started 2026-12-14) was **not** restarted, to keep its series intact. The gate applies from the next run.

## 5. Third-party measurements (@0xvacola / tickzero, AWS Dublin, first 24 h)

These are not reproduced by us yet.

**BTC 5m book:**
- spread pinned at 1¢ 99.4–99.7% of the time (was 87%);
- best-ask depth 2.3–3.5× higher, a queue of ~1,000 shares;
- smaller, more frequent trades.

**Makers protect themselves:**
- 0–500 ms after a ≥ 3 bp BTC jump, 95% of depth removed near the touch was maker cancels and only 4.8% taker fills;
- maker 5 s markout +0.30…+0.34¢ (was +0.24¢);
- depth that survives near the touch: 50% at +100 ms, 43% at +150 ms after a jump. The 100 ms hold on Dec 18 moves the 100–150 ms cancels outside the protection.

**CEX signal:**
- on exchange clocks, Binance USD-M and Bybit lead;
- by arrival in Dublin, Deribit is first but noisy (5.5% false jumps); Bybit has the best precision (1.7% false, 78% confirmed);
- Binance spot reaches Europe ~109 ms after its Tokyo engine; private fibre cuts that by ~40 ms.

**Settlement:**
- the Chainlink Data Streams publish delay is ~0.93 s;
- USD venues sit ~8 bp below Binance BTCUSDT;
- raw Binance at expiry gets the direction wrong in 17–18% of windows, but only 1.8% (5m) after a basis adjustment.
- Our streak alert compares 60 s Binance means at start and end, so the basis largely cancels out. It matched the official result in 98.3% of December windows.

## 6. What this means for earlier findings

| Finding | Status after NEX |
| --- | --- |
| Up/Down retail vs makers (13 series, 3.1M trades): retail loses ~2.5% to makers; bots take −0.7% from makers; net maker edge ≈ 0 | Valid as pre-NEX history. **Re-test:** the hold should cut the bot share |
| Fair-value Up/Down maker on December flow loses 2–11%; the market's Brier score beats a Binance N(d2) model | The simulation assumed 1–5 s reaction and no hold. **Re-test** with ms CEX data and the hold modelled. The model-vs-market accuracy result is unaffected |
| Liquidity-reward maker on slow markets (`09`, paper test on 114 markets) | Mostly unaffected: prices move over hours, not milliseconds. Use the per-market staleness gate |
| H1–H5 backtests on the HF tape | Historical; unaffected |
| Taker signals, streaks, calibration (`updown_signals/`) | Unaffected; fees now come from `pm_fees` |

## 7. Open questions, in order

1. Our true end-to-end time (CEX tick → decision → NEX cancel accepted) from Helsinki and
   from London, and whether cancels really skip the hold. This is cheap, so measure first.
2. Record BTC 5m/15m L2 and trades plus Binance, Bybit and Deribit with ms receive stamps,
   before and after the 100 ms hold on Dec 18. Then simulate a CEX-triggered cancel maker
   with the real queue.
3. Whether maker markouts stay positive after Dec 18.
4. If live sports drop their 1 s delay, sports markets become worse for makers.
