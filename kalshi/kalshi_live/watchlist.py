"""Which markets to record. Default: the Fed topic (rate-decision and rate-level series)."""
from kalshi_agent.client import KalshiClient
from kalshi_agent.config import Config
from kalshi_agent.filters import apply_filters

# KXFEDDECISION: "Fed decision in <month>?" (hike / hold / cut buckets per meeting)
# KXFED:         "Fed funds rate after <month> meeting?" (rate-level thresholds)
DEFAULT_FED_SERIES = ("KXFEDDECISION", "KXFED")


def series_watchlist(client: KalshiClient, series=DEFAULT_FED_SERIES, cfg: Config | None = None) -> list:
    """Open, active markets in the given series that pass the usual filters (closes within
    max_days_to_close, lifetime volume >= min_volume). Returns tickers, sorted."""
    cfg = cfg or Config()
    rows = []
    for s in series:
        params = {"status": "open", "with_nested_markets": "true", "series_ticker": s, "limit": 200}
        for event in client.paginate("/events", "events", params):
            rows += [(m, event, None) for m in event.get("markets") or []]
    kept, _ = apply_filters(rows, cfg)
    return sorted({m["ticker"] for m, _, _ in kept})
