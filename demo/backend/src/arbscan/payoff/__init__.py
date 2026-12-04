"""Deterministic payoff, fee, depth and position-sizing models for two-leg binary arbitrage.

Module map
    core       pure functions (Decimal, no I/O, no clock): ask-book walk, venue fee models,
               both hedge directions, best trade size under depth / capital / size limits,
               net return and annualized return
    adapters   raw Kalshi record and raw Polymarket order-book + market responses
               -> the unified snapshot that core expects

This package only adds files. It does not import or change contracts.py, pricing.py or the
database layer. See docs/payoff-handoff.md for the interface, the assumptions that are still
unverified, and how it relates to arbscan.pricing.
"""
