"""Deterministic row identifiers.

A row's UUID is derived from its natural key, so importing the same frozen sample into two
databases gives the same ids on both. That keeps evaluation ids, page URLs and exported results
comparable between teammates' machines. Run ids and snapshot ids are not derived here: they are
assigned when a round is captured and travel with the frozen sample.
"""

from __future__ import annotations

from uuid import NAMESPACE_DNS, UUID, uuid5

_NAMESPACE = uuid5(NAMESPACE_DNS, "arbscan")


def _derive(kind: str, *parts: object) -> UUID:
    return uuid5(_NAMESPACE, "/".join([kind, *(str(part) for part in parts)]))


def market_id(venue: str, external_id: str) -> UUID:
    return _derive("market", venue, external_id)


def rule_version_id(market: UUID, rule_hash: str) -> UUID:
    return _derive("rule-version", market, rule_hash)


def pair_id(kalshi_market: UUID, polymarket_market: UUID) -> UUID:
    return _derive("pair", kalshi_market, polymarket_market)


def verdict_id(pair: UUID, kalshi_rule_version: UUID, polymarket_rule_version: UUID, policy_version: str, model: str | None) -> UUID:
    """One id per verdict cache key: pair, both rule versions, policy version and model."""
    return _derive("verdict", pair, kalshi_rule_version, polymarket_rule_version, policy_version, model or "manual")


def evaluation_id(run: UUID, pair: UUID, direction: str, method: str) -> UUID:
    return _derive("evaluation", run, pair, direction, method)


def history_episode_id(pair: UUID, direction: str, started_at: object) -> UUID:
    """Stable across refreshes: an estimated episode is identified by where and when it began."""
    return _derive("history-episode", pair, direction, started_at)


def topic_contract_id(topic: str, venue: str, external_id: str) -> UUID:
    return _derive("topic-contract", topic, venue, external_id)
