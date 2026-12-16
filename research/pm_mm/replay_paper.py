"""Replay a recorded paper run (raw/*.jsonl.gz) through the same Engine with other variants.

The live run records every WebSocket message with its receive time, every REST book
snapshot and every reward-parameter refresh. Replaying them through run_paper.Engine with
a 50 ms clock reproduces the live makers closely (same events, 50 ms clock grid) and lets us test other quote placements,
latencies and fill models on the same tick-level history.

Usage:
  uv run python research/pm_mm/replay_paper.py data/pm_mm/paper/<run> [--variants grid] [--out DIR]
Writes fills.jsonl / samples.jsonl / config.json to --out (default <run>/replay_<name>),
so research/pm_mm/report_paper.py works on it unchanged.
"""

from __future__ import annotations

import argparse
import gzip
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
from run_paper import VARIANTS, Engine  # noqa: E402

GRIDS = {
    "live": VARIANTS,
    "grid": {  # name: (back_cents, fill_model, latency_s)
        **{f"b{b}_lat{lat}": (b, "queue", lat) for b in (0, 1, 2) for lat in (0.25, 1.0, 5.0)},
        "b0_touch": (0, "touch", 1.0),
    },
}


def events(run: Path):
    for f in sorted((run / "raw").glob("*.jsonl.gz")):
        with gzip.open(f, "rt") as fh:
            for line in fh:
                yield json.loads(line)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("run")
    ap.add_argument("--variants", default="grid", choices=list(GRIDS))
    ap.add_argument("--out")
    ap.add_argument("--dt", type=float, default=0.05)
    a = ap.parse_args()
    run = Path(a.run)
    cfg = json.loads((run / "config.json").read_text())
    out = Path(a.out) if a.out else run / f"replay_{a.variants}"
    out.mkdir(parents=True, exist_ok=True)
    for f in ("fills.jsonl", "samples.jsonl"):
        (out / f).unlink(missing_ok=True)
    variants = GRIDS[a.variants]
    (out / "config.json").write_text(json.dumps({**cfg, "variants": variants, "replay_of": str(run)}, indent=1))
    it = events(run)
    first = next(it)
    assert first["k"] == "rest_books", "a run starts with the initial REST books"
    eng = Engine(cfg["markets"], first["d"], variants, out)
    clock = first["t"]
    eng.tick(clock)
    n = 0
    for ev in it:
        t = ev["t"]
        while clock + a.dt <= t:
            clock += a.dt
            eng.tick(clock)
        k = ev["k"]
        if k == "ws":
            for e in ev["d"] if isinstance(ev["d"], list) else [ev["d"]]:
                eng.on_msg(e, t)
        elif k == "rest_books":
            eng.on_rest_books(ev["d"], t)
        elif k == "params":
            eng.on_params(ev["d"])
        n += 1
        if n % 500_000 == 0:
            print(eng.status(t), flush=True)
    print(f"replayed {n} events, {(clock - first['t']) / 3600:.1f} h -> {out}")
    print(eng.status(clock))


if __name__ == "__main__":
    main()
