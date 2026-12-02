"""Entry point: JSON config in -> JSON result out. This is the function a Langflow component wraps."""
import time
from collections import Counter
from datetime import datetime, timezone

from .client import KalshiClient
from .config import Config
from .fetch import fetch_open_events, fetch_orderbooks, fetch_series
from .filters import apply_filters
from .normalize import to_record
from .quality import integrity_report


def run(config: dict | None = None) -> dict:
    """Pull open Kalshi markets, filter, attach order books, normalize, and check integrity.

    Returns {"records": [...unified schema...], "report": {...funnel, integrity, run stats...}}.
    """
    cfg = Config.from_dict(config)
    client = KalshiClient(cfg)
    started = time.monotonic()
    started_utc = datetime.now(timezone.utc)

    series = fetch_series(client)
    events = fetch_open_events(client)
    rows = [(m, e, series.get(e.get("series_ticker"))) for e in events for m in e.get("markets") or []]

    # Dedupe on market ticker before filtering.
    seen, unique = set(), []
    for row in rows:
        t = row[0]["ticker"]
        if t not in seen:
            seen.add(t)
            unique.append(row)
    n_duplicates = len(rows) - len(unique)

    kept, funnel = apply_filters(unique, cfg, now=started_utc)
    books = fetch_orderbooks(client, [m["ticker"] for m, _, _ in kept])
    fetched_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
    records = [to_record(m, e, s, books.get(m["ticker"]), cfg.depth_n, fetched_at) for m, e, s in kept]

    report = {
        "run_started_utc": started_utc.isoformat(timespec="seconds"),
        "orderbooks_fetched_at_utc": fetched_at,
        "elapsed_s": round(time.monotonic() - started, 1),
        "config": cfg.to_dict(),
        "universe": {
            "series": len(series),
            "open_events": len(events),
            "events_without_series_match": sum(e.get("series_ticker") not in series for e in events),
        },
        "funnel": funnel,
        "kept_by_category": dict(Counter(r["category"] for r in records).most_common()),
        "integrity": integrity_report(records, n_duplicates),
        "http": dict(client.stats),
    }
    return {"records": records, "report": report}
