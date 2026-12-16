"""Read-only latency probe of Polymarket's CLOB (Nex) from this machine. Places no orders.

1. network: DNS, TCP connect, TLS handshake to the CLOB REST and market-websocket hosts;
2. REST: round-trip time of GET /time, /book, /midpoint on a kept-alive HTTP/2 connection;
3. websocket, for --minutes: Polymarket market channel for the live BTC Up/Down 5m windows plus
   the Binance btcusdt@trade stream. Reports
   - receive time minus the server's own message timestamp (one-way delay, clock-sync dependent);
   - how fast the Up-token mid follows Binance: correlation of 100 ms mid changes with Binance
     returns at lags -1..+3 s, on exchange timestamps (our own network delay cancels out).

usage: latency_probe.py [--minutes 15] [--out probe.jsonl]
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import socket
import ssl
import statistics as st
import time

import httpx
import orjson
import websockets

CLOB = "clob.polymarket.com"
WS_PM = "wss://ws-subscriptions-clob.polymarket.com/ws/market"
WS_BN = "wss://stream.binance.com:9443/ws/btcusdt@trade"
UA = {"User-Agent": "curl/8.7.1"}


def pct(xs, ps=(50, 90, 99)):
    xs = sorted(xs)
    if not xs:
        return "n=0"
    return "  ".join(f"p{p} {xs[min(len(xs) - 1, int(len(xs) * p / 100))]:7.1f}" for p in ps) + f"  n={len(xs)}"


def net_timings(host, n=10):
    dns, tcp, tls = [], [], []
    for _ in range(n):
        t0 = time.perf_counter()
        ip = socket.getaddrinfo(host, 443, socket.AF_INET, socket.SOCK_STREAM)[0][4][0]
        t1 = time.perf_counter()
        s = socket.create_connection((ip, 443), timeout=10)
        t2 = time.perf_counter()
        ss = ssl.create_default_context().wrap_socket(s, server_hostname=host)
        t3 = time.perf_counter()
        ss.close()
        dns.append((t1 - t0) * 1e3)
        tcp.append((t2 - t1) * 1e3)
        tls.append((t3 - t2) * 1e3)
        time.sleep(0.2)
    print(f"  {host} ({ip})")
    print(f"    DNS  {pct(dns)}\n    TCP  {pct(tcp)}   <- network RTT to the edge\n    TLS  {pct(tls)}")


def live_windows(c, k=4):
    now = int(time.time()) // 300 * 300
    out = []
    for T in range(now, now + 300 * k, 300):
        r = c.get(f"https://gamma-api.polymarket.com/events?slug=btc-updown-5m-{T}")
        ev = r.json()
        if ev:
            m = ev[0]["markets"][0]
            out.append((T, json.loads(m["clobTokenIds"])))
    return out


def rest_timings(c, token, n=100):
    res = {}
    for name, url in (("GET /time", f"https://{CLOB}/time"),
                      ("GET /book", f"https://{CLOB}/book?token_id={token}"),
                      ("GET /midpoint", f"https://{CLOB}/midpoint?token_id={token}")):
        xs = []
        for _ in range(n):
            t0 = time.perf_counter()
            r = c.get(url)
            xs.append((time.perf_counter() - t0) * 1e3)
            assert r.status_code == 200, (url, r.status_code)
            time.sleep(0.1)
        res[name] = xs
        print(f"    {name:<14} {pct(xs)} ms")
    print("    headers:", {k: v for k, v in r.headers.items() if k.lower() in ("server", "cf-ray", "via")})
    return res


async def ws_capture(windows, minutes, out):
    tokens = {tok[0]: T for T, tok in windows}           # Up token -> window start
    all_ids = [t for _, tok in windows for t in tok]
    stop = time.time() + minutes * 60
    f = open(out, "wb", buffering=1 << 20)

    def w(rec):
        f.write(orjson.dumps(rec) + b"\n")

    async def pm():
        while time.time() < stop:
            try:
                async with websockets.connect(WS_PM, ping_interval=None, max_size=None) as ws:
                    await ws.send(json.dumps({"assets_ids": all_ids, "type": "market"}))

                    async def pinger():
                        while True:
                            await asyncio.sleep(10)
                            await ws.send("PING")
                    pt = asyncio.create_task(pinger())
                    while time.time() < stop:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5)
                        except asyncio.TimeoutError:
                            continue
                        rt = time.time()
                        if raw == "PONG":
                            continue
                        msgs = orjson.loads(raw)
                        for m in msgs if isinstance(msgs, list) else [msgs]:
                            ev = m.get("event_type")
                            ts = float(m.get("timestamp") or 0) / 1e3
                            if ev == "price_change":
                                for pc in m.get("price_changes", []):
                                    if pc.get("asset_id") in tokens and pc.get("best_bid") and pc.get("best_ask"):
                                        w({"k": "pm", "rt": rt, "ts": ts, "a": pc["asset_id"],
                                           "bb": float(pc["best_bid"]), "ba": float(pc["best_ask"])})
                            elif ev in ("book", "last_trade_price", "best_bid_ask", "tick_size_change"):
                                rec = {"k": "pm_" + ev, "rt": rt, "ts": ts, "a": m.get("asset_id")}
                                if ev == "book" and m.get("bids") and m.get("asks") and m.get("asset_id") in tokens:
                                    rec.update(bb=max(float(x["price"]) for x in m["bids"]),
                                               ba=min(float(x["price"]) for x in m["asks"]))
                                w(rec)
                    pt.cancel()
            except Exception as e:  # reconnect
                print("pm ws error", repr(e)[:120], flush=True)
                await asyncio.sleep(1)

    async def bn():
        while time.time() < stop:
            try:
                async with websockets.connect(WS_BN, max_size=None) as ws:
                    while time.time() < stop:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=5)
                        except asyncio.TimeoutError:
                            continue
                        rt = time.time()
                        m = orjson.loads(raw)
                        w({"k": "bn", "rt": rt, "ts": m["T"] / 1e3, "E": m["E"] / 1e3, "p": float(m["p"])})
            except Exception as e:
                print("bn ws error", repr(e)[:120], flush=True)
                await asyncio.sleep(1)

    await asyncio.gather(pm(), bn())
    f.close()
    return tokens


def analyse(out, tokens):
    pm, bn, other = [], [], {}
    for line in open(out):
        r = orjson.loads(line)
        if r["k"] == "bn":
            bn.append(r)
        elif r["k"] == "pm":
            pm.append(r)
        else:
            other.setdefault(r["k"], []).append((r["rt"] - r["ts"]) * 1e3 if r["ts"] else None)
    print(f"\n[3] websocket ({len(pm)} PM price changes on Up tokens, {len(bn)} Binance trades)")
    print(f"    PM price_change     receive - server ts  {pct([(r['rt'] - r['ts']) * 1e3 for r in pm if r['ts']])} ms")
    for k, xs in other.items():
        xs = [x for x in xs if x is not None]
        if xs:
            print(f"    {k:<19} receive - server ts  {pct(xs)} ms")
    print(f"    Binance trade       receive - trade T    {pct([(r['rt'] - r['ts']) * 1e3 for r in bn])} ms")

    # 100 ms grid, only while the Up token's window is live and mid in 0.1..0.9
    step = 0.1
    bpx = {}
    for r in bn:
        bpx[int(r["ts"] / step)] = r["p"]
    for clock in ("ts", "rt"):
        mids = {}
        for r in pm:
            T = tokens.get(r["a"])
            t = r[clock]
            if T is None or not (T + 5 <= t <= T + 295):
                continue
            mid = (r["bb"] + r["ba"]) / 2
            if 0.1 < mid < 0.9 and r["ba"] - r["bb"] <= 0.03:
                mids[int(t / step)] = mid
        if not mids or not bpx:
            continue
        lo, hi = max(min(mids), min(bpx)), min(max(mids), max(bpx))
        mser, bser, lm, lb = {}, {}, None, None
        for g in range(lo, hi + 1):
            lm = mids.get(g, lm)
            lb = bpx.get(g, lb)
            mser[g], bser[g] = lm, lb
        print(f"    corr(Up mid change over 100 ms, Binance log-return lagged by L) on {'server' if clock == 'ts' else 'receive'} clocks:")
        best = None
        for L10 in range(-10, 31, 2):   # L in 100 ms units; L>0: Binance earlier
            xs, ys = [], []
            for g in range(lo + 40, hi - 40):
                a, b = bser.get(g - L10), bser.get(g - L10 + 1)
                m0, m1 = mser.get(g), mser.get(g + 1)
                if None in (a, b, m0, m1):
                    continue
                xs.append(math.log(b / a))
                ys.append(m1 - m0)
            if len(xs) < 1000 or st.pstdev(xs) == 0 or st.pstdev(ys) == 0:
                continue
            r_ = st.correlation(xs, ys)
            best = max(best or (r_, L10), (r_, L10))
            print(f"      L {L10 * 100:+5d} ms  corr {r_:+.3f}")
        if best:
            print(f"      peak at {best[1] * 100:+d} ms (Binance leads Polymarket by this much)")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=float, default=15)
    ap.add_argument("--out", default="probe.jsonl")
    a = ap.parse_args()
    print(time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime()))
    print("[1] network")
    net_timings(CLOB)
    net_timings("ws-subscriptions-clob.polymarket.com")
    net_timings("stream.binance.com")
    c = httpx.Client(http2=True, headers=UA, timeout=10)
    wins = live_windows(c, k=int(a.minutes // 5) + 2)
    print(f"[2] REST (kept-alive HTTP/2), token of window {wins[0][0]}")
    c.get(f"https://{CLOB}/time")
    rest_timings(c, wins[0][1][0])
    tokens = asyncio.run(ws_capture(wins, a.minutes, a.out))
    analyse(a.out, tokens)


if __name__ == "__main__":
    main()
