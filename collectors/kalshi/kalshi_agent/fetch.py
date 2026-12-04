"""Raw pulls from the Kalshi public API. No transformation here."""
from .client import KalshiClient

ORDERBOOK_BATCH = 100  # max tickers per /markets/orderbooks call


def fetch_series(client: KalshiClient) -> dict:
    """series_ticker -> series object (category, tags, settlement_sources, fee_type, ...)."""
    return {s["ticker"]: s for s in client.get("/series").get("series") or []}


def fetch_open_events(client: KalshiClient) -> list:
    """All open events with nested markets. /events already leaves out multivariate combos."""
    params = {"status": "open", "limit": 200, "with_nested_markets": "true"}
    return list(client.paginate("/events", "events", params))


def fetch_orderbooks(client: KalshiClient, tickers) -> dict:
    """ticker -> {"yes_dollars": [...], "no_dollars": [...]} (raw bids, ascending price).

    Tickers must go as repeated params (tickers=A&tickers=B). A comma-joined string is
    treated as one unknown ticker and silently returns an empty book.
    """
    tickers = list(tickers)
    books = {}
    for i in range(0, len(tickers), ORDERBOOK_BATCH):
        chunk = tickers[i:i + ORDERBOOK_BATCH]
        data = client.get("/markets/orderbooks", [("tickers", t) for t in chunk])
        for ob in data.get("orderbooks") or []:
            books[ob["ticker"]] = ob.get("orderbook_fp") or {}
    return books
