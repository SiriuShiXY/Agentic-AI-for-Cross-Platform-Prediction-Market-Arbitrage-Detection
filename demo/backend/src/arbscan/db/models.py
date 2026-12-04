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

from sqlalchemy import BigInteger, CheckConstraint, DateTime, ForeignKey, Index, Integer, MetaData, Numeric, Text, UniqueConstraint, func, text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

from arbscan.agents.report import AgentStatus, TaskReason, TaskStatus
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
    event_title: Mapped[str | None]
    outcome_label: Mapped[str | None]
    quote_currency: Mapped[str]
    payout_per_contract: Mapped[Decimal]
    fee_schedule: Mapped[dict[str, Any] | None]  # the venue's taker fees as last read; NULL = unknown
    data_origin: Mapped[str]
    raw_payload: Mapped[dict[str, Any]]
    refreshed_at: Mapped[datetime | None]  # last time discovery read this market from its venue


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
    error: Mapped[str | None]  # what went wrong in a round that could not read everything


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
    # Hash of the stored ladders. A round that reads an unchanged book reuses the row instead of
    # storing it again; run_snapshots records that the round saw it.
    content_hash: Mapped[str | None]

    market: Mapped[MarketRow] = relationship()


class RunSnapshotRow(Base):
    """The input list of a run: which snapshots it priced, and when the run read each book."""

    __tablename__ = "run_snapshots"

    run_id: Mapped[UUID] = mapped_column(ForeignKey("scan_runs.id"), primary_key=True)
    snapshot_id: Mapped[UUID] = mapped_column(ForeignKey("book_snapshots.id"), primary_key=True)
    observed_at: Mapped[datetime]

    snapshot: Mapped[BookSnapshotRow] = relationship()


class CandidatePairRow(_CreatedAt, Base):
    __tablename__ = "candidate_pairs"
    __table_args__ = (UniqueConstraint("kalshi_market_id", "polymarket_market_id"),)

    id: Mapped[UUID] = mapped_column(primary_key=True)
    kalshi_market_id: Mapped[UUID] = mapped_column(ForeignKey("markets.id"))
    polymarket_market_id: Mapped[UUID] = mapped_column(ForeignKey("markets.id"))
    source: Mapped[str]  # how the pair was proposed: "MANUAL", or "RULE_BASED" for the theme matchers
    note: Mapped[str | None]
    suggestion: Mapped[dict[str, Any] | None]  # why a matcher proposed it, and what to check before approving

    kalshi_market: Mapped[MarketRow] = relationship(foreign_keys=[kalshi_market_id])
    polymarket_market: Mapped[MarketRow] = relationship(foreign_keys=[polymarket_market_id])


class MatchVerdictRow(_CreatedAt, Base):
    __tablename__ = "match_verdicts"
    __table_args__ = (
        # The verdict cache key, for agent verdicts only: the same model judging the same rule
        # versions under the same policy is one cached answer. A person may decide again - approve,
        # reject, reset - and the newest manual verdict is the one in force.
        Index(
            "uq_match_verdicts_agent_cache_key",
            "pair_id",
            "kalshi_rule_version_id",
            "polymarket_rule_version_id",
            "policy_version",
            "model",
            unique=True,
            postgresql_where=text("source = 'AGENT'"),
        ),
        Index(None, "pair_id", "decided_at"),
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


class ArbEpisodeRow(_CreatedAt, Base):
    """One arbitrage as it lived: consecutive rounds in which a pair direction passed every gate.

    Derived from evaluations (``arbscan.episodes``) and kept up to date by the worker, so that
    "how many, for how long, worth how much" is a cheap query. It can be rebuilt from the stored
    evaluations at any time.
    """

    __tablename__ = "arb_episodes"
    __table_args__ = (
        UniqueConstraint("pair_id", "direction", "method", "started_at"),
        # At most one episode can be open for a pair direction.
        Index(
            "uq_arb_episodes_open",
            "pair_id",
            "direction",
            "method",
            unique=True,
            postgresql_where=text("ended_at IS NULL"),
        ),
        Index(None, "started_at"),
        _one_of("direction", Direction),
        _one_of("data_origin", DataOrigin),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    pair_id: Mapped[UUID] = mapped_column(ForeignKey("candidate_pairs.id"))
    direction: Mapped[str]
    method: Mapped[str]
    data_origin: Mapped[str]
    started_at: Mapped[datetime]  # as_of of the first round it passed
    last_seen_at: Mapped[datetime]  # as_of of the latest round it passed
    ended_at: Mapped[datetime | None]  # as_of of the round that found it gone; NULL while it is open
    end_reason: Mapped[str | None]  # status of the evaluation that closed it, or SCAN_GAP
    rounds: Mapped[int]  # passing rounds observed
    first_evaluation_id: Mapped[UUID] = mapped_column(ForeignKey("evaluations.id"))
    first_net_profit: Mapped[Decimal]
    first_position_qty: Mapped[Decimal]
    peak_evaluation_id: Mapped[UUID] = mapped_column(ForeignKey("evaluations.id"))
    peak_net_profit: Mapped[Decimal]
    peak_position_qty: Mapped[Decimal]
    peak_at: Mapped[datetime]
    last_evaluation_id: Mapped[UUID] = mapped_column(ForeignKey("evaluations.id"))
    last_net_profit: Mapped[Decimal]

    pair: Mapped[CandidatePairRow] = relationship()


# --------------------------------------------------------------------------------------------
# Estimates from the venues' price history (``arbscan.history``). Kept apart from the tables
# above on purpose: these rest on top-of-book prices and an assumed size, not on stored books.
# --------------------------------------------------------------------------------------------


class HistoryPointRow(Base):
    """Both venues over one interval of the past.

    Everything a historical estimate is computed from, so any of them can be recomputed and
    checked by hand. Quotes are the worst the venue showed during the interval. Kalshi's come
    from its candlesticks. Polymarket's come from the order-book archive where it covers the
    interval (``polymarket_real``); elsewhere only its midpoint is known.
    """

    __tablename__ = "history_points"

    pair_id: Mapped[UUID] = mapped_column(ForeignKey("candidate_pairs.id"), primary_key=True)
    at: Mapped[datetime] = mapped_column(primary_key=True)  # start of the interval
    seconds: Mapped[int]  # its width: 60, or 300 where only Polymarket's five-minute midpoints exist
    kalshi_yes_bid: Mapped[Decimal | None]  # lowest best YES bid during the interval; NULL = no bids
    kalshi_yes_ask: Mapped[Decimal | None]  # highest best YES ask during the interval; NULL = no asks
    # Polymarket, when the interval is covered by the order-book archive: real quotes.
    polymarket_real: Mapped[bool] = mapped_column(server_default=text("false"))
    polymarket_yes_bid: Mapped[Decimal | None]  # lowest best YES bid during the interval; NULL = no bids at some point
    polymarket_yes_ask: Mapped[Decimal | None]  # highest best YES ask during the interval
    polymarket_yes_bid_size: Mapped[Decimal | None]  # size at the best bid when the interval ended; NULL = not known
    polymarket_yes_ask_size: Mapped[Decimal | None]
    # Polymarket, otherwise: the venue's published midpoint and a half spread measured from fills.
    polymarket_yes_mid: Mapped[Decimal | None]  # NULL only for a real interval with a one-sided book
    polymarket_half_spread: Mapped[Decimal | None]  # measured from fills around that time; NULL = unknown
    # The real fills of the interval, on the YES book (NULL when nothing traded).
    fill_distance: Mapped[Decimal | None]  # median distance between the fills and the midpoint
    fill_yes_ask: Mapped[Decimal | None]  # lowest YES ask a taker paid
    fill_yes_ask_size: Mapped[Decimal | None]
    fill_yes_bid: Mapped[Decimal | None]  # highest YES bid a taker hit; the NO ask then was 1 - this
    fill_yes_bid_size: Mapped[Decimal | None]


class HistoryEpisodeRow(_CreatedAt, Base):
    """An estimated arbitrage of the past: consecutive intervals with a positive estimated net profit.

    Derived from ``history_points`` and replaced whenever a pair's history is refreshed.
    """

    __tablename__ = "history_episodes"
    __table_args__ = (
        UniqueConstraint("pair_id", "direction", "started_at"),
        Index(None, "started_at"),
        _one_of("direction", Direction),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    pair_id: Mapped[UUID] = mapped_column(ForeignKey("candidate_pairs.id"))
    direction: Mapped[str]
    started_at: Mapped[datetime]  # start of the first interval in which it held
    seen_until: Mapped[datetime]  # end of the last interval in which it held
    ended_at: Mapped[datetime | None]  # start of the interval that found it gone; NULL while it still holds
    end_reason: Mapped[str | None]  # GONE, or DATA_GAP when the history has a hole right after it
    intervals: Mapped[int]
    resolution_seconds: Mapped[int]  # the coarsest interval inside: how fine the duration is
    notional_qty: Mapped[Decimal]  # the size the profits below are for - assumed, not observed
    first_net_profit: Mapped[Decimal]
    peak_net_profit: Mapped[Decimal]
    peak_at: Mapped[datetime]
    peak_kalshi_ask: Mapped[Decimal]
    peak_polymarket_ask: Mapped[Decimal]
    peak_qty: Mapped[Decimal]  # contracts the peak profit is for: the notional, or less where Polymarket's best price held less
    real_intervals: Mapped[int]  # intervals priced on Polymarket's real quotes; the rest used midpoint plus half spread
    fill_intervals: Mapped[int]  # intervals in which a real Polymarket fill was itself at an arbitrage price
    fill_size: Mapped[Decimal]  # shares traded in those fills

    pair: Mapped[CandidatePairRow] = relationship()


class ArchiveHourRow(Base):
    """An hour of Polymarket order-book history that has been read from the archive (``arbscan.archive``)."""

    __tablename__ = "archive_hours"

    hour: Mapped[datetime] = mapped_column(primary_key=True)  # start of the UTC hour
    generation: Mapped[str]  # the archive's id for this issue of the hour
    files: Mapped[list[Any]]  # the data files read, with the sha256 they were checked against
    events: Mapped[int]  # book events of the tracked markets in the hour
    quotes: Mapped[int]  # minute quotes stored from it
    ingested_at: Mapped[datetime]


class ArchiveQuoteRow(Base):
    """Polymarket's real YES book over one minute, replayed from the archive (``arbscan.replay``)."""

    __tablename__ = "archive_quotes"

    market_id: Mapped[UUID] = mapped_column(ForeignKey("markets.id"), primary_key=True)
    at: Mapped[datetime] = mapped_column(primary_key=True)  # start of the minute
    yes_bid: Mapped[Decimal | None]  # lowest best bid during the minute; NULL = no bids at some point
    yes_ask: Mapped[Decimal | None]  # highest best ask during the minute
    yes_bid_close: Mapped[Decimal | None]  # best bid when the minute ended
    yes_ask_close: Mapped[Decimal | None]
    yes_bid_size: Mapped[Decimal | None]  # size at that best bid; NULL when the replayed book cannot vouch for it
    yes_ask_size: Mapped[Decimal | None]


class HistoryCoverageRow(Base):
    """What a pair's historical estimate currently rests on. One row per pair."""

    __tablename__ = "history_coverage"

    pair_id: Mapped[UUID] = mapped_column(ForeignKey("candidate_pairs.id"), primary_key=True)
    requested_from: Mapped[datetime]  # start of the window asked for when the pair was last read in full
    covered_from: Mapped[datetime | None]  # first and last interval stored
    covered_to: Mapped[datetime | None]
    fine_from: Mapped[datetime | None]  # first one-minute interval; before it the grain is five minutes
    points: Mapped[int]
    real_points: Mapped[int]  # intervals priced on Polymarket's real quotes (from the order-book archive)
    real_from: Mapped[datetime | None]  # first and last of them
    real_to: Mapped[datetime | None]
    fill_intervals: Mapped[int]  # intervals with at least one real fill
    notional_qty: Mapped[Decimal]
    spread_fallback: Mapped[Decimal | None]  # half spread used when the market has hardly traded
    spread_basis: Mapped[str]  # how the half spreads were obtained, in words
    version: Mapped[str]  # arbscan.history.HISTORY_VERSION
    computed_at: Mapped[datetime]
    error: Mapped[str | None]  # why the last refresh failed; the stored estimate is then the previous one
    # The estimate set against the scanner's own book reads of the last 24 hours (counts; see arbscan.backfill).
    calibration: Mapped[dict[str, Any] | None]

    pair: Mapped[CandidatePairRow] = relationship()


# --------------------------------------------------------------------------------------------
# The agents (``arbscan.agents``): what the Verifier read, concluded and handed on.
# --------------------------------------------------------------------------------------------


class AgentRunRow(_CreatedAt, Base):
    """One run of an agent, with its whole report."""

    __tablename__ = "agent_runs"
    __table_args__ = (
        Index(None, "agent", "topic", "started_at"),
        _one_of("status", AgentStatus),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    agent: Mapped[str]  # "VERIFIER"
    topic: Mapped[str]
    status: Mapped[str]
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    headline: Mapped[str | None]
    report: Mapped[dict[str, Any]]  # arbscan.agents.report.VerifierReport
    llm_model: Mapped[str | None]  # the model that reviewed this run, if one did
    error: Mapped[str | None]


class FeeSourceVersionRow(_CreatedAt, Base):
    """Append-only: what a fee source said, each time it said something new.

    The newest row of a source is the version in force. Its dates say since when a fee rule has
    read the way it does, which a replay of an older period needs.
    """

    __tablename__ = "fee_source_versions"
    __table_args__ = (
        Index(None, "source_key", "first_seen_at"),
        _one_of("venue", Venue),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    source_key: Mapped[str]
    venue: Mapped[str]
    kind: Mapped[str]  # API, DOCUMENT or FILE
    url: Mapped[str]
    content_hash: Mapped[str]
    content: Mapped[str | None]  # the page's text, or the API entries as JSON; NULL for a file
    first_seen_at: Mapped[datetime]
    first_seen_run_id: Mapped[UUID] = mapped_column(ForeignKey("agent_runs.id"))
    last_seen_at: Mapped[datetime]
    last_seen_run_id: Mapped[UUID] = mapped_column(ForeignKey("agent_runs.id"))


class TopicContractRow(_CreatedAt, Base):
    """A contract of a topic as a venue lists it. Wider than ``markets``, which holds only what the scanner pairs."""

    __tablename__ = "topic_contracts"
    __table_args__ = (
        UniqueConstraint("topic", "venue", "external_id"),
        Index(None, "topic", "venue", "gone_at"),
        _one_of("venue", Venue),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    topic: Mapped[str]
    venue: Mapped[str]
    external_id: Mapped[str]
    title: Mapped[str]
    event_ref: Mapped[str | None]
    event_title: Mapped[str | None]
    series_ref: Mapped[str | None]
    family: Mapped[str | None]  # the topic family it belongs to; NULL = no matcher covers it
    outcome_label: Mapped[str | None]
    url: Mapped[str | None]
    listed_at: Mapped[datetime | None]  # when the venue listed it
    close_at: Mapped[datetime | None]
    rules: Mapped[str]
    rules_hash: Mapped[str]
    fee: Mapped[dict[str, Any]]  # the venue's own fee fields for it, as last read
    baseline: Mapped[bool]  # recorded on the venue's first reading rather than seen to appear
    first_seen_at: Mapped[datetime]
    first_seen_run_id: Mapped[UUID] = mapped_column(ForeignKey("agent_runs.id"))
    last_seen_at: Mapped[datetime]
    last_seen_run_id: Mapped[UUID] = mapped_column(ForeignKey("agent_runs.id"))
    gone_at: Mapped[datetime | None]  # first run that no longer found it listed; NULL while it is open


class SeekerTaskRow(_CreatedAt, Base):
    """The Verifier's hand-off: a contract the Seeker should look for a counterpart of."""

    __tablename__ = "seeker_tasks"
    __table_args__ = (
        # At most one open task per contract.
        Index("uq_seeker_tasks_pending", "contract_id", unique=True, postgresql_where=text("status = 'PENDING'")),
        Index(None, "status", "created_at"),
        _one_of("reason", TaskReason),
        _one_of("status", TaskStatus),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    contract_id: Mapped[UUID] = mapped_column(ForeignKey("topic_contracts.id"))
    topic: Mapped[str]
    reason: Mapped[str]
    status: Mapped[str]
    created_run_id: Mapped[UUID] = mapped_column(ForeignKey("agent_runs.id"))
    handled_run_id: Mapped[UUID | None] = mapped_column(ForeignKey("agent_runs.id"))
    handled_at: Mapped[datetime | None]
    result: Mapped[dict[str, Any] | None]  # what the Seeker found, or why the task was dismissed

    contract: Mapped[TopicContractRow] = relationship()


# --------------------------------------------------------------------------------------------
# The trading side (``arbscan.ticks``, ``arbscan.executor``): order books tick by tick, and what
# the executor did with them. Recorded history and a live recorder write the same tables.
# --------------------------------------------------------------------------------------------


class TickStreamRow(_CreatedAt, Base):
    """One order book that is recorded: a venue's YES book of one market, from one source.

    On both venues an offer of NO at q is a bid for YES at 1 - q, so the YES book is the whole
    book. Kalshi lists bids on both sides; its NO bids are stored as YES asks at 1 - price.
    """

    __tablename__ = "tick_streams"
    __table_args__ = (
        UniqueConstraint("venue", "instrument", "source"),
        _one_of("venue", Venue),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)  # small, because every tick carries it
    venue: Mapped[str]
    instrument: Mapped[str]  # Kalshi ticker / Polymarket YES token id
    market_ref: Mapped[str | None]  # Kalshi event ticker / Polymarket condition id
    label: Mapped[str | None]
    pair_key: Mapped[str | None]  # the same on the two streams of one pair: the bet the executor buys on both venues
    settles_at: Mapped[datetime | None]  # when the bet is decided and a held pair pays out
    source: Mapped[str]  # where the ticks come from, e.g. "pmxt-archive" or "live"
    price_tick: Mapped[Decimal | None]
    min_order: Mapped[Decimal | None]
    fee_schedule: Mapped[dict[str, Any] | None]  # the taker schedule to price this stream's fills with
    first_ts: Mapped[datetime | None]
    last_ts: Mapped[datetime | None]
    updates: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    quotes: Mapped[int] = mapped_column(BigInteger, server_default=text("0"))
    quality: Mapped[dict[str, Any]]  # what the loader measured: restarts, repairs, agreement with the venue's own figures
    loaded_at: Mapped[datetime | None]


class TickUpdateRow(Base):
    """One change to a recorded book, in the venue's own time.

    ``kind``  R  the book starts again: forget every level; the L rows at the same instant rebuild it
              L  the size resting at ``side`` / ``price`` is now ``size`` (0: the level is gone)
              U  from here the book (or one ``side`` of it) cannot be trusted: the recording has a hole
              K  it can be trusted again
    ``side``  B bid, A ask. Replaying a stream in ``seq`` order from any R row gives the book.
    """

    __tablename__ = "tick_updates"
    __table_args__ = (
        Index(None, "ts"),
        CheckConstraint("kind IN ('R', 'L', 'U', 'K')", name="kind"),
        CheckConstraint("side IS NULL OR side IN ('B', 'A')", name="side"),
    )

    stream_id: Mapped[int] = mapped_column(ForeignKey("tick_streams.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)
    ts: Mapped[datetime]
    kind: Mapped[str]
    side: Mapped[str | None]
    price: Mapped[Decimal | None]
    size: Mapped[Decimal | None]


class TickQuoteRow(Base):
    """The best bid and ask of a recorded book after each update that changed them. Derived from ``tick_updates``, kept for analysis in SQL."""

    __tablename__ = "tick_quotes"
    __table_args__ = (Index(None, "stream_id", "ts"),)

    stream_id: Mapped[int] = mapped_column(ForeignKey("tick_streams.id"), primary_key=True)
    seq: Mapped[int] = mapped_column(BigInteger, primary_key=True)  # the update that produced it
    ts: Mapped[datetime]
    bid: Mapped[Decimal | None]
    bid_size: Mapped[Decimal | None]
    ask: Mapped[Decimal | None]
    ask_size: Mapped[Decimal | None]
    usable: Mapped[bool]  # False while the recording has a hole on either side


class ExecutorRunRow(_CreatedAt, Base):
    """One run of the executor over a span of ticks. Everything it does is simulated: it places no order anywhere."""

    __tablename__ = "executor_runs"
    __table_args__ = (
        Index(None, "started_at"),
        _one_of("status", RunStatus),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    name: Mapped[str]
    mode: Mapped[str]  # REPLAY: recorded ticks
    status: Mapped[str]
    span_start: Mapped[datetime]
    span_end: Mapped[datetime]
    config: Mapped[dict[str, Any]]  # delays, limits, fees and the pairs it traded
    summary: Mapped[dict[str, Any] | None]
    started_at: Mapped[datetime]
    finished_at: Mapped[datetime | None]
    error: Mapped[str | None]


class ExecutorTradeRow(Base):
    """One decision of the executor to buy a pair, and what its two simulated orders got."""

    __tablename__ = "executor_trades"
    __table_args__ = (
        UniqueConstraint("run_id", "seq"),
        Index(None, "run_id", "decided_at"),
        _one_of("direction", Direction),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    run_id: Mapped[UUID] = mapped_column(ForeignKey("executor_runs.id", ondelete="CASCADE"))
    seq: Mapped[int]
    pair_key: Mapped[str]
    pair_label: Mapped[str]
    direction: Mapped[str]
    decided_at: Mapped[datetime]  # book time at which the books showed the opportunity
    kalshi_arrived_at: Mapped[datetime]
    polymarket_arrived_at: Mapped[datetime]
    want_qty: Mapped[Decimal]  # the size the books allowed at the decision
    expected_net: Mapped[Decimal]  # what that size would have earned had both orders filled at once
    kalshi_best: Mapped[Decimal]  # best asks at the decision
    polymarket_best: Mapped[Decimal]
    kalshi_limit: Mapped[Decimal]  # the worst price each order accepts
    polymarket_limit: Mapped[Decimal]
    kalshi_filled: Mapped[Decimal]
    kalshi_cost: Mapped[Decimal]
    kalshi_fees: Mapped[Decimal]
    polymarket_filled: Mapped[Decimal]
    polymarket_cost: Mapped[Decimal]
    polymarket_fees: Mapped[Decimal]
    paired_qty: Mapped[Decimal]  # contracts held on both venues: these pay 1 each whatever happens
    locked_profit: Mapped[Decimal]  # paired_qty minus what the paired contracts cost, fees included
    residual_qty: Mapped[Decimal]  # filled on one venue only
    residual_venue: Mapped[str | None]
    residual_pnl: Mapped[Decimal]  # from selling that remainder back at once, fees included
    net_profit: Mapped[Decimal]  # locked_profit + residual_pnl
    capital: Mapped[Decimal]  # cash the paired contracts tie up until the market settles
    settles_at: Mapped[datetime | None]
    details: Mapped[dict[str, Any]]  # the fills level by level
