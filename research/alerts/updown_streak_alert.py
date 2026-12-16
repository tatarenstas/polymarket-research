"""Telegram alert when Polymarket "BTC Up or Down" windows resolve the same way N times in a row.

Fast path (~2 s after a window ends): the outcome is computed from Binance BTCUSDT 1 s closes as
  mean(close over [end-60, end)) >= mean(close over [start-60, start))  -> Up
which matched the official result in 98.3% of 2,026 December windows, and in 99.9% when the move
is >= 1 bp (93% of windows). Windows with a smaller move wait for the official result.
Official path: gamma event <prefix>-<start_ts> gives conditionId (cached), and the uncached CLOB
market endpoint reports the official winner (~30–40 s after window close, avoiding gamma's 5-min
CloudFront cache). Alerts are skipped if the target live window has < 30 s remaining.
Every fast result is later checked against the official one; on a mismatch the history is fixed
and, if an alert was based on it, a correction message is sent.

On start it backfills the last --backfill windows (official) silently to know the current streak.
Config (env, e.g. from a systemd EnvironmentFile):
  TG_BOT_TOKEN, TG_CHAT_ID   without them it runs dry (prints the message instead of sending)
Usage: python research/alerts/updown_streak_alert.py [--prefix btc-updown-5m] [--step 300] [--min 3]
       python research/alerts/updown_streak_alert.py --test   # send one test message and exit
Streak alerts carry a 1-minute BTCUSDT chart of the last 4 h (streak_chart.py, needs matplotlib);
if the chart fails, a plain text message is sent instead.
Read-only: public gamma and Binance endpoints, plus Telegram sendMessage / sendPhoto. No trading.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import time
import urllib.parse
import urllib.request
import uuid
from zoneinfo import ZoneInfo

try:
    from streak_chart import render as render_chart
except Exception:  # matplotlib missing: alerts still go out as text
    render_chart = None

KYIV = ZoneInfo("Europe/Kyiv")
UA = {"User-Agent": "curl/8.7.1"}


def get_json(url: str, tries: int = 4):
    for a in range(tries):
        try:
            return json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=10).read())
        except Exception:
            time.sleep(0.5 * (a + 1))
    return None


CID_CACHE: dict[int, str] = {}


def _clob_winner(cid: str) -> str | None:
    cm = get_json(f"https://clob.polymarket.com/markets/{cid}", tries=2)
    if not cm or not cm.get("closed"):
        return None
    for tok in cm.get("tokens", []):
        if tok.get("winner") and tok.get("outcome") in ("Up", "Down"):
            return tok["outcome"]
    return None


def official(prefix: str, ts: int) -> dict | None:
    """{'res': 'Up'|'Down'|None} using gamma for conditionId + uncached CLOB for live resolution."""
    cid = CID_CACHE.get(ts)
    if cid:
        return {"res": _clob_winner(cid)}
    e = get_json(f"https://gamma-api.polymarket.com/events?slug={prefix}-{ts}")
    if not e:
        return None
    m = e[0]["markets"][0]
    cid = m.get("conditionId")
    if cid:
        CID_CACHE[ts] = cid
    try:
        op = [float(x) for x in json.loads(m["outcomePrices"])]
    except Exception:
        op = [None, None]
    res = "Up" if op == [1.0, 0.0] else "Down" if op == [0.0, 1.0] else None
    if res is None and cid:
        res = _clob_winner(cid)
    return {"res": res}


def fast(symbol: str, start: int, step: int) -> tuple[str | None, float]:
    """Binance proxy: (side, |move| in bp); side None if data is missing."""
    k = get_json(f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval=1s"
                 f"&startTime={(start - 60) * 1000}&endTime={(start + step - 1) * 1000}&limit=1000", tries=3)
    if not k:
        return None, 0.0
    px = {int(r[0]) // 1000: float(r[4]) for r in k}
    a = [px[s] for s in range(start - 60, start) if s in px]
    b = [px[s] for s in range(start + step - 60, start + step) if s in px]
    if len(a) < 50 or len(b) < 50:
        return None, 0.0
    ma, mb = sum(a) / len(a), sum(b) / len(b)
    return ("Up" if mb >= ma else "Down"), abs(mb / ma - 1) * 1e4


def send(text: str) -> None:
    tok, chat = os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID")
    if not tok or not chat:
        print("[dry-run]\n" + text, flush=True)
        return
    data = urllib.parse.urlencode({"chat_id": chat, "text": text, "parse_mode": "HTML",
                                   "disable_web_page_preview": "true"}).encode()
    for a in range(3):
        try:
            urllib.request.urlopen(f"https://api.telegram.org/bot{tok}/sendMessage", data=data, timeout=15).read()
            return
        except Exception as ex:
            print(f"telegram error {type(ex).__name__}", flush=True)
            time.sleep(2 * (a + 1))


def send_photo(png: bytes, caption: str) -> bool:
    """sendPhoto with an HTML caption; False if it could not be sent."""
    tok, chat = os.getenv("TG_BOT_TOKEN"), os.getenv("TG_CHAT_ID")
    if not tok or not chat:
        print(f"[dry-run photo {len(png)} B]\n" + caption, flush=True)
        return True
    b = uuid.uuid4().hex
    parts = []
    for k, v in (("chat_id", chat), ("caption", caption), ("parse_mode", "HTML")):
        parts.append(f'--{b}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n{v}\r\n'.encode())
    parts.append(f'--{b}\r\nContent-Disposition: form-data; name="photo"; filename="chart.png"\r\n'
                 f'Content-Type: image/png\r\n\r\n'.encode() + png + b"\r\n")
    parts.append(f"--{b}--\r\n".encode())
    req = urllib.request.Request(f"https://api.telegram.org/bot{tok}/sendPhoto", data=b"".join(parts),
                                 headers={"Content-Type": f"multipart/form-data; boundary={b}"})
    for a in range(3):
        try:
            urllib.request.urlopen(req, timeout=30).read()
            return True
        except Exception as ex:
            print(f"telegram photo error {type(ex).__name__}", flush=True)
            time.sleep(2 * (a + 1))
    return False


def send_alert(text: str, symbol: str, first: int, end: int, side: str, step: int) -> None:
    png = None
    if render_chart:
        try:
            png = render_chart(symbol, first, end, side, step)
        except Exception as ex:
            print(f"chart error {type(ex).__name__}: {ex}", flush=True)
    if not (png and send_photo(png, text)):
        send(text)


def hm(ts: int) -> str:
    return dt.datetime.fromtimestamp(ts, KYIV).strftime("%H:%M")


def now_s() -> str:
    return dt.datetime.now(KYIV).strftime("%m-%d %H:%M:%S")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--prefix", default="btc-updown-5m")
    ap.add_argument("--symbol", default="BTCUSDT", help="Binance symbol for the fast path")
    ap.add_argument("--step", type=int, default=300, help="window length, s")
    ap.add_argument("--min", type=int, default=3, help="alert when the streak reaches this length")
    ap.add_argument("--min-bp", type=float, default=1.0, help="fast path only when |move| >= this, bp")
    ap.add_argument("--backfill", type=int, default=24)
    ap.add_argument("--test", action="store_true")
    args = ap.parse_args()
    name = args.prefix.replace("-updown-", " ").upper()
    if args.test:
        cur = int(time.time()) // args.step * args.step
        send_alert(f"✅ Тест: сповіщення про серії {name} працюють (поріг {args.min} поспіль). "
                   f"Графік: останні 4 год, 1m; підсвічено останні 3 вікна (для прикладу).",
                   args.symbol, cur - 3 * args.step, cur, "Up", args.step)
        return

    step = args.step
    res: dict[int, str] = {}        # window start -> 'Up' | 'Down' | '?'
    src: dict[int, str] = {}        # 'fast' | 'official'
    alerted: dict[int, int] = {}    # window start whose result triggered an alert -> streak length sent
    cur = int(time.time()) // step * step
    for ts in range(cur - args.backfill * step, cur, step):
        w = official(args.prefix, ts)
        if w and w["res"]:
            res[ts], src[ts] = w["res"], "official"
    nxt = max(res) + step if res else cur - step

    def streak(upto: int) -> tuple[str | None, int]:
        side = res.get(upto)
        if side not in ("Up", "Down"):
            return None, 0
        n, t = 0, upto
        while res.get(t) == side:
            n += 1
            t -= step
        return side, n

    def alert(ts: int, tag: str) -> None:
        s, n = streak(ts)
        live = ts + step
        rem = live + step - time.time()
        print(f"{now_s()} {hm(ts)} -> {res[ts]} ({tag})  streak {n} {s}", flush=True)
        if s and n >= args.min:
            if rem < 30:
                print(f"{now_s()} skip stale alert for {hm(live)}–{hm(live + step)} ({rem:.0f}s left)", flush=True)
                return
            first = ts - (n - 1) * step
            arrow = "🟢⬆️" if s == "Up" else "🔴⬇️"
            note = " ⚡ за Binance, офіційно ще перевіряю" if tag == "fast" else f" (офіційно, залишилось {int(rem // 60)}:{int(rem % 60):02d})"
            send_alert(f"{arrow} <b>{name}: {n} × {s} поспіль</b>\n"
                       f"Вікна {hm(first)}–{hm(ts + step)} (Київ){note}\n"
                       f"Поточне вікно {hm(live)}–{hm(live + step)}: https://polymarket.com/event/{args.prefix}-{live}",
                       args.symbol, first, ts + step, s, step)
            alerted[ts] = n

    pending: set[int] = {t for t in res if src[t] != "official"}
    fast_checked: set[int] = set()
    last_poll: dict[int, float] = {}
    print(f"{now_s()} start: {len(res)} windows backfilled, streak {streak(max(res))[1] if res else 0}, next {hm(nxt)}", flush=True)
    while True:
        t = time.time()
        # 1) fast path right after the window ends; small moves poll uncached CLOB every ~3 s
        if t >= nxt + step + 1.5:
            if nxt not in fast_checked:
                side, bp = fast(args.symbol, nxt, step)
                if side is not None:
                    fast_checked.add(nxt)
                    if bp >= args.min_bp:
                        res[nxt], src[nxt] = side, "fast"
                        pending.add(nxt)
                        alert(nxt, "fast")
                        nxt += step
                        continue
            if t - last_poll.get(nxt, 0.0) >= 3.0:
                last_poll[nxt] = t
                w = official(args.prefix, nxt)
                if w and w["res"]:
                    res[nxt], src[nxt] = w["res"], "official"
                    alert(nxt, "official")
                    nxt += step
                    continue
            if t > nxt + step + 1800:
                res[nxt], src[nxt] = "?", "official"
                print(f"{now_s()} skip {hm(nxt)}: unresolved after 30 min", flush=True)
                nxt += step
                continue
        # 2) verify fast results against CLOB official (~45 s after window end, every 10 s)
        for ts in sorted(pending):
            if t < ts + step + 45 or t - last_poll.get(ts, 0.0) < 10.0:
                continue
            last_poll[ts] = t
            w = official(args.prefix, ts)
            if not w or not w["res"]:
                if t > ts + step + 1800:
                    pending.discard(ts)
                continue
            pending.discard(ts)
            src[ts] = "official"
            if w["res"] != res[ts]:
                old = res[ts]
                res[ts] = w["res"]
                print(f"{now_s()} CORRECTION {hm(ts)}: fast {old}, official {w['res']}", flush=True)
                hit = [a for a in alerted if a >= ts]
                if hit:
                    send(f"⚠️ <b>{name}: виправлення</b>\nВікно {hm(ts)}–{hm(ts + step)} офіційно закрилось "
                         f"<b>{w['res']}</b>, а не {old}. Попереднє сповіщення про серію недійсне.")
        for k in [k for k in res if k < nxt - 300 * step]:
            res.pop(k, None)
            src.pop(k, None)
            alerted.pop(k, None)
            CID_CACHE.pop(k, None)
            fast_checked.discard(k)
            last_poll.pop(k, None)
        time.sleep(0.5)


if __name__ == "__main__":
    main()
