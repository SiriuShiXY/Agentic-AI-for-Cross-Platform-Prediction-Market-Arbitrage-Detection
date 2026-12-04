"""Writing venue data into PostgreSQL: markets, rule versions, candidate pairs and book snapshots."""

from __future__ import annotations

import hashlib
import json
from datetime import datetime
from decimal import Decimal
from uuid import UUID, uuid4

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from arbscan import ids
from arbscan.contracts import NormalizedMarket, OrderBookSnapshot
from arbscan.db.models import BookSnapshotRow, CandidatePairRow, MarketRow, MarketRuleVersionRow, RunSnapshotRow


def upsert_market(session: Session, market: NormalizedMarket, *, now: datetime) -> tuple[MarketRow, bool, bool]:
    """Store what a venue says about a market now.

    Market fields are overwritten with the latest reading. Rule text is append-only: a text not
    seen before becomes a new rule version, and the versions before it stay for replays.
    Returns ``(row, market_is_new, rule_version_is_new)``.
    """
    row = session.scalars(select(MarketRow).where(MarketRow.venue == market.venue.value, MarketRow.external_id == market.external_id)).first()
    is_new = row is None
    if row is None:
        row = MarketRow(id=ids.market_id(market.venue.value, market.external_id), venue=market.venue.value, external_id=market.external_id)
        session.add(row)
    row.title = market.title
    row.status = market.status.value
    row.close_at = market.close_at
    row.observation_at = market.observation_at
    row.expected_payout_at = market.expected_payout_at
    row.outcome_tokens = {outcome.value: token for outcome, token in market.outcome_tokens.items()}
    row.event_ref = market.event_ref
    row.event_title = market.event_title
    row.outcome_label = market.outcome_label
    row.quote_currency = market.quote_currency
    row.payout_per_contract = market.payout_per_contract
    row.fee_schedule = market.fee_schedule.model_dump(mode="json") if market.fee_schedule is not None else None
    row.data_origin = market.data_origin.value
    row.raw_payload = market.raw_payload
    row.refreshed_at = now
    session.flush()

    rules = market.rules
    inserted = session.execute(
        insert(MarketRuleVersionRow)
        .values(
            id=ids.rule_version_id(row.id, rules.rule_hash),
            market_id=row.id,
            rule_hash=rules.rule_hash,
            captured_at=rules.captured_at,
            raw_rules=rules.raw_rules,
            resolution_source=rules.resolution_source,
            source_links=list(rules.source_links),
            data_origin=rules.data_origin.value,
            raw_payload=rules.raw_payload,
        )
        .on_conflict_do_nothing(index_elements=["market_id", "rule_hash"])
        .returning(MarketRuleVersionRow.id)
    ).all()
    return row, is_new, bool(inserted)


def ensure_pair(session: Session, kalshi: MarketRow, polymarket: MarketRow, *, source: str, note: str | None, suggestion: dict | None) -> tuple[CandidatePairRow, bool]:
    """The candidate pair of two markets, created if it does not exist. Returns ``(row, created)``."""
    pair = session.scalars(
        select(CandidatePairRow).where(CandidatePairRow.kalshi_market_id == kalshi.id, CandidatePairRow.polymarket_market_id == polymarket.id)
    ).first()
    if pair is not None:
        return pair, False
    pair = CandidatePairRow(
        id=ids.pair_id(kalshi.id, polymarket.id),
        kalshi_market_id=kalshi.id,
        polymarket_market_id=polymarket.id,
        source=source,
        note=note,
        suggestion=suggestion,
    )
    session.add(pair)
    session.flush()
    return pair, True


def _plain(value: Decimal) -> str:
    return format(value.normalize(), "f")


def book_content_hash(snapshot: OrderBookSnapshot) -> str:
    """Identity of a book's stored content: its ladders, tick and minimum size."""
    content = {
        "bids": [[_plain(level.price), _plain(level.size)] for level in snapshot.bids],
        "asks": [[_plain(level.price), _plain(level.size)] for level in snapshot.asks],
        "tick": _plain(snapshot.tick_size),
        "min": _plain(snapshot.min_size),
    }
    return hashlib.sha256(json.dumps(content, separators=(",", ":")).encode()).hexdigest()


def store_snapshot(session: Session, run_id: UUID, market_id: UUID, snapshot: OrderBookSnapshot) -> tuple[UUID, bool]:
    """Record that a run read this book, storing the book itself only if it changed.

    When the latest stored snapshot of the same market outcome has the same content, the run is
    linked to that row; otherwise a new row is written. Returns ``(snapshot id, stored_new_row)``.
    """
    content_hash = book_content_hash(snapshot)
    latest = session.execute(
        select(BookSnapshotRow.id, BookSnapshotRow.content_hash)
        .where(BookSnapshotRow.market_id == market_id, BookSnapshotRow.outcome == snapshot.outcome.value)
        .order_by(BookSnapshotRow.captured_at.desc())
        .limit(1)
    ).first()

    if latest is not None and latest.content_hash == content_hash:
        snapshot_id, stored = latest.id, False
    else:
        snapshot_id, stored = snapshot.snapshot_id or uuid4(), True
        session.add(
            BookSnapshotRow(
                id=snapshot_id,
                run_id=run_id,
                market_id=market_id,
                outcome=snapshot.outcome.value,
                source_ts=snapshot.source_ts,
                captured_at=snapshot.captured_at,
                bids=[level.model_dump(mode="json") for level in snapshot.bids],
                asks=[level.model_dump(mode="json") for level in snapshot.asks],
                tick_size=snapshot.tick_size,
                min_size=snapshot.min_size,
                quote_currency=snapshot.quote_currency,
                data_origin=snapshot.data_origin.value,
                raw_payload=snapshot.raw_payload,
                content_hash=content_hash,
            )
        )
        session.flush()
    session.add(RunSnapshotRow(run_id=run_id, snapshot_id=snapshot_id, observed_at=snapshot.captured_at))
    return snapshot_id, stored
