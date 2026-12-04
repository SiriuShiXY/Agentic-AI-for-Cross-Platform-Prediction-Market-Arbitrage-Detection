"""Record Kalshi order-book snapshots on a fixed interval. The API keeps no past depth, so this is the only source.

Usage (keep the Mac awake while it runs):
  caffeinate -i python scripts/record_snapshots.py [--interval 5] [--depth 10] [--once]

Reads tickers from data/watchlist.txt (written by fetch_kalshi.py; re-read every round, so you can swap it live).
Writes:
  data/snapshots/books_YYYY-MM-DD.jsonl.gz  one line per ticker whose book CHANGED since its last line:
                                            {"ts_utc", "ticker", "yes_bids": [[p, q], ...], "no_bids": [...]}
                                            Unchanged books are not rewritten: forward-fill from the last line.
                                            The first round after every (re)start writes every ticker.
  data/snapshots/rounds.jsonl               one line per round: tickers polled, books changed, errors, and
                                            gap_s since the previous round (gap=true if > 2x interval, e.g. laptop slept).
"""
import argparse
import gzip
import json
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from kalshi_agent.client import KalshiClient  # noqa: E402
from kalshi_agent.config import Config  # noqa: E402
from kalshi_agent.fetch import fetch_orderbooks  # noqa: E402
from kalshi_agent.normalize import parse_bids  # noqa: E402


def last_round_ts(rounds_path):
    if not rounds_path.exists():
        return None
    lines = rounds_path.read_text().strip().splitlines()
    return datetime.fromisoformat(json.loads(lines[-1])["ts_utc"]) if lines else None


def main():
    cfg = Config()
    ap = argparse.ArgumentParser()
    ap.add_argument("--watchlist", default=str(ROOT / "data" / "watchlist.txt"))
    ap.add_argument("--out", default=str(ROOT / "data" / "snapshots"))
    ap.add_argument("--interval", type=float, default=cfg.snapshot_interval_min, help="minutes")
    ap.add_argument("--depth", type=int, default=10, help="levels per side, 0 = all")
    ap.add_argument("--once", action="store_true", help="take one snapshot and exit")
    args = ap.parse_args()

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    rounds_path = out / "rounds.jsonl"
    client = KalshiClient(cfg)
    last_book = {}
    prev_ts = last_round_ts(rounds_path)

    while True:
        start = time.monotonic()
        now = datetime.now(timezone.utc)
        ts = now.isoformat(timespec="seconds")
        tickers = [t.strip() for t in Path(args.watchlist).read_text().splitlines() if t.strip()]
        info = {"ts_utc": ts, "tickers": len(tickers), "returned": 0, "changed": 0, "error": None}
        try:
            books = fetch_orderbooks(client, tickers)
            info["returned"] = len(books)
            with gzip.open(out / f"books_{now:%Y-%m-%d}.jsonl.gz", "at") as f:
                for t in tickers:
                    ob = books.get(t) or {}
                    yes, no = parse_bids(ob.get("yes_dollars"), args.depth), parse_bids(ob.get("no_dollars"), args.depth)
                    key = json.dumps([yes, no])
                    if last_book.get(t) != key:
                        f.write(json.dumps({"ts_utc": ts, "ticker": t, "yes_bids": yes, "no_bids": no}) + "\n")
                        last_book[t] = key
                        info["changed"] += 1
        except Exception as e:  # one bad round must not kill the recorder
            info["error"] = f"{type(e).__name__}: {e}"
        info["gap_s"] = round((now - prev_ts).total_seconds()) if prev_ts else None
        info["gap"] = bool(info["gap_s"] and info["gap_s"] > 2 * args.interval * 60)
        info["elapsed_s"] = round(time.monotonic() - start, 1)
        info["http"] = dict(client.stats)
        with open(rounds_path, "a") as f:
            f.write(json.dumps(info) + "\n")
        print(json.dumps({k: info[k] for k in ("ts_utc", "tickers", "changed", "elapsed_s", "gap", "error")}), flush=True)
        prev_ts = now
        if args.once:
            return
        time.sleep(max(0.0, args.interval * 60 - (time.monotonic() - start)))


if __name__ == "__main__":
    main()
