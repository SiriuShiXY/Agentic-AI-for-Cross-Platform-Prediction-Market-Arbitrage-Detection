from processing.orderbook import OrderBook


class MessageHandler:

    def __init__(self, markets):

        self.markets = markets
        self.books = {}
        self.market_assets = {}

        for market_id, token_mapping in markets.items():

            self.market_assets[market_id] = set(
                token_mapping.keys()
            )

            for asset_id, outcome in token_mapping.items():

                if asset_id in self.books:
                    raise ValueError(
                        f"Duplicate asset ID: {asset_id}"
                    )

                self.books[asset_id] = OrderBook(
                    market_id=market_id,
                    asset_id=asset_id,
                    outcome=outcome,
                )

    def handle_message(self, payload, recv_ts_ms):

        updated_books = {}

        if isinstance(payload, dict):
            payload = [payload]

        if not isinstance(payload, list):
            return []

        for message in payload:

            market_id = message.get("market")

            if market_id not in self.markets:
                continue

            event_type = message.get("event_type")

            if event_type == "book":

                asset_id = message["asset_id"]

                if asset_id not in self.books:
                    continue

                book = self.books[asset_id]

                if book.market_id != market_id:
                    raise ValueError(
                        f"Market mismatch for asset {asset_id}"
                    )

                book.apply_snapshot(
                    message,
                    recv_ts_ms,
                )

                updated_books[asset_id] = book

            elif event_type == "price_change":

                source_ts_ms = int(message["timestamp"])

                for change in message["price_changes"]:

                    asset_id = change["asset_id"]

                    if asset_id not in self.books:
                        continue

                    book = self.books[asset_id]

                    if book.market_id != market_id:
                        raise ValueError(
                            f"Market mismatch for asset {asset_id}"
                        )

                    if not book.initialized:
                        raise RuntimeError(
                            f"Delta received before snapshot: {asset_id}"
                        )

                    book.apply_delta(
                        change,
                        source_ts_ms,
                        recv_ts_ms,
                    )

                    updated_books[asset_id] = book

        return list(updated_books.values())

    def get_ready_markets(self):

        return {
            market_id
            for market_id, asset_ids in self.market_assets.items()
            if all(
                self.books[asset_id].initialized
                for asset_id in asset_ids
            )
        }

    def get_market_books(self, market_id):

        return [
            self.books[asset_id]
            for asset_id in self.market_assets[market_id]
        ]

    def reset(self):

        for book in self.books.values():
            book.reset()