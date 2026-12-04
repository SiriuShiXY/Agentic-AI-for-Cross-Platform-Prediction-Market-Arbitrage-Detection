"""Record live Kalshi order books into a SQL database.

Two sources, same tables and row format:
  --source rest  poll the public REST API every second (no API key), source = kalshi_rest
  --source ws    authenticated websocket, one row per change (tick by tick), source = kalshi_ws;
                 needs KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH (or KALSHI_PRIVATE_KEY) in .env

Usage:
  python scripts/run_live.py                              # Fed topic, REST every 1 s, until Ctrl-C
  python scripts/run_live.py --source ws --duration 1m    # websocket for one minute
  python scripts/run_live.py --duration 15m               # stop after 15 minutes
  python scripts/run_live.py --tickers KXFEDDECISION-26DEC-H25,KXFEDDECISION-26DEC-H0
  python scripts/run_live.py --series KXFEDDECISION --interval 0.5

Database: --db-url, else DATABASE_URL from the environment or .env, else data/kalshi_live.sqlite.
"""
import argparse
import os
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from kalshi_agent.client import KalshiClient  # noqa: E402
from kalshi_agent.config import Config  # noqa: E402
from kalshi_live.db import Store  # noqa: E402
from kalshi_live.rest_source import RestRecorder  # noqa: E402
from kalshi_live.ws_source import WsRecorder, load_private_key  # noqa: E402
from kalshi_live.watchlist import DEFAULT_FED_SERIES, series_watchlist  # noqa: E402


def env_value(name):
    """Environment first, then a KEY=VALUE line in .env (no extra dependency)."""
    if os.environ.get(name):
        return os.environ[name]
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text().splitlines():
            if line.strip().startswith(f"{name}="):
                return line.split("=", 1)[1].strip().strip('"').strip("'") or None
    return None


def parse_duration(s):
    """'90' / '90s' / '15m' / '2h' -> seconds."""
    if s is None:
        return None
    m = re.fullmatch(r"(\d+(?:\.\d+)?)([smh]?)", s.strip())
    if not m:
        raise argparse.ArgumentTypeError(f"bad duration: {s}")
    return float(m.group(1)) * {"": 1, "s": 1, "m": 60, "h": 3600}[m.group(2)]


def ws_credentials():
    key_id = env_value("KALSHI_API_KEY_ID")
    pem = env_value("KALSHI_PRIVATE_KEY")
    path = env_value("KALSHI_PRIVATE_KEY_PATH")
    if pem:
        pem = pem.replace("\\n", "\n").encode()   # one-line PEM in an environment variable
    elif path:
        p = Path(path) if Path(path).is_absolute() else ROOT / path
        pem = p.read_bytes()
    if not key_id or not pem:
        sys.exit("--source ws needs KALSHI_API_KEY_ID and KALSHI_PRIVATE_KEY_PATH (or KALSHI_PRIVATE_KEY); see .env.example")
    return key_id, load_private_key(pem)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--source", choices=["rest", "ws"], default="rest", help="rest (no key) or ws (tick by tick)")
    ap.add_argument("--interval", type=float, default=1.0, help="REST only: seconds between rounds (wall-clock aligned)")
    ap.add_argument("--duration", type=parse_duration, help="e.g. 900, 15m, 2h; default: until Ctrl-C")
    ap.add_argument("--series", default=",".join(DEFAULT_FED_SERIES), help="comma-separated Kalshi series")
    ap.add_argument("--tickers", help="comma-separated tickers; overrides --series and disables refresh")
    ap.add_argument("--min-volume", type=float, default=100.0)
    ap.add_argument("--max-days", type=float, default=180.0)
    ap.add_argument("--refresh-min", type=float, default=30.0, help="re-list series markets every N minutes")
    ap.add_argument("--db-url", help="SQLAlchemy URL, e.g. postgresql+psycopg://user:pw@host/db")
    args = ap.parse_args()

    db_url = args.db_url or env_value("DATABASE_URL") or f"sqlite:///{ROOT / 'data' / 'kalshi_live.sqlite'}"
    if db_url.startswith("sqlite:///"):
        Path(db_url[len("sqlite:///"):]).parent.mkdir(parents=True, exist_ok=True)

    # Few retries and a short timeout: a long wait would stall the 1 s grid; a failed round is logged and
    # the next one tries again. (On 2026-12-02 the first request after a laptop wake hung for the old 30 s.)
    cfg = Config.from_dict({"max_retries": 2, "request_timeout_s": 5.0,
                            "min_volume": args.min_volume, "max_days_to_close": args.max_days})
    client = KalshiClient(cfg)

    if args.tickers:
        tickers, watchlist_fn = [t.strip() for t in args.tickers.split(",") if t.strip()], None
    else:
        series = [s.strip() for s in args.series.split(",") if s.strip()]
        watchlist_fn = lambda: series_watchlist(client, series, cfg)  # noqa: E731
        tickers = watchlist_fn()
    if not tickers:
        sys.exit("no markets to record")

    print(f"database: {db_url.split('@')[-1]}")
    store = Store(db_url)
    if args.source == "ws":
        key_id, private_key = ws_credentials()
        WsRecorder(store, tickers, key_id, private_key, watchlist_fn=watchlist_fn,
                   refresh_s=args.refresh_min * 60).run(args.duration)
    else:
        RestRecorder(client, store, tickers, interval_s=args.interval, watchlist_fn=watchlist_fn,
                     refresh_s=args.refresh_min * 60).run(args.duration)


if __name__ == "__main__":
    main()
