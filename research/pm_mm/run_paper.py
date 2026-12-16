"""Paper test: market making for liquidity rewards on Polymarket prediction markets.

Read-only: public REST + market WebSocket; no orders are sent anywhere. For each selected
market, several virtual makers (pmresearch.pm_mm_paper.PaperMaker) quote two-sided against
the live book; fills come from live trades and crossed books with a queue model; rewards are
sampled once a minute with the official formula against the live competition (findings 09).

Every input event is also recorded raw (WebSocket messages with receive time, REST book
snapshots, reward-parameter refreshes) to raw/*.jsonl.gz, so the same run can be replayed
offline with other variants: research/pm_mm/replay_paper.py.

Selection: rewards >= --min-rate $/day, > --min-days to scheduled end, adjusted mid in
[0.10, 0.90], both best levels inside the reward spread v, at most 2 markets per event,
ranked by the snapshot reward per $ (pmresearch.pm_rewards.reward_estimate, join).
Plus up to --extra markets whose question contains --extra-query (default: Ornn compute).

Output: data/pm_mm/paper/<UTC>/{config.json, fills.jsonl, samples.jsonl, status.log, raw/}
Usage: uv run python -u research/pm_mm/run_paper.py --hours 72 --markets 40 --extra 15
Report: uv run python research/pm_mm/report_paper.py
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import gzip
import json
import time
from pathlib import Path

import websockets

from pmresearch.pm_clob import WS_FAST_RECONNECT, WS_MARKET, FeedLag, books, days_left, exch_lag_ms, reward_markets, session
from pmresearch.pm_mm_paper import ASK, BID, Book, PaperMaker, Params, to_yes_trade
from pmresearch.pm_rewards import adjusted_mid, reward_estimate

VARIANTS = {  # name: (back_cents, fill_model, latency_s)
    "join_q": (0.0, "queue", 1.0),
    "join_touch": (0.0, "touch", 1.0),
    "back1_q": (1.0, "queue", 1.0),
    "join_q_slow": (0.0, "queue", 5.0),
    "join_q_fast": (0.0, "queue", 0.25),
}


class Mkt:
    def __init__(self, info: dict, book: dict, variants: dict):
        self.info = info
        self.cid, self.question, self.event = info["cid"], info["question"], info.get("event")
        self.yes, self.no = info["yes"], info["no"]
        self.params = Params(info["v"], info["min_size"], info["rate"], info["tick"])
        self.book = Book()
        self.book.snapshot(book.get("bids", []), book.get("asks", []))
        self.shares = info["shares"]
        self.makers = {n: PaperMaker(n, self.shares, back_cents=b, fill_model=f, latency_s=lat)
                       for n, (b, f, lat) in variants.items()}
        self.trades = 0
        self.drift = 0

    def mid(self) -> float | None:
        bids, asks = self.book.levels()
        return adjusted_mid(bids, asks, self.params.min_size)


def market_info(m: dict, book: dict, capital: float) -> dict:
    tick = float(book.get("tick_size") or 0.01)
    b = Book()
    b.snapshot(book.get("bids", []), book.get("asks", []))
    spread = (b.best_ask() or 1) - (b.best_bid() or 0)
    return {"cid": m["condition_id"], "question": m["question"], "event": m.get("event_slug"),
            "yes": m["tokens"][0]["token_id"], "no": m["tokens"][1]["token_id"], "rate": m["rate"],
            "v": float(m["rewards_max_spread"]), "min_size": float(m["rewards_min_size"]), "tick": tick,
            "shares": round(capital / max(0.5, 1 - spread), 2), "end_date": m.get("end_date")}


class Engine:
    """Event-driven core shared by the live run and the offline replay."""

    def __init__(self, infos: list[dict], first_books: dict, variants: dict, out: Path | None, log=print):
        self.variants = variants
        self.mkts = [Mkt(i, first_books.get(i["yes"], {}), variants) for i in infos]
        self.by_token = {}
        for m in self.mkts:
            self.by_token[m.yes] = (m, True)
            self.by_token[m.no] = (m, False)
        self.fills = open(out / "fills.jsonl", "a") if out else None
        self.samples = open(out / "samples.jsonl", "a") if out else None
        self.log = log
        self.t0 = None
        self.last_sample = None
        self.nfills = 0
        # post-NEX staleness gate, per market: pull a market's quotes while its feed lags
        # (see pm_clob.FeedLag); self.lag is feed-wide and only reported
        self.lag = FeedLag()
        for m in self.mkts:
            m.lag, m.paused, m.fresh_since = FeedLag(), False, None
        self.pauses = 0

    # ---- events --------------------------------------------------------------------------
    def _record(self, m: Mkt, mk: PaperMaker, fl, now: float, kind: str, trade=(None, None)) -> None:
        for side, price, q in fl:
            self.nfills += 1
            if self.fills:
                self.fills.write(json.dumps({"t": now, "cid": m.cid, "maker": mk.name, "kind": kind, "side": side,
                                             "price": price, "q": q, "mid": m.mid(), "bb": m.book.best_bid(),
                                             "ba": m.book.best_ask(), "trade_p": trade[0], "trade_q": trade[1],
                                             "yes": mk.yes, "no": mk.no}) + "\n")

    def observe_lag(self, e: dict, lag: float, now: float) -> None:
        self.lag.observe(lag, now)
        mid = e.get("asset_id") or next((c.get("asset_id") for c in e.get("price_changes", [])), None)
        hit = self.by_token.get(mid)
        if hit:
            hit[0].lag.observe(lag, now)

    RESUME_S = 10.0  # hysteresis: requote only after this long without a stale reading

    def set_stale(self, m: Mkt, stale: bool, now: float) -> None:
        if stale:
            m.fresh_since = None
            if not m.paused:
                m.paused, self.pauses = True, self.pauses + 1
                for mk in m.makers.values():
                    mk.pull()
        elif m.paused:
            m.fresh_since = m.fresh_since or now
            if now - m.fresh_since >= self.RESUME_S:
                m.paused, m.fresh_since = False, None
                self.requote(m, now)

    def requote(self, m: Mkt, now: float) -> None:
        if m.paused:
            return
        for mk in m.makers.values():
            self._record(m, mk, mk.on_book(m.book, m.params, now), now, "cross")

    def resync_caps(self, m: Mkt, now: float) -> None:
        for mk in m.makers.values():
            for side in (BID, ASK):
                o = mk.orders[side]
                if o:
                    mk.on_level(side, o.price, m.book.size_at(side, o.price), now)

    def on_rest_books(self, bk: dict, now: float) -> None:
        for m in self.mkts:
            b = bk.get(m.yes)
            if not b:
                continue
            old = (m.book.best_bid(), m.book.best_ask())
            m.book.snapshot(b.get("bids", []), b.get("asks", []))
            if old != (m.book.best_bid(), m.book.best_ask()):
                m.drift += 1
            self.resync_caps(m, now)
            self.requote(m, now)

    def on_params(self, cur: dict) -> None:
        for m in self.mkts:
            x = cur.get(m.cid)
            m.params.rate_per_day = x["rate"] if x else 0.0
            if x:
                m.params.v_cents, m.params.min_size = x["v"], x["min_size"]

    def on_msg(self, e: dict, now: float) -> None:
        et = e.get("event_type")
        if et == "book":
            hit = self.by_token.get(e.get("asset_id"))
            if hit and hit[1]:
                m = hit[0]
                m.book.snapshot(e.get("bids", []), e.get("asks", []))
                self.resync_caps(m, now)
                self.requote(m, now)
        elif et == "price_change":
            touched = set()
            for c in e.get("price_changes", []):
                hit = self.by_token.get(c.get("asset_id"))
                if not hit or not hit[1]:
                    continue
                m = hit[0]
                side = BID if c["side"] == "BUY" else ASK
                p, sz = float(c["price"]), float(c["size"])
                m.book.set_level(side, p, sz)
                for mk in m.makers.values():
                    mk.on_level(side, p, sz, now)
                touched.add(m)
            for m in touched:
                self.requote(m, now)
        elif et == "last_trade_price":
            hit = self.by_token.get(e.get("asset_id"))
            if not hit:
                return
            m, is_yes = hit
            d, p = to_yes_trade(is_yes, e["side"], float(e["price"]))
            size = float(e["size"])
            m.trades += 1
            for mk in m.makers.values():
                self._record(m, mk, mk.on_trade(d, p, size), now, "trade", (p, size))
            self.requote(m, now)
        elif et == "tick_size_change":
            hit = self.by_token.get(e.get("asset_id"))
            if hit and hit[1]:
                hit[0].params.tick = float(e["new_tick_size"])

    # ---- clock ---------------------------------------------------------------------------
    def tick(self, now: float) -> None:
        if self.t0 is None:
            self.t0 = self.last_sample = now
            for m in self.mkts:
                self.requote(m, now)
        for m in self.mkts:
            self.set_stale(m, m.lag.stale(now), now)
        for m in self.mkts:
            for mk in m.makers.values():
                self._record(m, mk, mk.on_time(m.book, now), now, "cross")
        if now - self.last_sample >= 60:
            self.last_sample = now
            for m in self.mkts:
                mid = m.mid()
                row = {"t": round(now, 1), "cid": m.cid, "mid": mid, "bb": m.book.best_bid(), "ba": m.book.best_ask(),
                       "rate": m.params.rate_per_day, "mk": {}}
                for mk in m.makers.values():
                    share, _ = mk.sample_reward(m.book, m.params)
                    ob, oa = mk.orders[BID], mk.orders[ASK]
                    row["mk"][mk.name] = [round(share, 5), round(mk.reward, 4),
                                          round(mk.pnl(mid), 4) if mid is not None else None,
                                          round(mk.yes, 2), round(mk.no, 2),
                                          ob.price if ob else None, oa.price if oa else None,
                                          round(mk.capital(), 2), mk.fills]
                if self.samples:
                    self.samples.write(json.dumps(row) + "\n")
            if self.samples:
                self.samples.flush()
                self.fills.flush()

    def status(self, now: float) -> str:
        parts = []
        for n in self.variants:
            rew = sum(m.makers[n].reward for m in self.mkts)
            pnl = sum(m.makers[n].pnl(m.mid() or 0.5) for m in self.mkts)
            nf = sum(m.makers[n].fills for m in self.mkts)
            parts.append(f"{n}: rew {rew:.2f} pnl {pnl:+.2f} fills {nf}")
        return (f"{(now - self.t0) / 3600:5.1f}h trades {sum(m.trades for m in self.mkts)} "
                f"drift {sum(m.drift for m in self.mkts)} {self.lag.summary()} pauses {self.pauses} "
                f"paused-now {sum(m.paused for m in self.mkts)} | "
                + " | ".join(parts))


def select(s, args) -> tuple[list[dict], dict]:
    mk = [m for m in reward_markets(s, args.min_rate) if m.get("tokens") and len(m["tokens"]) == 2]
    now = dt.datetime.now(dt.UTC)
    mk = [m for m in mk if (days_left(m.get("end_date"), now) or 0) > args.min_days]
    bk = books(s, [m["tokens"][0]["token_id"] for m in mk])
    cand = []
    for m in mk:
        b = bk.get(m["tokens"][0]["token_id"])
        if not b:
            continue
        v, ms = float(m["rewards_max_spread"]), float(m["rewards_min_size"])
        e = reward_estimate(b, m["rate"], v, ms, args.capital, float(b.get("tick_size") or 0.01))
        if not e or not 0.10 <= e["mid"] <= 0.90:
            continue
        if (e["mid"] - e["bid"]) * 100 >= v or (e["ask"] - e["mid"]) * 100 >= v:
            continue
        cand.append((e["reward_per_1k_day"], m, b))
    cand.sort(key=lambda x: -x[0])
    out, per_event, seen = [], {}, set()

    def take(pool, limit, cap_per_event):
        n = 0
        for _, m, b in pool:
            if n >= limit:
                break
            ev = m.get("event_slug") or m["condition_id"]
            if m["condition_id"] in seen or per_event.get(ev, 0) >= cap_per_event:
                continue
            per_event[ev] = per_event.get(ev, 0) + 1
            seen.add(m["condition_id"])
            out.append((market_info(m, b, args.capital), b))
            n += 1

    if args.cids:
        wanted = set(json.loads(Path(args.cids).read_text()))
        take([c for c in cand if c[1]["condition_id"] in wanted], len(wanted), 99)
        return [i for i, _ in out], {i["yes"]: b for i, b in out}
    q = args.extra_query.lower()
    take([c for c in cand if q not in c[1]["question"].lower()], args.markets, 2)
    if args.extra:
        take([c for c in cand if q in c[1]["question"].lower()], args.extra, 3)
    return [i for i, _ in out], {i["yes"]: b for i, b in out}


class Raw:
    """Hourly gzip JSONL of every input event: {"t": recv time, "k": kind, "d": payload}."""

    def __init__(self, d: Path):
        self.d = d
        d.mkdir(exist_ok=True)
        self.f, self.hour = None, None

    def write(self, t: float, kind: str, data) -> None:
        h = time.strftime("%Y%m%dT%H", time.gmtime(t))
        if h != self.hour:
            if self.f:
                self.f.close()
            self.f, self.hour = gzip.open(self.d / f"{h}.jsonl.gz", "at"), h
        self.f.write(json.dumps({"t": round(t, 4), "k": kind, "d": data}, separators=(",", ":")) + "\n")

    def flush(self) -> None:
        if self.f:
            self.f.flush()


async def run(args) -> None:
    s = session()
    out = Path(args.out) / time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    out.mkdir(parents=True, exist_ok=True)
    infos, first = select(s, args)
    raw = Raw(out / "raw")
    raw.write(time.time(), "rest_books", first)
    (out / "config.json").write_text(json.dumps({**vars(args), "variants": VARIANTS, "markets": infos}, indent=1))
    status = open(out / "status.log", "a")

    def log(msg: str) -> None:
        line = f"{time.strftime('%m-%d %H:%M:%S')} {msg}"
        print(line, flush=True)
        status.write(line + "\n")
        status.flush()

    eng = Engine(infos, first, VARIANTS, out, log)
    log(f"run dir {out}; {len(eng.mkts)} markets, pool ${sum(m.params.rate_per_day for m in eng.mkts):,.0f}/day, "
        f"${args.capital:.0f} two-sided per market")
    for m in eng.mkts:
        log(f"  {m.params.rate_per_day:7.0f}/d v{m.params.v_cents} min{m.params.min_size:.0f} "
            f"tick{m.params.tick} sh{m.shares:.0f} mid {m.mid():.3f}  {m.question[:70]}")
    eng.tick(time.time())
    t_end = time.time() + args.hours * 3600

    async def ws_loop() -> None:
        ids = list(eng.by_token)
        while time.time() < t_end:
            try:
                async with websockets.connect(WS_MARKET, max_size=None, ping_interval=None) as ws:
                    await ws.send(json.dumps({"assets_ids": ids, "type": "market"}))
                    raw.write(time.time(), "ws_connect", None)

                    async def ping():
                        while True:
                            await asyncio.sleep(10)
                            await ws.send("PING")
                    pt = asyncio.create_task(ping())
                    try:
                        while time.time() < t_end:
                            msg = await asyncio.wait_for(ws.recv(), timeout=60)
                            if msg == "PONG":
                                continue
                            now = time.time()
                            ev = json.loads(msg)
                            raw.write(now, "ws", ev)
                            for e in ev if isinstance(ev, list) else [ev]:
                                lag = exch_lag_ms(e, now)
                                if lag is not None:
                                    eng.observe_lag(e, lag, now)
                                eng.on_msg(e, now)
                    finally:
                        pt.cancel()
            except Exception as ex:  # noqa: BLE001 - reconnect on any network error
                code = getattr(getattr(ex, "rcvd", None), "code", None)
                log(f"ws reconnect: {type(ex).__name__} code={code}: {str(ex)[:80]}")
                # 1013 = server delivery lag: the stream we had was stale, rejoin at once
                await asyncio.sleep(0.2 if code in WS_FAST_RECONNECT else 2)

    async def timers() -> None:
        last_sync = last_rew = last_status = last_flush = time.time()
        while time.time() < t_end:
            await asyncio.sleep(0.05)
            now = time.time()
            eng.tick(now)
            if now - last_flush >= 1:
                last_flush = now
                raw.flush()
            if now - last_sync >= 300:
                last_sync = now
                try:
                    bk = await asyncio.to_thread(books, s, [m.yes for m in eng.mkts])
                    now = time.time()
                    raw.write(now, "rest_books", bk)
                    eng.on_rest_books(bk, now)
                except Exception as ex:  # noqa: BLE001
                    log(f"resync failed: {type(ex).__name__}")
            if now - last_rew >= 6 * 3600:
                last_rew = now
                try:
                    cur = {x["condition_id"]: {"rate": x["rate"], "v": float(x["rewards_max_spread"]),
                                               "min_size": float(x["rewards_min_size"])}
                           for x in await asyncio.to_thread(reward_markets, s, 1.0)}
                    cur = {c: v for c, v in cur.items() if c in {m.cid for m in eng.mkts}}
                    raw.write(time.time(), "params", cur)
                    eng.on_params(cur)
                    log("reward params refreshed")
                except Exception as ex:  # noqa: BLE001
                    log(f"reward refresh failed: {type(ex).__name__}")
            if now - last_status >= args.status_s:
                last_status = now
                log(eng.status(now))

    await asyncio.gather(ws_loop(), timers())
    raw.flush()
    log("done")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, default=72)
    ap.add_argument("--markets", type=int, default=40)
    ap.add_argument("--extra", type=int, default=15, help="extra markets matching --extra-query")
    ap.add_argument("--extra-query", default="ornn")
    ap.add_argument("--capital", type=float, default=300, help="USD per market, two-sided")
    ap.add_argument("--min-rate", type=float, default=20)
    ap.add_argument("--min-days", type=float, default=7)
    ap.add_argument("--status-s", type=float, default=1800)
    ap.add_argument("--out", default="data/pm_mm/paper")
    ap.add_argument("--cids", help="JSON list of condition ids to quote (overrides --markets/--extra)")
    asyncio.run(run(ap.parse_args()))


if __name__ == "__main__":
    main()
