"""Venue adapters: read-only clients for the public Kalshi and Polymarket market-data APIs.

Each adapter turns venue responses into the shared contracts (``NormalizedMarket``,
``OrderBookSnapshot``) and nothing else: no orders, no accounts, no authentication.
"""
