"""Tables, following section 04 of the design document.

Prices and amounts are unconstrained NUMERIC, so every Decimal is stored exactly as computed.
Timestamps are TIMESTAMPTZ. Raw payloads, book ladders and calculation details are JSONB, with
decimals inside them written as strings. Vocabulary columns are TEXT with a CHECK constraint built
from the same enums the contracts use.

Schema changes go through Alembic (``migrations/``); ``alembic check`` fails if these models and
the migrations drift apart.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, MetaData, Numeric, Text, UniqueConstraint, func
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from arbscan.contracts import (
    DataOrigin,
    Direction,
    EvaluationStatus,
    MarketStatus,
    Outcome,
    RunMode,
    RunStatus,
    Venue,
    Verdict,
    VerdictSource,
)


class Base(DeclarativeBase):
    metadata = MetaData(
        naming_convention={
            "ix": "ix_%(table_name)s_%(column_0_N_name)s",
            "uq": "uq_%(table_name)s_%(column_0_N_name)s",
            "ck": "ck_%(table_name)s_%(constraint_name)s",
            "fk": "fk_%(table_name)s_%(column_0_name)s",
            "pk": "pk_%(table_name)s",
        }
    )
    type_annotation_map = {
        str: Text,
        datetime: DateTime(timezone=True),
        Decimal: Numeric,
        dict[str, Any]: JSONB,
        list[Any]: JSONB,
    }


def _one_of(column: str, vocabulary: type[StrEnum]) -> CheckConstraint:
    values = ", ".join(f"'{member.value}'" for member in vocabulary)
    return CheckConstraint(f"{column} IN ({values})", name=column)


class _CreatedAt:
    created_at: Mapped[datetime] = mapped_column(server_default=func.now(), sort_order=999)


class MarketRow(_CreatedAt, Base):
    __tablename__ = "markets"
    __table_args__ = (
        UniqueConstraint("venue", "external_id"),
        _one_of("venue", Venue),
        _one_of("status", MarketStatus),
        _one_of("data_origin", DataOrigin),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    venue: Mapped[str]
    external_id: Mapped[str]
    title: Mapped[str]
    status: Mapped[str]
    close_at: Mapped[datetime]
    observation_at: Mapped[datetime | None]
    expected_payout_at: Mapped[datetime | None]
    outcome_tokens: Mapped[dict[str, Any]]
    event_ref: Mapped[str | None]
    quote_currency: Mapped[str]
    payout_per_contract: Mapped[Decimal]
    data_origin: Mapped[str]
    raw_payload: Mapped[dict[str, Any]]


class MarketRuleVersionRow(_CreatedAt, Base):
    """Append-only: a changed rule text is a new row, never an update."""

    __tablename__ = "market_rule_versions"
    __table_args__ = (
        UniqueConstraint("market_id", "rule_hash"),
        Index(None, "market_id", "captured_at"),
        _one_of("data_origin", DataOrigin),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    market_id: Mapped[UUID] = mapped_column(ForeignKey("markets.id"))
    rule_hash: Mapped[str]
    captured_at: Mapped[datetime]
    raw_rules: Mapped[str]
    resolution_source: Mapped[str | None]
    source_links: Mapped[list[Any]]
    data_origin: Mapped[str]
    raw_payload: Mapped[dict[str, Any]]

    market: Mapped[MarketRow] = relationship()


class ScanRunRow(_CreatedAt, Base):
    __tablename__ = "scan_runs"
    __table_args__ = (
        _one_of("mode", RunMode),
        _one_of("status", RunStatus),
        _one_of("data_origin", DataOrigin),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    mode: Mapped[str]
    as_of: Mapped[datetime]
    status: Mapped[str]
    input_revision: Mapped[str]  # which input data this run is over, e.g. "<fixture id>@sha256:<digest>"
    config: Mapped[dict[str, Any]]
    data_origin: Mapped[str]
    started_at: Mapped[datetime | None]
    finished_at: Mapped[datetime | None]


class BookSnapshotRow(_CreatedAt, Base):
    __tablename__ = "book_snapshots"
    __table_args__ = (
        Index(None, "market_id", "outcome", "captured_at"),
        Index(None, "run_id"),
        _one_of("outcome", Outcome),
        _one_of("data_origin", DataOrigin),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("scan_runs.id"))  # the round that captured it
    market_id: Mapped[UUID] = mapped_column(ForeignKey("markets.id"))
    outcome: Mapped[str]
    source_ts: Mapped[datetime | None]
    captured_at: Mapped[datetime]
    bids: Mapped[list[Any]]  # [{"price": "0.42", "size": "120"}, ...] best first
    asks: Mapped[list[Any]]
    tick_size: Mapped[Decimal]
    min_size: Mapped[Decimal]
    quote_currency: Mapped[str]
    data_origin: Mapped[str]
    raw_payload: Mapped[dict[str, Any]]

    market: Mapped[MarketRow] = relationship()


class CandidatePairRow(_CreatedAt, Base):
    __tablename__ = "candidate_pairs"
    __table_args__ = (UniqueConstraint("kalshi_market_id", "polymarket_market_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    kalshi_market_id: Mapped[UUID] = mapped_column(ForeignKey("markets.id"))
    polymarket_market_id: Mapped[UUID] = mapped_column(ForeignKey("markets.id"))
    source: Mapped[str]  # how the pair was proposed; "MANUAL" until pair finding exists
    note: Mapped[str | None]

    kalshi_market: Mapped[MarketRow] = relationship(foreign_keys=[kalshi_market_id])
    polymarket_market: Mapped[MarketRow] = relationship(foreign_keys=[polymarket_market_id])


class MatchVerdictRow(_CreatedAt, Base):
    __tablename__ = "match_verdicts"
    __table_args__ = (
        # The verdict cache key. NULLS NOT DISTINCT so that two MANUAL verdicts (model IS NULL)
        # for the same pair, rule versions and policy collide as well.
        UniqueConstraint(
            "pair_id",
            "kalshi_rule_version_id",
            "polymarket_rule_version_id",
            "policy_version",
            "model",
            name="uq_match_verdicts_cache_key",
            postgresql_nulls_not_distinct=True,
        ),
        _one_of("verdict", Verdict),
        _one_of("source", VerdictSource),
        CheckConstraint("(source = 'MANUAL') = (model IS NULL)", name="manual_has_no_model"),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    pair_id: Mapped[UUID] = mapped_column(ForeignKey("candidate_pairs.id"))
    kalshi_rule_version_id: Mapped[UUID] = mapped_column(ForeignKey("market_rule_versions.id"))
    polymarket_rule_version_id: Mapped[UUID] = mapped_column(ForeignKey("market_rule_versions.id"))
    verdict: Mapped[str]
    reasons: Mapped[list[Any]]
    evidence: Mapped[list[Any]]
    counterexample: Mapped[str | None]
    unresolved_fields: Mapped[list[Any]]
    source: Mapped[str]
    decided_by: Mapped[str]
    model: Mapped[str | None]
    policy_version: Mapped[str]
    decided_at: Mapped[datetime]
    notes: Mapped[str | None]

    pair: Mapped[CandidatePairRow] = relationship()
    kalshi_rule_version: Mapped[MarketRuleVersionRow] = relationship(foreign_keys=[kalshi_rule_version_id])
    polymarket_rule_version: Mapped[MarketRuleVersionRow] = relationship(foreign_keys=[polymarket_rule_version_id])


class EvaluationRow(_CreatedAt, Base):
    __tablename__ = "evaluations"
    __table_args__ = (
        # A retried round writes the same key again instead of a second row.
        UniqueConstraint("run_id", "pair_id", "direction", "method"),
        _one_of("direction", Direction),
        _one_of("status", EvaluationStatus),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("scan_runs.id"))
    pair_id: Mapped[UUID] = mapped_column(ForeignKey("candidate_pairs.id"))
    direction: Mapped[str]
    method: Mapped[str]
    status: Mapped[str]
    reason_codes: Mapped[list[Any]]
    verdict_id: Mapped[UUID | None] = mapped_column(ForeignKey("match_verdicts.id"))
    kalshi_book_snapshot_id: Mapped[UUID | None] = mapped_column(ForeignKey("book_snapshots.id"))
    polymarket_book_snapshot_id: Mapped[UUID | None] = mapped_column(ForeignKey("book_snapshots.id"))
    gross_spread: Mapped[Decimal | None]
    target_qty: Mapped[Decimal]
    position_qty: Mapped[Decimal | None]
    kalshi_cost: Mapped[Decimal | None]
    polymarket_cost: Mapped[Decimal | None]
    kalshi_fee: Mapped[Decimal | None]
    polymarket_fee: Mapped[Decimal | None]
    total_fees: Mapped[Decimal | None]
    net_profit: Mapped[Decimal | None]
    details: Mapped[dict[str, Any]]

    run: Mapped[ScanRunRow] = relationship()
    pair: Mapped[CandidatePairRow] = relationship()
    verdict: Mapped[MatchVerdictRow | None] = relationship()
    kalshi_book: Mapped[BookSnapshotRow | None] = relationship(foreign_keys=[kalshi_book_snapshot_id])
    polymarket_book: Mapped[BookSnapshotRow | None] = relationship(foreign_keys=[polymarket_book_snapshot_id])
