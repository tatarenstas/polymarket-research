"""Binance spot klines -> parquet (t open s, o, h, l, c, v, n trades, tbv taker-buy volume).

usage: fetch_klines.py SYMBOL INTERVAL t0 t1 out.parquet      (t0/t1 unix seconds)
Streams to parquet in day-sized batches so 1s data over weeks fits in little memory.
"""
import json
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

import pyarrow as pa
import pyarrow.parquet as pq

STEP = {"1s": 1, "1m": 60, "5m": 300}
SCHEMA = pa.schema([("t", pa.int64()), ("o", pa.float64()), ("h", pa.float64()), ("l", pa.float64()),
                    ("c", pa.float64()), ("v", pa.float64()), ("n", pa.int64()), ("tbv", pa.float64())])


def main():
    sym, iv, t0, t1, out = sys.argv[1], sys.argv[2], int(sys.argv[3]), int(sys.argv[4]), sys.argv[5]
    span = STEP[iv] * 1000  # seconds covered by one 1000-bar request

    def get(s):
        u = (f"https://api.binance.com/api/v3/klines?symbol={sym}&interval={iv}"
             f"&startTime={s * 1000}&endTime={(min(s + span, t1) - 1) * 1000}&limit=1000")
        for a in range(8):
            try:
                req = urllib.request.Request(u, headers={"User-Agent": "curl/8.7.1"})
                return json.load(urllib.request.urlopen(req, timeout=30))
            except Exception:
                time.sleep(1 + a)
        print("FAILED", s, flush=True)
        return []

    starts = list(range(t0, t1, span))
    per_batch = max(1, 86400 // span)
    w = pq.ParquetWriter(out, SCHEMA)
    total, last = 0, -1
    with ThreadPoolExecutor(4) as ex:
        for b in range(0, len(starts), per_batch):
            cols = {k: [] for k in SCHEMA.names}
            for k in ex.map(get, starts[b:b + per_batch]):
                for r in k:
                    t = r[0] // 1000
                    if t <= last:
                        continue
                    last = t
                    for name, v in zip(SCHEMA.names, (t, float(r[1]), float(r[2]), float(r[3]), float(r[4]),
                                                      float(r[5]), int(r[8]), float(r[9]))):
                        cols[name].append(v)
            w.write_table(pa.table(cols, schema=SCHEMA))
            total += len(cols["t"])
            print(b, len(starts), total, flush=True)
    w.close()
    print(sym, iv, total, "rows", flush=True)


if __name__ == "__main__":
    main()
