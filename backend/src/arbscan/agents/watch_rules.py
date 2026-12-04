"""The Verifier's rules check: every watchlist contract read again from its venue, and what changed.

Discovery re-reads the Fed-decision markets on every scan; a pair added through the desk is read
from its venue once. So once a day the Verifier reads every contract of a watchlist pair that is
still open from its venue and stores it the way discovery does (``store.upsert_market``): a rule
text not seen before becomes a new rule version. A verdict is tied to the rule versions it was
made for (``arbscan.review``), so an approved pair whose rules changed drops back to PENDING by
itself, and nothing here approves or rejects anything.

What the report carries is every rule version of a watchlist contract captured since the previous
Verifier run (also those discovery stored in between), with the text before and after. That is
what the web app's "Daily update" bar shows.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Protocol

from sqlalchemy import select
from sqlalchemy.orm import Session

from arbscan.agents.report import RuleChange, WatchlistRules
from arbscan.contracts import DataOrigin, MarketStatus, NormalizedMarket, ReviewStatus, Venue
from arbscan.db.models import AgentRunRow, CandidatePairRow, MarketRow, MarketRuleVersionRow
from arbscan.db.queries import rule_version_as_of
from arbscan.review import current_status
from arbscan.store import upsert_market
from arbscan.venues.http import VenueError

SHOWN = 4000  # characters of a rule text kept in the report


class Reader(Protocol):
    """Reads one market from its venue (``arbscan.agents.propose.Venues``)."""

    def kalshi(self, ticker: str, series_ref: str, now: datetime) -> NormalizedMarket | None: ...

    def polymarket(self, condition_id: str, event_slug: str, now: datetime) -> NormalizedMarket | None: ...


def _cap(text: str | None) -> str | None:
    if text is None:
        return None
    return text if len(text) <= SHOWN else text[:SHOWN] + " [cut]"


def _name(pair: CandidatePairRow) -> str:
    kalshi, polymarket = pair.kalshi_market, pair.polymarket_market
    event = (kalshi.event_title or "").rstrip("?")
    left = f"{event} · {kalshi.outcome_label}" if event and kalshi.outcome_label else kalshi.title
    return f"{left} = Polymarket {polymarket.outcome_label or polymarket.title}"


def previous_run_start(session: Session, agent: str, now: datetime) -> datetime | None:
    return session.scalar(
        select(AgentRunRow.started_at).where(AgentRunRow.agent == agent, AgentRunRow.started_at < now, AgentRunRow.status != "FAILED").order_by(AgentRunRow.started_at.desc()).limit(1)
    )


def read_again(reader: Reader, market: MarketRow, now: datetime) -> NormalizedMarket | None:
    if market.venue == Venue.KALSHI.value:
        series = (market.event_ref or market.external_id).split("-")[0]
        return reader.kalshi(market.external_id, series, now)
    return reader.polymarket(market.external_id, market.event_ref or "", now) if market.event_ref else None


def check(session: Session, reader: Reader | None, *, now: datetime, since: datetime | None) -> WatchlistRules:
    """Read the watchlist's open contracts again (when ``reader`` is given) and report rule changes since ``since``."""
    since = since or now - timedelta(days=1)
    pairs = [pair for pair in session.scalars(select(CandidatePairRow)) if current_status(session, pair, now) is not ReviewStatus.REJECTED]
    approved_before = {pair.id: current_status(session, pair, since) is ReviewStatus.APPROVED for pair in pairs}
    markets = {market.id: market for pair in pairs for market in (pair.kalshi_market, pair.polymarket_market)}
    out = WatchlistRules(since=since, pairs=len(pairs), markets=len(markets))

    if reader is not None:
        for market in sorted(markets.values(), key=lambda row: (row.venue, row.external_id)):
            if market.data_origin != DataOrigin.LIVE.value or market.status != MarketStatus.OPEN.value:
                continue
            try:
                fresh = read_again(reader, market, now)
            except VenueError as error:
                out.errors.append(f"{market.venue} {market.external_id}: {error}"[:200])
                continue
            if fresh is None:
                out.errors.append(f"{market.venue} {market.external_id}: no longer listed as open")
                continue
            upsert_market(session, fresh, now=now)
            out.read += 1
        session.flush()

    for pair in pairs:
        for market in (pair.kalshi_market, pair.polymarket_market):
            versions = session.scalars(
                select(MarketRuleVersionRow).where(MarketRuleVersionRow.market_id == market.id, MarketRuleVersionRow.captured_at > since).order_by(MarketRuleVersionRow.captured_at)
            ).all()
            for version in versions:
                before = rule_version_as_of(session, market.id, version.captured_at - timedelta(microseconds=1))
                if before is None:
                    continue  # the first text stored for a contract new to the watchlist is not a change
                out.changes.append(
                    RuleChange(
                        pair_id=str(pair.id),
                        pair=_name(pair),
                        venue=Venue(market.venue),
                        external_id=market.external_id,
                        title=market.title,
                        captured_at=version.captured_at,
                        before=_cap(before.raw_rules),
                        after=_cap(version.raw_rules) or "",
                        review_status=current_status(session, pair, now).value,
                        was_approved=approved_before[pair.id],
                    )
                )
    out.changes.sort(key=lambda change: (not change.was_approved, change.captured_at))
    return out
