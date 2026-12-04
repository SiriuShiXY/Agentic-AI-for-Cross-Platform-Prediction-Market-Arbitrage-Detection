"""Rows to contracts. Every read of stored data goes back through contract validation."""

from __future__ import annotations

from datetime import datetime

from arbscan.contracts import (
    EvaluationResult,
    MarketRules,
    MatchVerdict,
    NormalizedMarket,
    OrderBookSnapshot,
)
from arbscan.db.models import BookSnapshotRow, EvaluationRow, MarketRow, MarketRuleVersionRow, MatchVerdictRow


def rules_contract(row: MarketRuleVersionRow) -> MarketRules:
    return MarketRules(
        rule_hash=row.rule_hash,
        captured_at=row.captured_at,
        raw_rules=row.raw_rules,
        resolution_source=row.resolution_source,
        source_links=row.source_links,
        data_origin=row.data_origin,
        raw_payload=row.raw_payload,
    )


def market_contract(market: MarketRow, rules: MarketRuleVersionRow) -> NormalizedMarket:
    return NormalizedMarket(
        venue=market.venue,
        external_id=market.external_id,
        title=market.title,
        status=market.status,
        close_at=market.close_at,
        observation_at=market.observation_at,
        expected_payout_at=market.expected_payout_at,
        outcome_tokens=market.outcome_tokens,
        event_ref=market.event_ref,
        event_title=market.event_title,
        outcome_label=market.outcome_label,
        quote_currency=market.quote_currency,
        payout_per_contract=market.payout_per_contract,
        fee_schedule=market.fee_schedule,
        data_origin=market.data_origin,
        rules=rules_contract(rules),
        raw_payload=market.raw_payload,
    )


def book_contract(row: BookSnapshotRow, observed_at: datetime | None = None) -> OrderBookSnapshot:
    """A stored book as a contract.

    ``observed_at`` is when a particular run read this book. An unchanged book is stored once and
    seen by many rounds, so for pricing a round the time that counts is that round's own reading.
    """
    return OrderBookSnapshot(
        snapshot_id=row.id,
        venue=row.market.venue,
        market_external_id=row.market.external_id,
        outcome=row.outcome,
        source_ts=row.source_ts,
        captured_at=observed_at or row.captured_at,
        bids=row.bids,
        asks=row.asks,
        tick_size=row.tick_size,
        min_size=row.min_size,
        quote_currency=row.quote_currency,
        data_origin=row.data_origin,
        raw_payload=row.raw_payload,
    )


def verdict_contract(row: MatchVerdictRow) -> MatchVerdict:
    return MatchVerdict(
        kalshi_external_id=row.pair.kalshi_market.external_id,
        polymarket_external_id=row.pair.polymarket_market.external_id,
        kalshi_rule_hash=row.kalshi_rule_version.rule_hash,
        polymarket_rule_hash=row.polymarket_rule_version.rule_hash,
        verdict=row.verdict,
        reason_codes=row.reasons,
        evidence=row.evidence,
        counterexample=row.counterexample,
        unresolved_fields=row.unresolved_fields,
        source=row.source,
        decided_by=row.decided_by,
        model=row.model,
        policy_version=row.policy_version,
        decided_at=row.decided_at,
        notes=row.notes,
    )


def evaluation_contract(row: EvaluationRow) -> EvaluationResult:
    return EvaluationResult(
        direction=row.direction,
        method=row.method,
        status=row.status,
        reason_codes=row.reason_codes,
        kalshi_book_snapshot_id=row.kalshi_book_snapshot_id,
        polymarket_book_snapshot_id=row.polymarket_book_snapshot_id,
        gross_spread=row.gross_spread,
        target_qty=row.target_qty,
        position_qty=row.position_qty,
        kalshi_cost=row.kalshi_cost,
        polymarket_cost=row.polymarket_cost,
        kalshi_fee=row.kalshi_fee,
        polymarket_fee=row.polymarket_fee,
        total_fees=row.total_fees,
        net_profit=row.net_profit,
        details=row.details,
    )
