"""Response shapes. They wrap the shared contracts with database identity; decimals leave as strings."""

from __future__ import annotations

from decimal import Decimal
from typing import Any
from uuid import UUID

from pydantic import BaseModel

from arbscan.contracts import (
    DataOrigin,
    Direction,
    EvaluationResult,
    EvaluationStatus,
    MatchVerdict,
    NormalizedMarket,
    OrderBookSnapshot,
    Outcome,
    ReasonCode,
    RunMode,
    RunStatus,
    UtcDatetime,
    Venue,
    Verdict,
    VerdictSource,
)


class RunOut(BaseModel):
    id: UUID
    mode: RunMode
    status: RunStatus
    as_of: UtcDatetime
    data_origin: DataOrigin
    input_revision: str
    config: dict[str, Any]
    created_at: UtcDatetime
    started_at: UtcDatetime | None
    finished_at: UtcDatetime | None
    evaluation_count: int


class MarketBrief(BaseModel):
    id: UUID
    venue: Venue
    external_id: str
    title: str
    data_origin: DataOrigin


class BookBrief(BaseModel):
    id: UUID
    outcome: Outcome
    captured_at: UtcDatetime
    source_ts: UtcDatetime | None
    data_origin: DataOrigin


class VerdictBrief(BaseModel):
    id: UUID
    verdict: Verdict
    source: VerdictSource


class EvaluationSummary(BaseModel):
    """One Scanner row."""

    id: UUID
    run_id: UUID
    pair_id: UUID
    direction: Direction
    method: str
    status: EvaluationStatus
    reason_codes: list[ReasonCode]
    gross_spread: Decimal | None
    target_qty: Decimal
    position_qty: Decimal | None
    kalshi_cost: Decimal | None
    polymarket_cost: Decimal | None
    total_fees: Decimal | None
    net_profit: Decimal | None
    kalshi_market: MarketBrief
    polymarket_market: MarketBrief
    kalshi_book: BookBrief | None
    polymarket_book: BookBrief | None
    verdict: VerdictBrief | None  # the verdict this evaluation read; None if it stopped earlier
    created_at: UtcDatetime


class MarketDetail(BaseModel):
    id: UUID
    rule_version_id: UUID
    market: NormalizedMarket  # with the rule version in force at the run's as_of


class VerdictDetail(BaseModel):
    id: UUID
    verdict: MatchVerdict


class StoredEvaluation(BaseModel):
    id: UUID
    run_id: UUID
    pair_id: UUID
    verdict_id: UUID | None
    created_at: UtcDatetime
    result: EvaluationResult


class EvaluationDetail(BaseModel):
    """Everything the Pair Detail page shows for one evaluation."""

    run: RunOut
    evaluation: StoredEvaluation
    kalshi_market: MarketDetail
    polymarket_market: MarketDetail
    kalshi_book: OrderBookSnapshot | None  # the snapshots this evaluation priced
    polymarket_book: OrderBookSnapshot | None
    verdict: VerdictDetail | None
