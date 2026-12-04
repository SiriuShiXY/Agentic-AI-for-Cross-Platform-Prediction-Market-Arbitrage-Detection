"""Runtime settings for live collection, read from the environment (see .env.example)."""

from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal

from arbscan import archive
from arbscan.venues import kalshi, polymarket


@dataclass(frozen=True)
class Settings:
    kalshi_base_url: str = kalshi.DEFAULT_BASE
    polymarket_gamma_url: str = polymarket.GAMMA_BASE
    polymarket_clob_url: str = polymarket.CLOB_BASE
    polymarket_data_url: str = polymarket.DATA_BASE
    scan_interval_seconds: int = 30  # how often the tracked books are read
    discovery_interval_seconds: int = 300  # how often markets and rule texts are re-read
    book_depth_levels: int = 10  # price levels kept per side of each book
    max_position_qty: Decimal = Decimal("1000")  # cap on the size an opportunity is priced at
    max_book_age_seconds: int = 30  # a book older than this at evaluation time is stale
    max_venue_skew_seconds: int = 15  # the two venues' books must be read this close together
    kalshi_charge_step: Decimal = Decimal("0.0001")  # Kalshi balance precision: 0.0001 direct member, 0.01 via an FCM
    history_days: int = 30  # how far back past arbitrages are estimated from the venues' price history
    history_notional_qty: Decimal = Decimal("100")  # the size those estimates are priced at (depth is not in the history)
    history_refresh_seconds: int = 3600  # how often the worker extends the history; 0 turns it off
    history_archive: bool = True  # read Polymarket's real past order books from the Pendulum Flow archive
    history_archive_url: str = archive.DEFAULT_BASE
    verifier_interval_hours: int = 24  # how often the worker runs the Verifier; 0 turns it off
    verifier_topic: str = "fed"  # the topic whose fee rules and listings it checks
    verifier_pause_seconds: float = 0.4  # pause between Kalshi calls while listing a topic (the request budget is per address)
    verifier_llm: str = "auto"  # auto: a model reviews the run when ANTHROPIC_API_KEY is set; off: never
    verifier_model: str = "claude-opus-5-5"
    verifier_effort: str = "high"  # how much the reviewing model thinks: low, medium, high, xhigh or max

    @classmethod
    def from_env(cls) -> Settings:
        def text(name: str, default: str) -> str:
            return os.environ.get(name) or default

        defaults = cls()
        return cls(
            kalshi_base_url=text("KALSHI_API_URL", defaults.kalshi_base_url),
            polymarket_gamma_url=text("POLYMARKET_GAMMA_URL", defaults.polymarket_gamma_url),
            polymarket_clob_url=text("POLYMARKET_CLOB_URL", defaults.polymarket_clob_url),
            polymarket_data_url=text("POLYMARKET_DATA_URL", defaults.polymarket_data_url),
            scan_interval_seconds=int(text("SCAN_INTERVAL_SECONDS", str(defaults.scan_interval_seconds))),
            discovery_interval_seconds=int(text("DISCOVERY_INTERVAL_SECONDS", str(defaults.discovery_interval_seconds))),
            book_depth_levels=int(text("BOOK_DEPTH_LEVELS", str(defaults.book_depth_levels))),
            max_position_qty=Decimal(text("MAX_POSITION_QTY", str(defaults.max_position_qty))),
            max_book_age_seconds=int(text("MAX_BOOK_AGE_SECONDS", str(defaults.max_book_age_seconds))),
            max_venue_skew_seconds=int(text("MAX_VENUE_SKEW_SECONDS", str(defaults.max_venue_skew_seconds))),
            kalshi_charge_step=Decimal(text("KALSHI_CHARGE_STEP", str(defaults.kalshi_charge_step))),
            history_days=int(text("HISTORY_DAYS", str(defaults.history_days))),
            history_notional_qty=Decimal(text("HISTORY_NOTIONAL_QTY", str(defaults.history_notional_qty))),
            history_refresh_seconds=int(text("HISTORY_REFRESH_SECONDS", str(defaults.history_refresh_seconds))),
            history_archive=text("HISTORY_ARCHIVE", "on" if defaults.history_archive else "off").strip().lower() in ("on", "1", "true", "yes"),
            history_archive_url=text("HISTORY_ARCHIVE_URL", defaults.history_archive_url),
            verifier_interval_hours=int(text("VERIFIER_INTERVAL_HOURS", str(defaults.verifier_interval_hours))),
            verifier_topic=text("VERIFIER_TOPIC", defaults.verifier_topic),
            verifier_pause_seconds=float(text("VERIFIER_PAUSE_SECONDS", str(defaults.verifier_pause_seconds))),
            verifier_llm=text("VERIFIER_LLM", defaults.verifier_llm).strip().lower(),
            verifier_model=text("VERIFIER_MODEL", defaults.verifier_model),
            verifier_effort=text("VERIFIER_EFFORT", defaults.verifier_effort).strip().lower(),
        )
