"""Market discovery for the Fed-decision theme.

Reads the open Fed-decision markets of both venues, stores each market with its rule text (a new
rule version whenever the text changed), and proposes candidate pairs for review. It never
approves anything: a new pair waits in PENDING until a person decides.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy.orm import Session

from arbscan.contracts import NormalizedMarket
from arbscan.pairing import fed
from arbscan.store import ensure_pair, upsert_market
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import VenueError


@dataclass
class DiscoveryReport:
    at: datetime
    markets_seen: dict[str, int] = field(default_factory=dict)  # venue -> markets read
    markets_new: int = 0
    rule_versions_new: int = 0
    pairs_new: int = 0
    pairs_total: int = 0
    errors: list[str] = field(default_factory=list)


def read_fed_markets(
    kalshi: kalshi_venue.KalshiClient, polymarket: polymarket_venue.PolymarketClient, *, now: datetime, kalshi_charge_step: Decimal
) -> tuple[list[NormalizedMarket], list[str]]:
    """Open Fed-decision markets of both venues in the shared contract, plus what could not be read."""
    markets: list[NormalizedMarket] = []
    errors: list[str] = []
    try:
        series = kalshi.series(kalshi_venue.FED_DECISION_SERIES)
        for event in kalshi.open_events(kalshi_venue.FED_DECISION_SERIES):
            for market in event.get("markets") or []:
                markets.append(
                    kalshi_venue.normalize_market(market, event, series, captured_at=now, charge_step=kalshi_charge_step, base_url=kalshi.base_url)
                )
    except VenueError as error:
        errors.append(f"Kalshi: {error}")
    try:
        for event in polymarket.fed_decision_events():
            for market in event.get("markets") or []:
                normalized = polymarket_venue.normalize_market(market, event, captured_at=now, gamma_url=polymarket.gamma_url)
                if normalized is not None:
                    markets.append(normalized)
    except VenueError as error:
        errors.append(f"Polymarket: {error}")
    return markets, errors


def discover_fed(
    session: Session,
    kalshi: kalshi_venue.KalshiClient,
    polymarket: polymarket_venue.PolymarketClient,
    *,
    kalshi_charge_step: Decimal,
    now: datetime | None = None,
) -> DiscoveryReport:
    now = now or datetime.now(timezone.utc)
    report = DiscoveryReport(at=now)
    markets, report.errors = read_fed_markets(kalshi, polymarket, now=now, kalshi_charge_step=kalshi_charge_step)

    rows = {}
    for market in markets:
        row, market_is_new, rules_are_new = upsert_market(session, market, now=now)
        rows[(market.venue, market.external_id)] = row
        report.markets_seen[market.venue.value] = report.markets_seen.get(market.venue.value, 0) + 1
        report.markets_new += market_is_new
        report.rule_versions_new += rules_are_new

    for suggestion in fed.suggest_pairs(markets):
        _, created = ensure_pair(
            session,
            rows[(suggestion.kalshi.venue, suggestion.kalshi.external_id)],
            rows[(suggestion.polymarket.venue, suggestion.polymarket.external_id)],
            source="RULE_BASED",
            note=f"Fed decision, {suggestion.bucket.meeting}: {suggestion.bucket.label}",
            suggestion=suggestion.details,
        )
        report.pairs_new += created
        report.pairs_total += 1
    return report
