"""Render a TradingView-style 1-minute BTCUSDT candle chart (PNG bytes) for the streak alert.

White background, hollow up candles and filled down candles, a dotted last-price line with a black
price tag, Kyiv time on the x axis. The 5-minute windows of the streak are shaded (green for Up,
red for Down) and the start of the current window is marked with a dashed line.
Data: public Binance klines. Read-only.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import time
import urllib.request
from zoneinfo import ZoneInfo

import matplotlib

matplotlib.use("Agg")
import matplotlib.dates as mdates  # noqa: E402
import matplotlib.pyplot as plt  # noqa: E402
from matplotlib.patches import Rectangle  # noqa: E402

KYIV = ZoneInfo("Europe/Kyiv")
UA = {"User-Agent": "curl/8.7.1"}


def klines_1m(symbol: str, end_ts: int, minutes: int) -> list[tuple[int, float, float, float, float]]:
    """[(open_ts, o, h, l, c)] for the `minutes` candles ending at end_ts (exclusive, the live one included)."""
    url = (f"https://api.binance.com/api/v3/klines?symbol={symbol}&interval=1m"
           f"&startTime={(end_ts - minutes * 60) * 1000}&limit={min(minutes + 5, 1000)}")
    for a in range(3):
        try:
            k = json.loads(urllib.request.urlopen(urllib.request.Request(url, headers=UA), timeout=10).read())
            return [(int(r[0]) // 1000, float(r[1]), float(r[2]), float(r[3]), float(r[4])) for r in k]
        except Exception:
            time.sleep(0.5 * (a + 1))
    return []


def render(symbol: str, streak_start: int, streak_end: int, side: str, step: int = 300,
           hours: float = 4.0, now: int | None = None) -> bytes | None:
    """PNG of the last `hours` of 1m candles; streak windows [streak_start, streak_end) shaded."""
    now = now or int(time.time())
    k = klines_1m(symbol, now, int(hours * 60))
    if len(k) < 10:
        return None
    tz = KYIV
    # Center each 1m candle at open_ts + 30s so 5m window boundaries fall cleanly between candles
    t = [dt.datetime.fromtimestamp(r[0] + 30, tz) for r in k]
    w = 1 / 1440 * 0.66  # candle body width in days

    fig, ax = plt.subplots(figsize=(12.8, 7.2), dpi=200)
    fig.patch.set_facecolor("white")
    ax.set_facecolor("white")

    # Streak windows: light shading, solid line at each window start, dashed line at start price
    # (open of its first 1m candle); current live window shaded light blue
    col = "#089981" if side == "Up" else "#f23645"
    opens = {r[0]: r[1] for r in k}
    def xs(ts: int) -> float:
        return mdates.date2num(dt.datetime.fromtimestamp(ts, tz))
    ax.axvspan(xs(streak_start), xs(streak_end), color=col, alpha=0.08, lw=0, zorder=0)
    ax.axvspan(xs(streak_end), xs(streak_end + step), color="#2962ff", alpha=0.05, lw=0, zorder=0)
    starts = list(range(streak_start, streak_end, step))
    for s0 in starts:
        ax.axvline(xs(s0), color=col, lw=1.35, alpha=0.9, zorder=1)
        if s0 in opens:
            ax.hlines(opens[s0], xs(s0), xs(s0 + step), color=col, lw=1.6, ls=(0, (4, 2)), zorder=4)
        ax.text(xs(s0) + step / 86400 / 2, 0.992, "▲" if side == "Up" else "▼",
                transform=ax.get_xaxis_transform(), ha="center", va="top",
                fontsize=11, fontweight="bold", color=col, zorder=5)
    ax.axvline(xs(streak_end), color="#2962ff", lw=1.45, ls="--", zorder=1)
    if streak_end in opens:
        ax.hlines(opens[streak_end], xs(streak_end), xs(streak_end + step), color="#2962ff", lw=1.6,
                  ls=(0, (4, 2)), zorder=4)
    ax.text(xs(streak_end) + step / 86400 / 2, 0.992, "?", transform=ax.get_xaxis_transform(),
            ha="center", va="top", fontsize=11, fontweight="bold", color="#2962ff", zorder=5)

    for (ts, o, h, l, c), x in zip(k, t):
        xn = mdates.date2num(x)
        up = c >= o
        ax.vlines(xn, l, h, color="#131722", lw=1.0, zorder=2)
        lo, hi = min(o, c), max(o, c)
        ax.add_patch(Rectangle((xn - w / 2, lo), w, max(hi - lo, (h - l) * 0.002 + 0.01),
                               facecolor="white" if up else "#131722", edgecolor="#131722", lw=0.95, zorder=3))

    last = k[-1][4]
    ax.axhline(last, color="#131722", lw=0.95, ls=(0, (1, 2)), zorder=1)
    lo = min(r[3] for r in k)
    hi = max(r[2] for r in k)
    span = hi - lo or 1.0
    ylo, yhi = lo - span * 0.06, hi + span * 0.09
    ax.set_ylim(ylo, yhi)
    ax.set_xlim(xs(k[0][0]) - 2 / 1440, max(xs(k[-1][0] + 60), xs(streak_end + step)) + 10 / 1440)

    # Axes styling: price on the left like the reference, no box
    for sp in ax.spines.values():
        sp.set_visible(False)
    ax.yaxis.tick_left()
    ax.tick_params(axis="both", length=0, labelsize=11, colors="#131722")
    ax.yaxis.set_major_formatter(matplotlib.ticker.FuncFormatter(lambda v, _: f"{v:,.2f}"))
    ax.xaxis.set_major_locator(mdates.MinuteLocator(byminute=[0, 15, 30, 45], tz=tz))
    ax.xaxis.set_major_formatter(mdates.DateFormatter("%H:%M", tz=tz))
    for lab in ax.get_xticklabels():
        if lab.get_text().endswith(":00"):
            lab.set_fontweight("bold")
    ax.annotate(f"{last:,.2f}", xy=(0, last), xycoords=("axes fraction", "data"), xytext=(-5, 0),
                textcoords="offset points", ha="right", va="center", fontsize=11, color="white",
                fontweight="bold", bbox=dict(boxstyle="square,pad=0.32", fc="#131722", ec="#131722"), zorder=5)

    o, c = k[-1][1], k[-1][4]
    h, l = k[-1][2], k[-1][3]
    chg = c - k[-2][4] if len(k) > 1 else 0.0
    pct = chg / k[-2][4] * 100 if len(k) > 1 else 0.0
    sign = "+" if chg >= 0 else "−"
    ax.set_title(f"Bitcoin / TetherUS · 1 · Binance   O{o:,.2f}  H{h:,.2f}  L{l:,.2f}  C{c:,.2f}  "
                 f"{sign}{abs(chg):,.2f} ({sign}{abs(pct):.2f}%)", loc="left", fontsize=12, color="#131722", pad=8)
    stamp = dt.datetime.fromtimestamp(now, tz).strftime("%b %d, %Y %H:%M Київ")
    ax.text(0.0, 1.055, stamp, transform=ax.transAxes, fontsize=10, color="#666", ha="left", va="bottom")
    ax.text(1.0, -0.075, "лінія — початок 5m-вікна серії, пунктир — ціна старту вікна; синє — поточне вікно",
            transform=ax.transAxes, fontsize=9.5, color="#777", ha="right", va="top")

    fig.tight_layout(rect=(0.01, 0.03, 0.99, 0.96))
    # Hide y-tick labels colliding with the current-price badge
    fig.canvas.draw()
    for tick, val in zip(ax.yaxis.get_major_ticks(), ax.get_yticks()):
        if abs(val - last) < (yhi - ylo) * 0.045:
            tick.label1.set_visible(False)

    buf = io.BytesIO()
    fig.savefig(buf, format="png", dpi=200)
    plt.close(fig)
    return buf.getvalue()


if __name__ == "__main__":  # quick local render: python streak_chart.py out.png
    import sys

    now = int(time.time())
    cur = now // 300 * 300
    png = render("BTCUSDT", cur - 4 * 300, cur, "Down", now=now)
    open(sys.argv[1] if len(sys.argv) > 1 else "streak_chart.png", "wb").write(png or b"")
