"""Response shapes. They wrap the shared contracts with database identity; decimals leave as strings."""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel

from arbscan.agents.report import AgentStatus, TaskReason, TaskStatus, VerifierReport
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
    ReviewDecision,
    ReviewStatus,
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
    error: str | None = None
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


# --------------------------------------------------------------------------------------------
# Pairs and their review (the watchlist)
# --------------------------------------------------------------------------------------------


class PairMarket(BaseModel):
    id: UUID
    venue: Venue
    external_id: str
    title: str
    event_title: str | None
    outcome_label: str | None
    status: str
    close_at: UtcDatetime
    data_origin: DataOrigin


class DirectionQuote(BaseModel):
    """The latest evaluation of one direction of a pair: what it costs to buy both legs right now."""

    evaluation_id: UUID
    run_id: UUID
    as_of: UtcDatetime
    direction: Direction
    status: EvaluationStatus
    reason_codes: list[ReasonCode]
    kalshi_best_ask: Decimal | None
    polymarket_best_ask: Decimal | None
    gross_spread: Decimal | None
    position_qty: Decimal | None
    total_fees: Decimal | None
    net_profit: Decimal | None


class PairOut(BaseModel):
    id: UUID
    source: str
    note: str | None
    suggestion: dict[str, Any] | None
    review_status: ReviewStatus
    reviewed_by: str | None  # who made the decision in force, if any
    reviewed_at: UtcDatetime | None
    review_note: str | None
    kalshi_market: PairMarket
    polymarket_market: PairMarket
    quotes: list[DirectionQuote]  # from the latest live round; empty if the pair was not in it
    open_episodes: int
    history_episodes: int  # estimated arbitrages of the last 7 days, from the venues' price history
    history_confirmed: int  # of which a real Polymarket fill confirms
    created_at: UtcDatetime


class CandidateRun(BaseModel):
    """The Seeker's newest run over the live markets, as far as it has read."""

    id: UUID
    started_at: UtcDatetime
    finished_at: UtcDatetime | None
    model: str | None
    contracts: int  # Kalshi contracts it was given
    read: int  # of which the agent has answered
    failed: int  # of which the model did not answer
    problem: str | None  # why, for the first of them
    found: int  # one-to-one pairs it read, from both rule texts, as paying in exactly the same cases
    unpaired: int  # of which no stored pair exists, so the list cannot show them


class CandidatesOut(BaseModel):
    """What the Watchlist lists under "Candidates awaiting review" (arbscan.agents.candidates)."""

    mode: str  # matcher: every pending pair. seeker: a pair only once the Seeker's live run read it as the same, or the box added it
    state: str  # all | none | cleared | running | stopped | finished
    pair_ids: list[UUID]  # the pending pairs the list shows
    held_back: int  # pending pairs of two open markets it does not show: stored, and waiting for the Seeker's run or the box
    cleared_at: UtcDatetime | None
    run: CandidateRun | None


class ReviewRecord(BaseModel):
    """One past decision on a pair."""

    id: UUID
    status: ReviewStatus
    verdict: Verdict
    source: VerdictSource
    decided_by: str
    decided_at: UtcDatetime
    notes: str | None
    applies_to_current_rules: bool


class PairDetail(BaseModel):
    pair: PairOut
    kalshi_market: MarketDetail
    polymarket_market: MarketDetail
    history: list[ReviewRecord]


class ReviewRequest(BaseModel):
    decision: ReviewDecision
    reviewer: str
    note: str | None = None


# --------------------------------------------------------------------------------------------
# Arbitrage episodes of a time window
# --------------------------------------------------------------------------------------------


class EpisodeOut(BaseModel):
    id: UUID
    pair_id: UUID
    pair_note: str | None
    kalshi_label: str | None
    polymarket_label: str | None
    event_title: str | None
    direction: Direction
    started_at: UtcDatetime
    last_seen_at: UtcDatetime
    ended_at: UtcDatetime | None
    end_reason: str | None
    is_open: bool
    duration_seconds: int
    rounds: int
    first_net_profit: Decimal
    first_position_qty: Decimal
    first_run_id: UUID
    first_evaluation_id: UUID
    peak_net_profit: Decimal
    peak_position_qty: Decimal
    peak_at: UtcDatetime
    peak_run_id: UUID
    peak_evaluation_id: UUID


class OverviewOut(BaseModel):
    """How many arbitrages the tracked pairs showed in a window, for how long, and worth how much."""

    days: int
    window_start: UtcDatetime
    window_end: UtcDatetime
    collecting_since: UtcDatetime | None  # the first live round ever stored; nothing is known before it
    last_scan_at: UtcDatetime | None
    scan_interval_seconds: int | None
    position_cap: Decimal | None
    rounds: int
    rounds_with_errors: int
    pairs_tracked: int
    pairs_pending: int
    pairs_rejected: int
    episodes_count: int
    episodes_open: int
    total_duration_seconds: int
    median_duration_seconds: int | None
    longest_duration_seconds: int | None
    profit_at_detection: Decimal  # sum over episodes of the net profit on the first round each appeared
    profit_at_peak: Decimal  # sum over episodes of the best net profit each reached
    episodes: list[EpisodeOut]


# --------------------------------------------------------------------------------------------
# Funnel
# --------------------------------------------------------------------------------------------


class FunnelStage(BaseModel):
    stage: str
    reached: int  # evaluations that got to this gate
    passed: int  # evaluations that cleared it


class StopReason(BaseModel):
    status: EvaluationStatus
    reason_codes: list[str]
    count: int


class FunnelOut(BaseModel):
    """Stage survival. The counting unit is one pair, in one round, in one direction."""

    scope: str
    unit: str = "pair x round x direction"
    total: int
    stages: list[FunnelStage]
    stop_reasons: list[StopReason]


# --------------------------------------------------------------------------------------------
# Estimates of past arbitrages, from the venues' price history
# --------------------------------------------------------------------------------------------


class HistoryTotals(BaseModel):
    """A set of past arbitrages added up. Each profit is for that arbitrage's own size: the notional, or less
    where Polymarket's best price held less. Kalshi's size is assumed throughout."""

    count: int
    open: int
    total_duration_seconds: int
    median_duration_seconds: int | None
    longest_duration_seconds: int | None
    profit_at_first: Decimal  # sum of each one's net profit in the first interval it held
    profit_at_peak: Decimal  # sum of each one's best net profit
    best_peak: Decimal | None


class HistoryEpisodeOut(BaseModel):
    id: UUID
    pair_id: UUID
    pair_note: str | None
    kalshi_label: str | None
    polymarket_label: str | None
    event_title: str | None
    review_status: ReviewStatus
    direction: Direction
    started_at: UtcDatetime
    seen_until: UtcDatetime  # end of the last interval in which it held
    ended_at: UtcDatetime | None
    end_reason: str | None
    is_open: bool
    duration_seconds: int
    intervals: int
    resolution_seconds: int  # how fine the duration is: 60 or 300
    notional_qty: Decimal
    first_net_profit: Decimal
    peak_net_profit: Decimal
    peak_at: UtcDatetime
    peak_kalshi_ask: Decimal
    peak_polymarket_ask: Decimal
    peak_qty: Decimal  # contracts the peak profit is for
    quotes: str  # Polymarket's side: REAL quotes throughout, MIXED, or ESTIMATED from its midpoint
    real_intervals: int
    confirmed: bool  # a real Polymarket fill inside it was itself at an arbitrage price
    fill_intervals: int
    fill_size: Decimal


class HistoryPairSummary(BaseModel):
    pair_id: UUID
    pair_note: str | None
    event_title: str | None
    kalshi_label: str | None
    polymarket_label: str | None
    close_at: UtcDatetime
    review_status: ReviewStatus
    all: HistoryTotals
    real: HistoryTotals  # those priced on Polymarket's real quotes throughout
    confirmed: HistoryTotals  # those with a real Polymarket fill at an arbitrage price
    covered_from: UtcDatetime | None
    covered_to: UtcDatetime | None
    error: str | None


class HistoryCalibration(BaseModel):
    """The history set against the scanner's own order books over the hours where both exist."""

    since: UtcDatetime
    kalshi_compared: int
    kalshi_same: int
    kalshi_estimate_higher: int  # the history keeps the worst quote of an interval, so it can only err on this side
    polymarket_compared: int
    polymarket_real_compared: int  # of which the history had Polymarket's real quotes
    polymarket_real_same: int
    polymarket_real_higher: int  # expected: the history keeps the worst quote of the minute
    polymarket_real_lower: int
    polymarket_real_within_half_cent: int
    polymarket_same: int
    polymarket_within_half_cent: int
    polymarket_estimate_higher: int  # the cautious side, expected from keeping the worst quote of the minute
    polymarket_estimate_lower: int  # the optimistic side: the price used was below the real one
    polymarket_mean_difference: Decimal | None  # estimated ask minus real ask
    spread_compared: int
    spread_same_sign: int  # estimate and book agree on whether the two best asks add up to less than the payout


class HistoryCoverageOut(BaseModel):
    covered_from: UtcDatetime | None
    covered_to: UtcDatetime | None
    fine_from: UtcDatetime | None  # one-minute intervals from here on, five-minute ones before
    points: int
    real_points: int  # intervals priced on Polymarket's real quotes
    real_from: UtcDatetime | None
    real_to: UtcDatetime | None
    fill_intervals: int
    notional_qty: Decimal
    spread_fallback: Decimal | None
    spread_basis: str
    version: str
    computed_at: UtcDatetime
    error: str | None


class HistoryOut(BaseModel):
    """Past arbitrages of a window, over every live pair that is not rejected."""

    days: int
    window_start: UtcDatetime
    window_end: UtcDatetime
    notional_qty: Decimal | None
    pairs_covered: int
    pairs_with_errors: int
    covered_from: UtcDatetime | None
    covered_to: UtcDatetime | None
    fine_from: UtcDatetime | None
    real_from: UtcDatetime | None  # Polymarket's real quotes cover the pairs from here ...
    real_to: UtcDatetime | None  # ... to here; after it only its midpoint is known so far
    points: int  # intervals stored for the pairs
    real_points: int  # of which priced on Polymarket's real quotes
    archive_credit: str  # where those real quotes come from, and under which licence
    computed_at: UtcDatetime | None
    all: HistoryTotals
    real: HistoryTotals  # those priced on Polymarket's real quotes throughout
    confirmed: HistoryTotals  # those with a real Polymarket fill at an arbitrage price
    on_tracked_pairs: int  # how many of them are on pairs a person has approved
    calibration: HistoryCalibration | None
    pairs: list[HistoryPairSummary]
    episodes: list[HistoryEpisodeOut]  # the largest by peak net profit, up to the requested limit


class HistorySeriesPoint(BaseModel):
    at: UtcDatetime
    seconds: int
    net_yes_no: Decimal | None  # best estimated net profit in the bin: buy Kalshi YES + Polymarket NO
    net_no_yes: Decimal | None  # ... buy Kalshi NO + Polymarket YES


class PairHistoryOut(BaseModel):
    pair_id: UUID
    days: int
    window_start: UtcDatetime
    window_end: UtcDatetime
    coverage: HistoryCoverageOut | None
    calibration: HistoryCalibration | None
    half_spread_min: Decimal | None  # range of Polymarket half spreads used where its real quotes are missing
    half_spread_max: Decimal | None
    intervals: int
    intervals_real: int  # of which priced on Polymarket's real quotes
    intervals_with_fills: int
    archive_credit: str
    all: HistoryTotals
    real: HistoryTotals
    confirmed: HistoryTotals
    series: list[HistorySeriesPoint]
    episodes: list[HistoryEpisodeOut]


# --------------------------------------------------------------------------------------------
# The agents
# --------------------------------------------------------------------------------------------


class AgentRunOut(BaseModel):
    id: UUID
    agent: str
    topic: str
    status: AgentStatus
    started_at: UtcDatetime
    finished_at: UtcDatetime | None
    headline: str | None
    llm_model: str | None
    review_findings: int  # findings of this run that a person should look at


class SeekerTaskOut(BaseModel):
    id: UUID
    reason: TaskReason
    status: TaskStatus
    created_at: UtcDatetime
    venue: Venue
    external_id: str
    title: str
    event_title: str | None
    family: str | None
    url: str | None
    listed_at: UtcDatetime | None
    close_at: UtcDatetime | None


class SeekerQueueOut(BaseModel):
    """The Verifier's hand-off as it stands: what waits for the Seeker."""

    pending: int
    by_reason: dict[str, int]
    by_venue: dict[str, int]
    in_family: int  # waiting contracts a name matcher can pair
    oldest_at: UtcDatetime | None
    tasks: list[SeekerTaskOut]  # the first few: family contracts first, then the newest


class VerifierOut(BaseModel):
    """One Verifier run with its report, the runs around it, and the Seeker's queue now."""

    run: AgentRunOut | None  # None until the Verifier has run once
    report: VerifierReport | None
    runs: list[AgentRunOut]  # newest first
    queue: SeekerQueueOut
    interval_hours: int | None  # how often the worker runs it; None when that is not known here


# --------------------------------------------------------------------------------------------
# The Live page
# --------------------------------------------------------------------------------------------


class LivePairOut(BaseModel):
    """One pair as the Live page needs it: where each venue's book is, and the taker rate to show beside it."""

    id: UUID
    name: str
    event_title: str | None
    kalshi_label: str | None
    polymarket_label: str | None
    review_status: ReviewStatus
    close_at: UtcDatetime
    kalshi_ticker: str
    kalshi_fee_model: str | None  # QUADRATIC: rate x price x (1 - price) per contract; PER_CONTRACT: rate
    kalshi_fee_rate: Decimal | None
    polymarket_condition_id: str
    polymarket_yes_token: str
    polymarket_no_token: str
    polymarket_fee_model: str | None
    polymarket_fee_rate: Decimal | None


class LiveViewOut(BaseModel):
    """Which pairs the Live page shows (``LIVE_PAIRS``)."""

    pairs: Literal["all", "approved"]  # all: every open pair nobody rejected. approved: only pairs a person approved
    shown: int
    held_back: int  # open pairs awaiting review, kept off the page until a person approves them; 0 while every pair is shown
    closed: int  # approved pairs the page cannot show: one of their markets has closed or settled, so it has no live book


class LiveBookOut(BaseModel):
    """One YES book, best price first on each side, as ``[price, size]``."""

    bids: list[tuple[Decimal, Decimal]]
    asks: list[tuple[Decimal, Decimal]]


class KalshiBooksOut(BaseModel):
    read_at: UtcDatetime  # when Kalshi was asked (REST), or when the books were taken from the stream (websocket)
    took_ms: int  # how long Kalshi took to answer; 0 for the websocket, whose books are already in memory
    source: Literal["websocket", "rest"] = "rest"
    note: str | None = None  # with REST: why the websocket was not used (no key, connecting, ...)
    books: dict[str, LiveBookOut]  # by ticker


# --------------------------------------------------------------------------------------------
# The simulated executor
# --------------------------------------------------------------------------------------------


class ExecutorRunOut(BaseModel):
    """One stored run of the simulated executor: what it was allowed to do, and what it added up to."""

    id: UUID
    name: str
    mode: str
    status: RunStatus
    span_start: UtcDatetime
    span_end: UtcDatetime
    started_at: UtcDatetime
    finished_at: UtcDatetime | None
    error: str | None
    source: str | None  # which recording of the ticks it read
    version: str | None
    pairs: int  # pairs it watched
    # What it was allowed to do.
    bankroll: Decimal
    max_trade_qty: Decimal
    pair_capital_share: Decimal
    kalshi_delay_ms: int
    polymarket_delay_ms: int
    min_net: Decimal
    min_annual_yield: Decimal
    polymarket_fee: str  # "stored": the schedule stored with the stream; "none": no Polymarket fee
    # What it added up to. None until the run has completed.
    decisions: int | None
    both_filled_in_full: int | None
    partly_filled: int | None
    one_leg_only: int | None
    nothing_filled: int | None
    moments_priced: int | None
    skipped_no_cash: int | None
    skipped_pair_limit: int | None
    skipped_low_yield: int | None
    paired_qty: Decimal | None
    capital: Decimal | None  # cash tied up in held pairs until they settle
    locked_profit: Decimal | None
    residual_qty: Decimal | None  # contracts filled on one venue only, sold back at once
    residual_pnl: Decimal | None
    net_profit: Decimal | None
    expected_net: Decimal | None  # what the decisions expected before their orders arrived
    return_on_capital: Decimal | None
    return_a_year: Decimal | None
    cash_left: Decimal | None


class ExecutorPairOut(BaseModel):
    """One pair's share of a run."""

    pair_key: str
    label: str
    settles_at: UtcDatetime | None
    trades: int
    paired_qty: Decimal
    capital: Decimal
    locked_profit: Decimal
    residual_pnl: Decimal
    net_profit: Decimal
    return_on_capital: Decimal | None
    return_a_year: Decimal | None


class ExecutorBandOut(BaseModel):
    """The decisions of a run whose held pairs lock a return a year inside one band."""

    key: str
    label: str
    trades: int
    capital: Decimal
    locked_profit: Decimal
    residual_pnl: Decimal
    net_profit: Decimal


class ExecutorCurvePoint(BaseModel):
    """Running totals of a run at the end of one step of its span."""

    at: UtcDatetime
    trades: int  # decisions made within the step
    expected_net: Decimal  # running totals from here down: what the decisions expected ...
    net_profit: Decimal  # ... and what their orders made of it
    locked_profit: Decimal
    capital: Decimal


class ExecutorTradeOut(BaseModel):
    """One decision and what its two simulated orders got."""

    id: UUID
    seq: int
    pair_key: str
    pair_label: str
    direction: Direction
    decided_at: UtcDatetime
    want_qty: Decimal
    expected_net: Decimal
    kalshi_best: Decimal  # the best price to pay on each venue when it decided
    polymarket_best: Decimal
    kalshi_limit: Decimal  # the worst price each order was allowed to pay
    polymarket_limit: Decimal
    kalshi_filled: Decimal
    polymarket_filled: Decimal
    paired_qty: Decimal
    capital: Decimal
    locked_profit: Decimal
    residual_qty: Decimal
    residual_venue: Venue | None
    residual_pnl: Decimal
    net_profit: Decimal


class ExecutorRunDetail(BaseModel):
    run: ExecutorRunOut
    pairs: list[ExecutorPairOut]  # every pair the run watched, most profitable first
    bands: list[ExecutorBandOut]
    curve: list[ExecutorCurvePoint]
    best: list[ExecutorTradeOut]  # the decisions that earned most
    worst: list[ExecutorTradeOut]  # the decisions that lost most


class TickStreamOut(BaseModel):
    """One recorded order book in the tick store."""

    id: int
    venue: Venue
    instrument: str
    label: str | None
    pair_key: str | None
    settles_at: UtcDatetime | None
    source: str
    first_ts: UtcDatetime | None
    last_ts: UtcDatetime | None
    updates: int
    quotes: int
    quality: dict[str, Any]  # what the loader measured: usable hours, restarts, checks against the venue's own figures


class ExecutorOut(BaseModel):
    """The simulated executor: every stored run, one of them in detail, and the tick store they read."""

    runs: list[ExecutorRunOut]  # newest first
    detail: ExecutorRunDetail | None  # the run asked for, or the newest; None until a run is stored
    streams: list[TickStreamOut]
