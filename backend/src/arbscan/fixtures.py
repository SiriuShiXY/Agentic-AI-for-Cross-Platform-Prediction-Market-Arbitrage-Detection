"""Frozen samples: the file format and the import into PostgreSQL.

A fixture is one captured round, frozen: the two markets of a pair with the rule text in force,
the match verdict on record for those rule versions, the round's order-book snapshots, the config
to price it with, and the results it is expected to produce. It is written in the shared
contracts, so a hand-built synthetic sample and a round exported from live capture look the same -
only ``data_origin`` differs, and the loader refuses a file that mixes the two.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from pathlib import Path
from uuid import UUID

from pydantic import Field, model_validator
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from arbscan import ids
from arbscan.contracts import (
    Contract,
    DataOrigin,
    Dec,
    Direction,
    EvaluationConfig,
    EvaluationResult,
    EvaluationStatus,
    MatchVerdict,
    NormalizedMarket,
    OrderBookSnapshot,
    Outcome,
    RunMode,
    RunStatus,
    UtcDatetime,
    Venue,
    citation_problems,
)
from arbscan.db.models import (
    BookSnapshotRow,
    CandidatePairRow,
    MarketRow,
    MarketRuleVersionRow,
    MatchVerdictRow,
    RunSnapshotRow,
    ScanRunRow,
)
from arbscan.store import book_content_hash
from arbscan.pricing import evaluate_pair


class FixtureRun(Contract):
    run_id: UUID
    mode: RunMode
    as_of: UtcDatetime


class FixturePair(Contract):
    kalshi_external_id: str = Field(min_length=1)
    polymarket_external_id: str = Field(min_length=1)
    source: str = Field(min_length=1)  # how the pair was proposed, e.g. "MANUAL"
    note: str | None = None


class ExpectedEvaluation(Contract):
    """Acceptance values for one direction. A field left out is expected to be empty."""

    status: EvaluationStatus
    gross_spread: Dec | None = None
    position_qty: Dec | None = None
    kalshi_cost: Dec | None = None
    polymarket_cost: Dec | None = None
    total_fees: Dec | None = None
    net_profit: Dec | None = None


EXPECTED_AMOUNTS = ("gross_spread", "position_qty", "kalshi_cost", "polymarket_cost", "total_fees", "net_profit")


def expectation_mismatches(expected: ExpectedEvaluation, actual: object) -> list[str]:
    """Compare ``actual`` (anything with the expected attributes) to the acceptance values."""
    problems = []
    if str(getattr(actual, "status")) != expected.status.value:
        problems.append(f"status: expected {expected.status.value}, got {getattr(actual, 'status')}")
    for name in EXPECTED_AMOUNTS:
        want, got = getattr(expected, name), getattr(actual, name)
        if want != got:
            problems.append(f"{name}: expected {want}, got {got}")
    return problems


class Fixture(Contract):
    fixture_id: str = Field(min_length=1)
    data_origin: DataOrigin
    description: str
    run: FixtureRun
    evaluation_config: EvaluationConfig
    markets: tuple[NormalizedMarket, ...]
    pair: FixturePair
    verdict: MatchVerdict | None = None
    book_snapshots: tuple[OrderBookSnapshot, ...]
    expected: dict[Direction, ExpectedEvaluation] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _is_self_consistent(self) -> Fixture:
        by_key = {(market.venue, market.external_id): market for market in self.markets}
        if len(by_key) != len(self.markets):
            raise ValueError("the same market appears twice")
        for venue, external_id in ((Venue.KALSHI, self.pair.kalshi_external_id), (Venue.POLYMARKET, self.pair.polymarket_external_id)):
            if (venue, external_id) not in by_key:
                raise ValueError(f"pair refers to {venue} market {external_id!r}, which is not in the fixture")

        seen: set[tuple[Venue, str, Outcome]] = set()
        snapshot_ids: set[UUID] = set()
        for snapshot in self.book_snapshots:
            market = by_key.get((snapshot.venue, snapshot.market_external_id))
            if market is None:
                raise ValueError(f"snapshot {snapshot.snapshot_id} is for a market that is not in the fixture")
            key = (snapshot.venue, snapshot.market_external_id, snapshot.outcome)
            if key in seen or snapshot.snapshot_id in snapshot_ids:
                raise ValueError(f"more than one snapshot for {snapshot.venue} {snapshot.market_external_id} {snapshot.outcome}")
            seen.add(key)
            snapshot_ids.add(snapshot.snapshot_id)
            if snapshot.quote_currency != market.quote_currency:
                raise ValueError(f"snapshot {snapshot.snapshot_id} is quoted in {snapshot.quote_currency}, its market in {market.quote_currency}")
            if snapshot.captured_at > self.run.as_of:
                raise ValueError(f"snapshot {snapshot.snapshot_id} was captured after the run's as_of")

        origins = {market.data_origin for market in self.markets}
        origins |= {market.rules.data_origin for market in self.markets}
        origins |= {snapshot.data_origin for snapshot in self.book_snapshots}
        if origins - {self.data_origin}:
            raise ValueError(f"fixture is {self.data_origin} but contains {sorted(origins - {self.data_origin})} records")

        for market in self.markets:
            if market.rules.captured_at > self.run.as_of:
                raise ValueError(f"rules of {market.external_id!r} were captured after the run's as_of")

        if self.verdict is not None:
            if (self.verdict.kalshi_external_id, self.verdict.polymarket_external_id) != (self.pair.kalshi_external_id, self.pair.polymarket_external_id):
                raise ValueError("verdict is about a different pair")
            problems = citation_problems(
                self.verdict,
                kalshi_rules=self.market(Venue.KALSHI).rules,
                polymarket_rules=self.market(Venue.POLYMARKET).rules,
            )
            if problems:
                raise ValueError("; ".join(problems))
        return self

    def market(self, venue: Venue) -> NormalizedMarket:
        """The pair's market on ``venue``."""
        external_id = self.pair.kalshi_external_id if venue is Venue.KALSHI else self.pair.polymarket_external_id
        return next(m for m in self.markets if m.venue is venue and m.external_id == external_id)

    def books(self) -> dict[tuple[Venue, Outcome], OrderBookSnapshot]:
        """The pair's snapshots, keyed the way the pricing module takes them."""
        wanted = {(venue, self.market(venue).external_id) for venue in Venue}
        return {
            (snapshot.venue, snapshot.outcome): snapshot
            for snapshot in self.book_snapshots
            if (snapshot.venue, snapshot.market_external_id) in wanted
        }

    def evaluate(self) -> list[EvaluationResult]:
        """Price the fixture in memory - the same calculation the stored run goes through."""
        return evaluate_pair(books=self.books(), verdict=self.verdict, config=self.evaluation_config)


@dataclass(frozen=True)
class LoadedFixture:
    fixture: Fixture
    sha256: str

    @property
    def input_revision(self) -> str:
        return f"{self.fixture.fixture_id}@sha256:{self.sha256}"


def load_fixture(path: Path) -> LoadedFixture:
    raw = Path(path).read_bytes()
    return LoadedFixture(fixture=Fixture.model_validate_json(raw), sha256=hashlib.sha256(raw).hexdigest())


# --------------------------------------------------------------------------------------------
# Import
# --------------------------------------------------------------------------------------------


@dataclass
class SeedReport:
    fixture_id: str
    data_origin: str
    run_id: UUID
    input_revision: str
    inserted: dict[str, int] = field(default_factory=dict)  # table -> rows this import added


def seed_fixture(session: Session, path: Path) -> SeedReport:
    """Import a fixture. Safe to repeat: rows that are already there are left untouched.

    The scan run is stored as PENDING; ``evaluator.evaluate_runs`` prices it.
    """
    loaded = load_fixture(path)
    fixture = loaded.fixture
    report = SeedReport(
        fixture_id=fixture.fixture_id,
        data_origin=fixture.data_origin.value,
        run_id=fixture.run.run_id,
        input_revision=loaded.input_revision,
    )

    def add(row_type: type, values: dict, returning: object = None, **conflict: object) -> None:
        # RETURNING yields a row only when the insert happened, which is how additions are counted.
        column = returning if returning is not None else row_type.id
        statement = insert(row_type).values(**values).on_conflict_do_nothing(**conflict).returning(column)
        added = len(session.execute(statement).all())
        table = row_type.__tablename__
        report.inserted[table] = report.inserted.get(table, 0) + added

    market_ids: dict[tuple[Venue, str], UUID] = {}
    rule_version_ids: dict[tuple[Venue, str], UUID] = {}
    for market in fixture.markets:
        key = (market.venue, market.external_id)
        add(
            MarketRow,
            dict(
                id=ids.market_id(market.venue.value, market.external_id),
                venue=market.venue.value,
                external_id=market.external_id,
                title=market.title,
                status=market.status.value,
                close_at=market.close_at,
                observation_at=market.observation_at,
                expected_payout_at=market.expected_payout_at,
                outcome_tokens={outcome.value: token for outcome, token in market.outcome_tokens.items()},
                event_ref=market.event_ref,
                event_title=market.event_title,
                outcome_label=market.outcome_label,
                quote_currency=market.quote_currency,
                payout_per_contract=market.payout_per_contract,
                fee_schedule=market.fee_schedule.model_dump(mode="json") if market.fee_schedule is not None else None,
                data_origin=market.data_origin.value,
                raw_payload=market.raw_payload,
            ),
            index_elements=["venue", "external_id"],
        )
        market_ids[key] = session.scalars(
            select(MarketRow.id).where(MarketRow.venue == market.venue.value, MarketRow.external_id == market.external_id)
        ).one()

        rules = market.rules
        add(
            MarketRuleVersionRow,
            dict(
                id=ids.rule_version_id(market_ids[key], rules.rule_hash),
                market_id=market_ids[key],
                rule_hash=rules.rule_hash,
                captured_at=rules.captured_at,
                raw_rules=rules.raw_rules,
                resolution_source=rules.resolution_source,
                source_links=list(rules.source_links),
                data_origin=rules.data_origin.value,
                raw_payload=rules.raw_payload,
            ),
            index_elements=["market_id", "rule_hash"],
        )
        rule_version_ids[key] = session.scalars(
            select(MarketRuleVersionRow.id).where(
                MarketRuleVersionRow.market_id == market_ids[key], MarketRuleVersionRow.rule_hash == rules.rule_hash
            )
        ).one()

    kalshi_key = (Venue.KALSHI, fixture.pair.kalshi_external_id)
    polymarket_key = (Venue.POLYMARKET, fixture.pair.polymarket_external_id)
    add(
        CandidatePairRow,
        dict(
            id=ids.pair_id(market_ids[kalshi_key], market_ids[polymarket_key]),
            kalshi_market_id=market_ids[kalshi_key],
            polymarket_market_id=market_ids[polymarket_key],
            source=fixture.pair.source,
            note=fixture.pair.note,
        ),
        index_elements=["kalshi_market_id", "polymarket_market_id"],
    )
    pair_id = session.scalars(
        select(CandidatePairRow.id).where(
            CandidatePairRow.kalshi_market_id == market_ids[kalshi_key],
            CandidatePairRow.polymarket_market_id == market_ids[polymarket_key],
        )
    ).one()

    verdict = fixture.verdict
    if verdict is not None:
        add(
            MatchVerdictRow,
            dict(
                id=ids.verdict_id(pair_id, rule_version_ids[kalshi_key], rule_version_ids[polymarket_key], verdict.policy_version, verdict.model),
                pair_id=pair_id,
                kalshi_rule_version_id=rule_version_ids[kalshi_key],
                polymarket_rule_version_id=rule_version_ids[polymarket_key],
                verdict=verdict.verdict.value,
                reasons=list(verdict.reason_codes),
                evidence=[citation.model_dump(mode="json") for citation in verdict.evidence],
                counterexample=verdict.counterexample,
                unresolved_fields=list(verdict.unresolved_fields),
                source=verdict.source.value,
                decided_by=verdict.decided_by,
                model=verdict.model,
                policy_version=verdict.policy_version,
                decided_at=verdict.decided_at,
                notes=verdict.notes,
            ),
            index_elements=["id"],
        )

    existing_run = session.get(ScanRunRow, fixture.run.run_id)
    if existing_run is not None and existing_run.input_revision != loaded.input_revision:
        raise RuntimeError(
            f"run {fixture.run.run_id} is already stored for {existing_run.input_revision}, but the fixture file is now "
            f"{loaded.input_revision}. A frozen sample must not change under a stored run: reset the database "
            "(make demo) or give the edited sample a new run_id."
        )
    add(
        ScanRunRow,
        dict(
            id=fixture.run.run_id,
            mode=fixture.run.mode.value,
            as_of=fixture.run.as_of,
            status=RunStatus.PENDING.value,
            input_revision=loaded.input_revision,
            config={
                "evaluation": fixture.evaluation_config.model_dump(mode="json"),
                "fixture": {"fixture_id": fixture.fixture_id, "sha256": loaded.sha256, "description": fixture.description},
                "input_snapshot_ids": [str(snapshot.snapshot_id) for snapshot in fixture.book_snapshots],
            },
            data_origin=fixture.data_origin.value,
        ),
        index_elements=["id"],
    )

    for snapshot in fixture.book_snapshots:
        add(
            BookSnapshotRow,
            dict(
                id=snapshot.snapshot_id,
                run_id=fixture.run.run_id,
                market_id=market_ids[(snapshot.venue, snapshot.market_external_id)],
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
                content_hash=book_content_hash(snapshot),
            ),
            index_elements=["id"],
        )
        # The run's input list: it priced exactly these snapshots.
        add(
            RunSnapshotRow,
            dict(run_id=fixture.run.run_id, snapshot_id=snapshot.snapshot_id, observed_at=snapshot.captured_at),
            returning=RunSnapshotRow.snapshot_id,
            index_elements=["run_id", "snapshot_id"],
        )

    return report
