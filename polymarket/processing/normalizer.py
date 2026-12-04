import json


def normalize_ladder(levels):

    return [
        [str(price), str(size)]
        for price, size in levels
    ]


def normalize_orderbook(book):

    if not book.initialized:

        raise RuntimeError(
            "Order book is not initialized"
        )

    bids = normalize_ladder(
        book.get_bids()
    )

    asks = normalize_ladder(
        book.get_asks()
    )

    best_bid, best_bid_size = book.get_best_bid()

    best_ask, best_ask_size = book.get_best_ask()

    return {

        "venue": "POLYMARKET",

        "market_id": book.market_id,

        "outcome": book.outcome,

        "source": "polymarket_ws",

        "round_ts_ms": None,

        "recv_ts_ms": book.recv_ts_ms,

        "source_ts_ms": book.source_ts_ms,

        "best_bid": best_bid,

        "best_bid_size": best_bid_size,

        "best_ask": best_ask,

        "best_ask_size": best_ask_size,

        "n_bid_levels": len(bids),

        "n_ask_levels": len(asks),

        "bids": json.dumps(
            bids,
            separators=(",", ":")
        ),

        "asks": json.dumps(
            asks,
            separators=(",", ":")
        )

    }