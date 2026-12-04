"""Lookups shared by the evaluator and the API, so both resolve "current" the same way."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from arbscan.db.models import CandidatePairRow, HistoryEpisodeRow, MarketRuleVersionRow, MatchVerdictRow


def rule_version_as_of(session: Session, market_id: UUID, as_of: datetime) -> MarketRuleVersionRow | None:
    """The rule version in force at ``as_of``: the latest one captured at or before it."""
    return session.scalars(
        select(MarketRuleVersionRow)
        .where(MarketRuleVersionRow.market_id == market_id, MarketRuleVersionRow.captured_at <= as_of)
        .order_by(MarketRuleVersionRow.captured_at.desc(), MarketRuleVersionRow.id)
        .limit(1)
    ).first()


def verdict_for_rule_versions(session: Session, pair: CandidatePairRow, as_of: datetime) -> MatchVerdictRow | None:
    """The newest verdict for the pair's rule versions in force at ``as_of``, if there is one.

    A verdict written for an older rule text is never returned: it stays in the table for replays
    of older rounds, but a changed rule needs a new verdict.
    """
    kalshi_rules = rule_version_as_of(session, pair.kalshi_market_id, as_of)
    polymarket_rules = rule_version_as_of(session, pair.polymarket_market_id, as_of)
    if kalshi_rules is None or polymarket_rules is None:
        return None
    return session.scalars(
        select(MatchVerdictRow)
        .where(
            MatchVerdictRow.pair_id == pair.id,
            MatchVerdictRow.kalshi_rule_version_id == kalshi_rules.id,
            MatchVerdictRow.polymarket_rule_version_id == polymarket_rules.id,
        )
        .order_by(MatchVerdictRow.decided_at.desc(), MatchVerdictRow.id)
        .limit(1)
    ).first()


def history_counts(session: Session, since: datetime) -> dict[UUID, tuple[int, int]]:
    """Per pair: estimated past arbitrages still there at some point since ``since``, and how many of them fills confirm."""
    rows = session.execute(
        select(HistoryEpisodeRow.pair_id, func.count(), func.count().filter(HistoryEpisodeRow.fill_intervals > 0))
        .where(HistoryEpisodeRow.seen_until >= since)
        .group_by(HistoryEpisodeRow.pair_id)
    ).all()
    return {pair_id: (total, confirmed) for pair_id, total, confirmed in rows}
