from decimal import Decimal


class OrderBook:

    def __init__(self, market_id, asset_id, outcome):
        self.market_id = market_id
        self.asset_id = asset_id
        self.outcome = outcome

        self.bids = {}
        self.asks = {}

        self.source_ts_ms = None
        self.recv_ts_ms = None

        self.initialized = False

    def apply_snapshot(self, message, recv_ts_ms):
        """Initialize or replace the full order book."""

        if message["asset_id"] != self.asset_id:
            raise ValueError("Asset ID mismatch")

        if message["market"] != self.market_id:
            raise ValueError("Market ID mismatch")

        self.bids = {
            Decimal(level["price"]): Decimal(level["size"])
            for level in message["bids"]
            if Decimal(level["size"]) > 0
        }

        self.asks = {
            Decimal(level["price"]): Decimal(level["size"])
            for level in message["asks"]
            if Decimal(level["size"]) > 0
        }

        self.source_ts_ms = int(message["timestamp"])
        self.recv_ts_ms = recv_ts_ms

        self.initialized = True

    def apply_delta(self, change, source_ts_ms, recv_ts_ms):
        """Apply one price-level update."""

        if not self.initialized:
            raise RuntimeError("Order book is not initialized")

        if change["asset_id"] != self.asset_id:
            raise ValueError("Asset ID mismatch")

        price = Decimal(change["price"])
        size = Decimal(change["size"])
        side = change["side"]

        if side == "BUY":
            book = self.bids
        elif side == "SELL":
            book = self.asks
        else:
            raise ValueError(f"Unknown side: {side}")

        if not price.is_finite() or not size.is_finite():
            raise ValueError("Non-finite price or size")

        if not Decimal("0") <= price <= Decimal("1"):
            raise ValueError("Invalid price")

        if size < 0:
            raise ValueError("Negative order size")

        if size == 0:
            book.pop(price, None)
        else:
            book[price] = size

        self.source_ts_ms = int(source_ts_ms)
        self.recv_ts_ms = recv_ts_ms

    def get_bids(self):
        """Return bids from highest to lowest price."""

        return sorted(
            self.bids.items(),
            key=lambda level: level[0],
            reverse=True
        )

    def get_asks(self):
        """Return asks from lowest to highest price."""

        return sorted(
            self.asks.items(),
            key=lambda level: level[0]
        )

    def get_best_bid(self):
        if not self.bids:
            return None, None

        price = max(self.bids)
        return price, self.bids[price]

    def get_best_ask(self):
        if not self.asks:
            return None, None

        price = min(self.asks)
        return price, self.asks[price]

    def reset(self):
        """Invalidate the book after a connection loss."""

        self.bids.clear()
        self.asks.clear()

        self.source_ts_ms = None
        self.recv_ts_ms = None

        self.initialized = False