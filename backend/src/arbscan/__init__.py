"""Kalshi x Polymarket cross-venue arbitrage scanner.

Module map
    contracts   shared data contracts (NormalizedMarket, OrderBookSnapshot, MatchVerdict, EvaluationResult)
    pricing     deterministic Decimal pricing - pure functions, no I/O
    db          SQLAlchemy models and session handling (PostgreSQL, migrated with Alembic)
    fixtures    frozen sample format and import
    evaluator   one evaluation round: stored snapshots -> pricing -> stored evaluations
    api         read-only FastAPI app over stored results
    verify      end-to-end consistency check: database == API == rendered pages == expected values
"""

__version__ = "0.1.0"
