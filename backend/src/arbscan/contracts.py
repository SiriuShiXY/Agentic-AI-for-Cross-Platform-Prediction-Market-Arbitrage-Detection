"""Shared data contracts for the Kalshi x Polymarket scanner.

Anything that crosses a module boundary (venue adapter -> worker -> pricing -> database -> API ->
web) is one of the models in this file. The conventions are enforced here rather than left to
discipline:

* Prices, sizes and money are ``Decimal``. Floats are rejected at validation time, so a value can
  never pick up binary rounding on its way in. In JSON they travel as strings.
* Timestamps must be timezone-aware and are normalised to UTC.
* Every record states where its content came from (``DataOrigin``) and every verdict states who
  decided it (``VerdictSource``), so a synthetic sample or a hand-written verdict can never pass
  for live venue data or an agent decision.
* Models are immutable and reject unknown fields, so a typo in a fixture or an adapter fails loudly.

The four contracts the design document names are ``NormalizedMarket``, ``OrderBookSnapshot``,
``MatchVerdict`` and ``EvaluationResult``; the remaining models are their parts.
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from decimal import ROUND_CEILING, ROUND_HALF_UP, Context, Decimal
from enum import StrEnum
from typing import Annotated, Any, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    AwareDatetime,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    field_validator,
    model_validator,
)

# --------------------------------------------------------------------------------------------
# Scalar types
# --------------------------------------------------------------------------------------------


def _no_floats(value: Any) -> Any:
    if isinstance(value, (float, bool)):
        raise ValueError(
            "prices, sizes and money must be given as a decimal string, an int or a Decimal; "
            "floats are not accepted"
        )
    return value


def _to_utc(value: datetime) -> datetime:
    return value.astimezone(timezone.utc)


Dec = Annotated[Decimal, BeforeValidator(_no_floats)]
"""A Decimal that refuses floats. NaN and infinities are rejected by pydantic's Decimal handling."""

UtcDatetime = Annotated[AwareDatetime, AfterValidator(_to_utc)]
"""A timezone-aware datetime, normalised to UTC. Naive datetimes are rejected."""


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# --------------------------------------------------------------------------------------------
# Vocabulary
# --------------------------------------------------------------------------------------------


class Venue(StrEnum):
    KALSHI = "KALSHI"
    POLYMARKET = "POLYMARKET"


class Outcome(StrEnum):
    YES = "YES"
    NO = "NO"


class DataOrigin(StrEnum):
    """Where a record's content came from."""

    SYNTHETIC = "SYNTHETIC"  # hand-built sample; never observed on a venue
    LIVE = "LIVE"  # read from a venue API by an adapter


class MarketStatus(StrEnum):
    OPEN = "OPEN"
    CLOSED = "CLOSED"
    SETTLED = "SETTLED"


class Verdict(StrEnum):
    EQUIVALENT = "EQUIVALENT"
    NON_EQUIVALENT = "NON_EQUIVALENT"
    NEEDS_REVIEW = "NEEDS_REVIEW"


class VerdictSource(StrEnum):
    """Who decided a match verdict."""

    MANUAL = "MANUAL"  # written by a person
    AGENT = "AGENT"  # produced by the Langflow verification agent


class ReviewDecision(StrEnum):
    """What a person decides about a candidate pair."""

    APPROVE = "APPROVE"  # the two markets settle the same way: track the pair
    REJECT = "REJECT"  # they do not: stop scanning it
    RESET = "RESET"  # undo an earlier decision; the pair waits for review again


class ReviewStatus(StrEnum):
    """Where a candidate pair stands, derived from the latest verdict on its current rule versions."""

    PENDING = "PENDING"
    APPROVED = "APPROVED"
    REJECTED = "REJECTED"


class RunMode(StrEnum):
    LIVE = "LIVE"
    REPLAY = "REPLAY"


class RunStatus(StrEnum):
    PENDING = "PENDING"  # inputs stored, not evaluated yet
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"


class Direction(StrEnum):
    """Which two legs are bought. One of the pair pays 1 whatever the outcome."""

    KALSHI_YES_POLYMARKET_NO = "KALSHI_YES_POLYMARKET_NO"  # direction A in the design document
    KALSHI_NO_POLYMARKET_YES = "KALSHI_NO_POLYMARKET_YES"  # direction B


class EvaluationStatus(StrEnum):
    """Where an evaluation ended up. Everything except PASS names the first gate that stopped it."""

    INSUFFICIENT_DATA = "INSUFFICIENT_DATA"
    NO_POSITIVE_GROSS_SPREAD = "NO_POSITIVE_GROSS_SPREAD"
    NOT_EQUIVALENT = "NOT_EQUIVALENT"
    NEEDS_REVIEW = "NEEDS_REVIEW"
    INSUFFICIENT_DEPTH = "INSUFFICIENT_DEPTH"
    NO_NET_PROFIT_AFTER_FEES = "NO_NET_PROFIT_AFTER_FEES"
    PASS = "PASS"  # met every gate, on the stored snapshots and stated assumptions


class ReasonCode(StrEnum):
    MISSING_BOOK_KALSHI = "MISSING_BOOK_KALSHI"
    MISSING_BOOK_POLYMARKET = "MISSING_BOOK_POLYMARKET"
    NO_ASKS_KALSHI = "NO_ASKS_KALSHI"
    NO_ASKS_POLYMARKET = "NO_ASKS_POLYMARKET"
    GROSS_SPREAD_NOT_POSITIVE = "GROSS_SPREAD_NOT_POSITIVE"
    NO_VERDICT_FOR_RULE_VERSIONS = "NO_VERDICT_FOR_RULE_VERSIONS"
    VERDICT_NON_EQUIVALENT = "VERDICT_NON_EQUIVALENT"
    VERDICT_NEEDS_REVIEW = "VERDICT_NEEDS_REVIEW"
    FEE_SCHEDULE_UNKNOWN_KALSHI = "FEE_SCHEDULE_UNKNOWN_KALSHI"
    FEE_SCHEDULE_UNKNOWN_POLYMARKET = "FEE_SCHEDULE_UNKNOWN_POLYMARKET"
    STALE_BOOK_KALSHI = "STALE_BOOK_KALSHI"
    STALE_BOOK_POLYMARKET = "STALE_BOOK_POLYMARKET"
    VENUE_TIME_SKEW = "VENUE_TIME_SKEW"
    BELOW_MIN_ORDER_SIZE = "BELOW_MIN_ORDER_SIZE"
    DEPTH_BELOW_TARGET = "DEPTH_BELOW_TARGET"
    NET_PROFIT_NOT_POSITIVE = "NET_PROFIT_NOT_POSITIVE"


class Stage(StrEnum):
    """The gates of one evaluation, in the order they run."""

    BOOKS = "BOOKS"
    GROSS_SPREAD = "GROSS_SPREAD"
    MATCH_VERDICT = "MATCH_VERDICT"
    DEPTH_AND_FEES = "DEPTH_AND_FEES"


class StageOutcome(StrEnum):
    PASSED = "PASSED"
    FAILED = "FAILED"
    NOT_REACHED = "NOT_REACHED"  # an earlier gate stopped the evaluation


# --------------------------------------------------------------------------------------------
# Fees
# --------------------------------------------------------------------------------------------

# Rounding a fee is the one place a result is deliberately not exact, so it runs in its own
# context: the pricing context raises on any inexact operation.
_ROUNDING = Context(prec=60)
_FILL_ROUNDING = {"UP": ROUND_CEILING, "HALF_UP": ROUND_HALF_UP}


class FeeSchedule(Contract):
    """How a venue charges a taker.

    ``PER_CONTRACT``  fee = rate * qty                         a flat amount per contract
    ``QUADRATIC``     fee = rate * qty * price * (1 - price)   the curve both venues publish

    The fee of each fill is rounded to ``fill_fee_places`` decimals when that is set. A venue that
    keeps balances on a grid then charges whatever brings the whole order - cost plus fees - up
    to the next multiple of ``order_charge_step``.
    """

    model: Literal["PER_CONTRACT", "QUADRATIC"]
    rate: Dec = Field(ge=0)
    fill_fee_places: int | None = Field(default=None, ge=0, le=12)
    fill_fee_rounding: Literal["UP", "HALF_UP"] = "UP"
    order_charge_step: Dec | None = Field(default=None, gt=0)
    version: str = Field(min_length=1)
    source: str | None = None  # where the parameters come from
    note: str | None = None

    @field_validator("order_charge_step")
    @classmethod
    def _step_is_a_power_of_ten(cls, step: Decimal | None) -> Decimal | None:
        if step is not None and step.as_tuple().digits != (1,):
            raise ValueError("order_charge_step must be a power of ten, e.g. 0.0001 or 0.01")
        return step

    def unit_fee(self, price: Decimal) -> Decimal:
        """Fee per contract at ``price``, before rounding. Used to decide how much is worth buying."""
        if self.model == "PER_CONTRACT":
            return self.rate
        return self.rate * price * (1 - price)

    def fee_for_fill(self, *, price: Decimal, qty: Decimal) -> Decimal:
        fee = self.unit_fee(price) * qty
        if self.fill_fee_places is None:
            return fee
        grid = Decimal(1).scaleb(-self.fill_fee_places)
        return fee.quantize(grid, rounding=_FILL_ROUNDING[self.fill_fee_rounding], context=_ROUNDING)

    def order_adjustment(self, *, cost: Decimal, fees: Decimal) -> Decimal:
        """What the venue adds so that cost + fees lands on its balance grid; 0 without a grid."""
        if self.order_charge_step is None:
            return Decimal(0)
        total = cost + fees
        return total.quantize(self.order_charge_step, rounding=ROUND_CEILING, context=_ROUNDING) - total


# --------------------------------------------------------------------------------------------
# NormalizedMarket
# --------------------------------------------------------------------------------------------


def rule_text_hash(raw_rules: str) -> str:
    """Identity of a rule version: SHA-256 of the rule text exactly as captured."""
    return hashlib.sha256(raw_rules.encode("utf-8")).hexdigest()


class MarketRules(Contract):
    """One captured version of a market's settlement rules. Versions are append-only."""

    rule_hash: str
    captured_at: UtcDatetime
    raw_rules: str = Field(min_length=1)
    resolution_source: str | None = None
    source_links: tuple[str, ...] = ()
    data_origin: DataOrigin
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def _derive_hash(cls, data: Any) -> Any:
        if isinstance(data, dict) and "rule_hash" not in data and isinstance(data.get("raw_rules"), str):
            return {**data, "rule_hash": rule_text_hash(data["raw_rules"])}
        return data

    @model_validator(mode="after")
    def _hash_matches_text(self) -> MarketRules:
        if self.rule_hash != rule_text_hash(self.raw_rules):
            raise ValueError("rule_hash is not the SHA-256 of raw_rules")
        return self


class NormalizedMarket(Contract):
    """A binary YES/NO market in the shape both venue adapters emit."""

    venue: Venue
    external_id: str = Field(min_length=1)  # Kalshi ticker / Polymarket condition id
    title: str = Field(min_length=1)
    status: MarketStatus
    close_at: UtcDatetime  # trading stops
    observation_at: UtcDatetime | None = None  # the underlying fact is observed
    expected_payout_at: UtcDatetime | None = None  # proceeds are expected back
    # Venue-side instrument for each outcome: the CLOB token id on Polymarket, the side of the
    # ticker ("yes" / "no") on Kalshi.
    outcome_tokens: dict[Outcome, str]
    event_ref: str | None = None  # Kalshi event ticker, Polymarket event slug
    event_title: str | None = None  # the event the market belongs to, e.g. "Fed decision in Dec 2026?"
    outcome_label: str | None = None  # this market's bucket within its event, e.g. "Hike 25bps"
    quote_currency: str = Field(min_length=1)
    payout_per_contract: Dec = Field(default=Decimal("1"), gt=0)
    fee_schedule: FeeSchedule | None = None  # the venue's taker fees for this market; None = unknown
    data_origin: DataOrigin
    rules: MarketRules
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("outcome_tokens")
    @classmethod
    def _both_outcomes_mapped(cls, tokens: dict[Outcome, str]) -> dict[Outcome, str]:
        if set(tokens) != {Outcome.YES, Outcome.NO} or not all(tokens.values()):
            raise ValueError("outcome_tokens must map both YES and NO to a non-empty instrument id")
        return tokens


# --------------------------------------------------------------------------------------------
# OrderBookSnapshot
# --------------------------------------------------------------------------------------------


class PriceLevel(Contract):
    # A binary contract pays 1, so a tradable quote lies strictly between 0 and 1.
    price: Dec = Field(gt=0, lt=1)
    size: Dec = Field(gt=0)


def _one_level_per_price(levels: tuple[PriceLevel, ...], *, side: str, best_is_highest: bool) -> tuple[PriceLevel, ...]:
    prices = [level.price for level in levels]
    if len(set(prices)) != len(prices):
        raise ValueError(f"{side}: more than one level at the same price")
    return tuple(sorted(levels, key=lambda level: level.price, reverse=best_is_highest))


class OrderBookSnapshot(Contract):
    """One side-by-side view of a single outcome's book at one moment.

    ``bids`` and ``asks`` are always best-first after validation (highest bid, lowest ask),
    whatever order the venue sent them in. ``asks`` are prices at which this outcome can be bought.
    """

    snapshot_id: UUID
    venue: Venue
    market_external_id: str = Field(min_length=1)
    outcome: Outcome
    source_ts: UtcDatetime | None = None  # the venue's own timestamp, when it provides one
    captured_at: UtcDatetime  # when we read the book
    bids: tuple[PriceLevel, ...]
    asks: tuple[PriceLevel, ...]
    tick_size: Dec = Field(gt=0)
    min_size: Dec = Field(gt=0)  # smallest order the venue accepts
    quote_currency: str = Field(min_length=1)
    data_origin: DataOrigin
    raw_payload: dict[str, Any] = Field(default_factory=dict)

    @field_validator("bids")
    @classmethod
    def _bids_best_first(cls, levels: tuple[PriceLevel, ...]) -> tuple[PriceLevel, ...]:
        return _one_level_per_price(levels, side="bids", best_is_highest=True)

    @field_validator("asks")
    @classmethod
    def _asks_best_first(cls, levels: tuple[PriceLevel, ...]) -> tuple[PriceLevel, ...]:
        return _one_level_per_price(levels, side="asks", best_is_highest=False)

    @property
    def best_ask(self) -> PriceLevel | None:
        return self.asks[0] if self.asks else None

    @property
    def best_bid(self) -> PriceLevel | None:
        return self.bids[0] if self.bids else None

    @property
    def ask_depth(self) -> Decimal:
        return sum((level.size for level in self.asks), Decimal(0))


# --------------------------------------------------------------------------------------------
# MatchVerdict
# --------------------------------------------------------------------------------------------


class Citation(Contract):
    """A verbatim quote from one rule version, with where to find it."""

    venue: Venue
    rule_hash: str
    locator: str = Field(min_length=1)
    quote: str = Field(min_length=1)


class MatchVerdict(Contract):
    """Whether two markets settle identically, decided for one specific pair of rule versions."""

    kalshi_external_id: str = Field(min_length=1)
    polymarket_external_id: str = Field(min_length=1)
    kalshi_rule_hash: str
    polymarket_rule_hash: str
    verdict: Verdict
    reason_codes: tuple[str, ...] = ()
    evidence: tuple[Citation, ...] = ()
    counterexample: str | None = None
    unresolved_fields: tuple[str, ...] = ()
    source: VerdictSource
    decided_by: str = Field(min_length=1)  # the reviewer for MANUAL, the flow for AGENT
    model: str | None = None  # model version for AGENT verdicts; always None for MANUAL
    policy_version: str = Field(min_length=1)
    decided_at: UtcDatetime
    notes: str | None = None

    @model_validator(mode="after")
    def _source_is_coherent(self) -> MatchVerdict:
        if self.source is VerdictSource.MANUAL and self.model is not None:
            raise ValueError("a MANUAL verdict must not name a model")
        if self.source is VerdictSource.AGENT and not self.model:
            raise ValueError("an AGENT verdict must name the model version that produced it")
        hashes = {Venue.KALSHI: self.kalshi_rule_hash, Venue.POLYMARKET: self.polymarket_rule_hash}
        for citation in self.evidence:
            if citation.rule_hash != hashes[citation.venue]:
                raise ValueError(
                    f"citation {citation.locator!r} quotes a {citation.venue} rule version "
                    "other than the one this verdict is about"
                )
        return self


def citation_problems(verdict: MatchVerdict, *, kalshi_rules: MarketRules, polymarket_rules: MarketRules) -> list[str]:
    """Check a verdict against the rule versions it claims to be about.

    Returns one message per problem; an empty list means the verdict targets exactly these two
    versions and every citation is a verbatim quote from the version it names.
    """
    problems: list[str] = []
    rules = {Venue.KALSHI: kalshi_rules, Venue.POLYMARKET: polymarket_rules}
    if verdict.kalshi_rule_hash != kalshi_rules.rule_hash:
        problems.append("verdict targets a different Kalshi rule version")
    if verdict.polymarket_rule_hash != polymarket_rules.rule_hash:
        problems.append("verdict targets a different Polymarket rule version")
    for citation in verdict.evidence:
        if citation.quote not in rules[citation.venue].raw_rules:
            problems.append(f"citation {citation.locator!r} is not a verbatim quote of the {citation.venue} rules")
    return problems


# --------------------------------------------------------------------------------------------
# Pricing inputs
# --------------------------------------------------------------------------------------------


class EvaluationConfig(Contract):
    """Everything besides books and verdict that determines an evaluation. Stored with the run.

    ``sizing`` chooses the position:
      ``TARGET``      buy ``target_qty`` (or as much of it as both books can fill);
      ``PROFIT_MAX``  buy as long as one more unit still earns more than it costs, up to
                      ``target_qty`` as a cap - the theoretical profit of the opportunity.
    """

    method: str = Field(default="FULL_PIPELINE", min_length=1)
    sizing: Literal["TARGET", "PROFIT_MAX"] = "TARGET"
    target_qty: Dec = Field(gt=0)
    payout_per_pair: Dec = Field(default=Decimal("1"), gt=0)
    # Per-venue fees. A venue missing here falls back to the market's own schedule; if that is
    # unknown too, the evaluation is recorded as insufficient data.
    fee_schedules: dict[Venue, FeeSchedule] = Field(default_factory=dict)
    max_book_age_seconds: int | None = Field(default=None, gt=0)  # older books count as stale
    max_venue_skew_seconds: int | None = Field(default=None, gt=0)  # the two books must be this close in time
    assumptions: tuple[str, ...] = ()


# --------------------------------------------------------------------------------------------
# EvaluationResult
# --------------------------------------------------------------------------------------------


class LevelFill(Contract):
    """What an evaluation takes from one ask level."""

    level: int = Field(ge=1)  # 1 is the best ask
    price: Dec
    available: Dec  # size resting at this level in the snapshot
    qty: Dec  # size this evaluation takes from it
    cost: Dec  # qty * price
    fee: Dec


class LegDetail(Contract):
    venue: Venue
    outcome: Outcome
    book_snapshot_id: UUID | None = None
    best_ask: Dec | None = None
    ask_depth: Dec | None = None  # total size on the ask side of the snapshot
    min_size: Dec | None = None
    fee_schedule: FeeSchedule | None = None  # set once the evaluation gets as far as charging fees
    fills: tuple[LevelFill, ...] = ()
    qty: Dec | None = None
    cost: Dec | None = None
    fee_rounding: Dec | None = None  # what the venue adds to land the order on its balance grid
    fee: Dec | None = None  # every fill's fee plus fee_rounding


class StageResult(Contract):
    stage: Stage
    outcome: StageOutcome
    note: str | None = None


class EvaluationDetails(Contract):
    """The full working behind an EvaluationResult."""

    payout_per_pair: Dec
    sizing: str = "TARGET"
    target_qty: Dec  # the target in TARGET sizing, the cap in PROFIT_MAX sizing
    max_feasible_qty: Dec | None = None  # the most both ask sides can fill
    position_qty: Dec | None = None
    kalshi_leg: LegDetail
    polymarket_leg: LegDetail
    gross_payout: Dec | None = None  # position_qty * payout_per_pair
    total_cost: Dec | None = None
    total_fees: Dec | None = None
    net_profit: Dec | None = None
    stages: tuple[StageResult, ...]
    # The assumptions live in the run's config, which every evaluation of the run shares. Rows
    # written before that carried their own copy; the field stays so they still read back.
    assumptions: tuple[str, ...] = ()


class EvaluationResult(Contract):
    """The outcome of pricing one direction of one pair on one set of snapshots.

    Amounts are ``None`` when the evaluation stopped before the stage that computes them.
    """

    direction: Direction
    method: str
    status: EvaluationStatus
    reason_codes: tuple[ReasonCode, ...] = ()
    kalshi_book_snapshot_id: UUID | None = None
    polymarket_book_snapshot_id: UUID | None = None
    gross_spread: Dec | None = None  # payout - best ask - best ask, top of book
    target_qty: Dec
    position_qty: Dec | None = None
    kalshi_cost: Dec | None = None
    polymarket_cost: Dec | None = None
    kalshi_fee: Dec | None = None
    polymarket_fee: Dec | None = None
    total_fees: Dec | None = None
    net_profit: Dec | None = None
    details: EvaluationDetails

    @property
    def verdict_consulted(self) -> bool:
        """True when the evaluation got far enough to read the match verdict."""
        return any(
            stage.stage is Stage.MATCH_VERDICT and stage.outcome is not StageOutcome.NOT_REACHED
            for stage in self.details.stages
        )
