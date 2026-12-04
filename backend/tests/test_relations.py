"""The relation reasoner: claims, the cases they are compared over, the relations derived, basket pricing."""

from __future__ import annotations

from datetime import date
from decimal import Decimal

import pytest
from pydantic import ValidationError

from arbscan.contracts import FeeSchedule, PriceLevel
from arbscan.relations import basket
from arbscan.relations.claims import (
    AllOf,
    Category,
    Deadline,
    Decision,
    FedChange,
    FedCount,
    FedDissents,
    FedLevel,
    FedSequence,
    FedTouch,
    Numeric,
    OtherBucket,
    Range,
    Unmodelled,
    claim_json,
    describe,
    parse_claim,
)
from arbscan.relations.derive import Contract, RelationType, Shape, Strength, derive, reduce_subsets
from arbscan.relations.world import FedWorld, Frame, RateMove, Unknowable, reachable, timeline

K, P = "KALSHI", "POLYMARKET"


def world(as_of: date = date(2026, 5, 14), level: int = 375) -> FedWorld:
    """The Fed as it stood in mid-May 2026: three cuts in late 2025, nothing since, upper bound 3.75%."""
    history = (RateMove(date(2025, 9, 17), -25), RateMove(date(2025, 10, 29), -25), RateMove(date(2025, 12, 10), -25))
    return FedWorld(as_of=as_of, level_bps=level, history=history, history_from=date(2025, 1, 1))


def change(venue: str, ident: str, event: str, bps: Range, meeting: str = "2026-06") -> Contract:
    return Contract(venue, ident, FedChange(meeting=meeting, bps=bps), event, label=ident)


def kalshi_june() -> list[Contract]:
    return [
        change(K, "C26", "K-JUN", Range.below(-25)),
        change(K, "C25", "K-JUN", Range.exactly(-25)),
        change(K, "H0", "K-JUN", Range.exactly(0)),
        change(K, "H25", "K-JUN", Range.exactly(25)),
        change(K, "H26", "K-JUN", Range.above(25)),
    ]


def polymarket_june() -> list[Contract]:
    return [
        change(P, "dec50", "P-JUN", Range.at_most(-50)),
        change(P, "dec25", "P-JUN", Range.exactly(-25)),
        change(P, "none", "P-JUN", Range.exactly(0)),
        change(P, "inc25", "P-JUN", Range.exactly(25)),
        change(P, "inc50", "P-JUN", Range.at_least(50)),
    ]


def level(ident: str, percent: str, meeting: str = "2026-06") -> Contract:
    return Contract(K, ident, FedLevel(after_meeting=meeting, percent=Range.above(percent)), f"K-LEVEL-{meeting}", label=ident)


def found(contracts: list[Contract], as_of: date = date(2026, 5, 14)) -> dict[tuple[str, ...], object]:
    relations = derive(Frame(world(as_of)), contracts).relations
    return {(relation.shape.value, *(member.id for member in relation.members)): relation for relation in relations}


# --------------------------------------------------------------------------------------------
# Claims
# --------------------------------------------------------------------------------------------


def test_range_bounds_are_exact() -> None:
    assert Range.above("3.50").contains(Decimal("3.75")) and not Range.above("3.50").contains(Decimal("3.50"))
    assert Range.at_most(-50).contains(-75) and not Range.at_most(-50).contains(-25)
    assert str(Range.exactly(25)) == "= 25"
    with pytest.raises(ValidationError):
        Range(min=Decimal(2), max=Decimal(1))
    with pytest.raises(ValidationError):
        Range(min=Decimal(1), max=Decimal(1), max_inclusive=False)


def test_claims_round_trip_through_json() -> None:
    claims = [
        FedChange(meeting="2026-06", bps=Range.below(-25)),
        FedLevel(after_meeting="2026-12", percent=Range.exactly("3.75")),
        FedCount(what="cuts", unit="steps_25bp", start=date(2026, 1, 1), end=date(2026, 12, 31), count=Range.at_least(12)),
        FedTouch(direction="at_or_below", percent=Decimal("3.50"), start=date(2025, 11, 18), end=date(2026, 12, 31)),
        FedSequence(decisions=(Decision(meeting="2026-06", move="hold"), Decision(meeting="2026-07", move="cut"))),
        AllOf(parts=(FedChange(meeting="2026-06", bps=Range.exactly(0)), FedDissents(meeting="2026-06", count=Range.exactly(0)))),
        Numeric(variable="score", values=Range.at_least(75), integer=True),
        Category(variable="winner", values=("  Brad   Lander ",)),
        Deadline(event="powell leaves", by=date(2026, 6, 30)),
        OtherBucket(),
        Unmodelled(reason="pays on a vote"),
    ]
    for claim in claims:
        assert parse_claim(claim_json(claim)) == claim
        assert describe(claim)
    assert Category(variable="winner", values=("  Brad   Lander ",)).values == ("brad lander",)


def test_a_claim_that_names_no_meeting_or_an_empty_period_is_refused() -> None:
    with pytest.raises(ValidationError):
        parse_claim({"kind": "fed_change", "meeting": "June", "bps": {}})
    with pytest.raises(ValidationError):
        parse_claim({"kind": "fed_level", "percent": {"min": 3}})
    with pytest.raises(ValidationError):
        parse_claim({"kind": "fed_count", "what": "cuts", "start": "2026-06-01", "end": "2026-01-01", "count": {"min": 1}})
    with pytest.raises(ValidationError):
        parse_claim({"kind": "fed_change", "meeting": "2026-06", "bps": {}, "surprise": 1})


# --------------------------------------------------------------------------------------------
# The cases
# --------------------------------------------------------------------------------------------


def test_the_timeline_puts_a_stretch_before_every_meeting_and_cuts_it_where_a_period_ends() -> None:
    frame = Frame(world())
    claim = FedCount(what="hikes", start=date(2026, 1, 6), end=date(2026, 6, 30), count=Range.at_least(1))
    frame.register(claim)
    slots = timeline(frame.world, frame.compile(claim).facts)
    assert [(slot.kind, slot.start, slot.end) for slot in slots] == [
        ("gap", date(2026, 5, 14), date(2026, 6, 16)),
        ("meeting", date(2026, 6, 17), date(2026, 6, 17)),
        ("gap", date(2026, 6, 18), date(2026, 6, 30)),
    ]


def test_what_has_settled_is_fixed_and_what_is_unknown_is_refused() -> None:
    frame = Frame(world())
    settled = frame.compile(FedChange(meeting="2025-12", bps=Range.exactly(-25)))
    assert reachable(frame.world, settled.facts) == {(-25,)}
    held = frame.compile(FedChange(meeting="2026-04", bps=Range.exactly(0)))
    assert reachable(frame.world, held.facts) == {(0,)}
    assert reachable(frame.world, frame.compile(FedLevel(on_date=date(2025, 11, 1), percent=Range.exactly(4))).facts) == {(400,)}
    with pytest.raises(Unknowable):
        frame.compile(FedChange(meeting="2024-12", bps=Range.exactly(0)))
    with pytest.raises(Unknowable):
        frame.compile(FedChange(meeting="2026-05", bps=Range.exactly(0)))  # no scheduled meeting that month


def test_counts_start_from_the_moves_already_made() -> None:
    frame = Frame(world())
    since_september = FedCount(what="cuts", start=date(2025, 9, 1), end=date(2026, 6, 17), count=Range.at_least(3))
    since_january = FedCount(what="cuts", start=date(2026, 1, 1), end=date(2026, 6, 17), count=Range.at_least(1))
    for claim in (since_september, since_january):
        frame.register(claim)
    first, second = frame.compile(since_september), frame.compile(since_january)
    table = frame.table([first])
    assert frame.mask(first, table) == table.full  # three cuts are already in: nothing can undo them
    table = frame.table([second])
    assert frame.mask(second, table) not in (0, table.full)


# --------------------------------------------------------------------------------------------
# Relations
# --------------------------------------------------------------------------------------------


def test_the_same_buckets_on_two_venues_are_equivalent_and_each_event_is_a_partition() -> None:
    relations = found(kalshi_june() + polymarket_june())
    for kalshi, polymarket in (("C26", "dec50"), ("C25", "dec25"), ("H0", "none"), ("H25", "inc25"), ("H26", "inc50")):
        relation = relations[("SAME", kalshi, polymarket)]
        assert relation.type is RelationType.EQUIVALENT and relation.strength is Strength.STRICT and relation.cross_venue and not relation.needs_move_cap
        assert [[(leg.id, leg.side) for leg in item.legs] for item in relation.baskets] == [[(kalshi, "YES"), (polymarket, "NO")], [(kalshi, "NO"), (polymarket, "YES")]]
    for event in (("C26", "C25", "H0", "H25", "H26"), ("dec50", "dec25", "none", "inc25", "inc50")):
        partition = relations[("ONE_OF", *event)]
        assert partition.type is RelationType.PARTITION and [item.floor for item in partition.baskets] == [1, 4]
    # Different buckets of the two venues are not reported pair by pair: the partitions already say it.
    assert ("SAME", "C25", "none") not in relations and ("OPPOSITE", "C25", "none") not in relations


def test_a_level_and_a_decision_are_tied_only_while_the_fed_does_not_move_between_meetings() -> None:
    relations = found(kalshi_june() + polymarket_june() + [level("T3.25", "3.25"), level("T3.50", "3.50"), level("T3.75", "3.75"), level("T4.00", "4.00")])
    complement = relations[("OPPOSITE", "C26", "T3.25")]
    assert complement.type is RelationType.COMPLEMENT and complement.strength is Strength.NO_UNSCHEDULED_MOVE
    assert relations[("OPPOSITE", "dec50", "T3.25")].cross_venue
    assert relations[("SAME", "H26", "T4.00")].strength is Strength.NO_UNSCHEDULED_MOVE
    one_of_two = relations[("SAME_AS_SET", "T3.75", "inc25", "inc50")]
    assert one_of_two.strength is Strength.NO_UNSCHEDULED_MOVE and [item.floor for item in one_of_two.baskets] == [1, 2]
    # Thresholds of one meeting are nested whatever happens.
    ladder = relations[("IMPLIES", "T3.75", "T3.50")]
    assert ladder.type is RelationType.SUBSET and ladder.strength is Strength.STRICT and not ladder.needs_move_cap
    assert [(leg.id, leg.side) for leg in ladder.baskets[0].legs] == [("T3.50", "YES"), ("T3.75", "NO")]


def test_settled_history_turns_contracts_with_different_periods_into_complements() -> None:
    contracts = [
        Contract(K, "cut-from-feb", FedCount(what="cuts", start=date(2026, 2, 26), end=date(2026, 12, 31), count=Range.at_least(1)), "K-CUT"),
        Contract(P, "zero-in-2026", FedCount(what="cuts", unit="steps_25bp", start=date(2026, 1, 1), end=date(2026, 12, 31), count=Range.exactly(0)), "P-COUNT"),
        Contract(K, "zero-in-2026-k", FedCount(what="cuts", unit="steps_25bp", start=date(2026, 1, 1), end=date(2026, 12, 31), count=Range.exactly(0)), "K-COUNT"),
    ]
    relations = found(contracts)
    assert relations[("OPPOSITE", "cut-from-feb", "zero-in-2026")].strength is Strength.STRICT
    assert relations[("SAME", "zero-in-2026", "zero-in-2026-k")].type is RelationType.EQUIVALENT
    # Seen from January, a cut before February 26 would have counted for one and not the other.
    early = found(contracts, as_of=date(2026, 1, 2))
    assert ("OPPOSITE", "cut-from-feb", "zero-in-2026") not in early
    assert early[("SAME", "zero-in-2026", "zero-in-2026-k")].strength is Strength.STRICT  # the two counts still read the same number


def test_an_earlier_contract_bounds_a_later_one() -> None:
    by_june = Contract(P, "by-june", FedCount(what="cuts", start=date(2025, 12, 16), end=date(2026, 6, 17), count=Range.at_least(1)), "P-BY")
    by_july = Contract(P, "by-july", FedCount(what="cuts", start=date(2025, 12, 16), end=date(2026, 7, 29), count=Range.at_least(1)), "P-BY")
    relations = found(kalshi_june() + [by_june, by_july])
    horizon = relations[("IMPLIES", "by-june", "by-july")]
    assert horizon.type is RelationType.CROSS_HORIZON and horizon.strength is Strength.STRICT
    assert relations[("IMPLIES", "C25", "by-june")].type is RelationType.SUBSET  # decided the same day
    assert relations[("SAME_AS_SET", "by-june", "C26", "C25")].strength is Strength.NO_UNSCHEDULED_MOVE  # an emergency cut would count for one only


def test_a_sequence_whose_first_meetings_have_settled_reduces_to_the_meeting_that_is_left() -> None:
    hold = Decision(meeting="2026-03", move="hold"), Decision(meeting="2026-04", move="hold")
    contracts = polymarket_june() + [
        Contract(P, "PPP", FedSequence(decisions=(*hold, Decision(meeting="2026-06", move="hold"))), "P-SEQ"),
        Contract(P, "PPC", FedSequence(decisions=(*hold, Decision(meeting="2026-06", move="cut"))), "P-SEQ"),
        Contract(P, "other", OtherBucket(), "P-SEQ"),
    ]
    relations = found(contracts)
    assert relations[("SAME", "none", "PPP")].strength is Strength.STRICT
    assert relations[("ONE_OF", "PPP", "PPC", "other")].type is RelationType.PARTITION
    assert relations[("SAME_AS_SET", "other", "inc25", "inc50")].strength is Strength.STRICT


def test_a_relation_that_rests_on_the_size_of_moves_is_marked() -> None:
    relations = found([level("JUN-above-3.50", "3.50"), level("JUL-above-1.25", "1.25", meeting="2026-07")])
    relation = relations[("IMPLIES", "JUN-above-3.50", "JUL-above-1.25")]
    assert relation.type is RelationType.CROSS_HORIZON and relation.needs_move_cap  # a 250 bp cut in July would break it


def test_what_cannot_be_modelled_takes_part_in_nothing() -> None:
    result = derive(Frame(world()), kalshi_june() + [Contract(K, "vote", Unmodelled(reason="one member's vote"), "K-VOTE"), Contract(K, "old", FedChange(meeting="2024-12", bps=Range.exactly(0)), "K-OLD")])
    assert sorted(skipped.contract.id for skipped in result.skipped) == ["old", "vote"]
    assert all("vote" not in {member.id for member in relation.members} for relation in result.relations)


def test_whole_number_scores_make_above_74_and_75_or_higher_the_same() -> None:
    def score(venue: str, ident: str, values: Range, integer: bool = True) -> Contract:
        return Contract(venue, ident, Numeric(variable="tomatometer", values=values, integer=integer), f"{venue}-RT")

    relations = {(r.shape.value, *(m.id for m in r.members)): r for r in derive(Frame(None), [score(K, "above74", Range.above(74)), score(P, "75plus", Range.at_least(75)), score(P, "60to74", Range(min=Decimal(60), max=Decimal(74))), score(P, "under60", Range.below(60))]).relations}
    assert relations[("SAME", "above74", "75plus")].type is RelationType.EQUIVALENT
    assert relations[("ONE_OF", "75plus", "60to74", "under60")].type is RelationType.PARTITION
    continuous = {(r.shape.value, *(m.id for m in r.members)) for r in derive(Frame(None), [score(K, "above74", Range.above(74), False), score(P, "75plus", Range.at_least(75), False)]).relations}
    assert ("SAME", "above74", "75plus") not in continuous and ("IMPLIES", "75plus", "above74") in continuous


def test_opposite_sides_of_one_proposition_are_complements_and_deadlines_are_nested() -> None:
    on_time = Contract(K, "on-time", Category(variable="robotaxi revealed on time", values=("yes",)), "K")
    delayed = Contract(P, "delayed", Category(variable="robotaxi revealed on time", values=("no",)), "P")
    by_may = Contract(P, "may", Deadline(event="powell out", by=date(2026, 5, 31)), "P-OUT")
    by_june = Contract(P, "june", Deadline(event="powell out", by=date(2026, 6, 30)), "P-OUT")
    relations = {(r.shape.value, *(m.id for m in r.members)) for r in derive(Frame(None), [on_time, delayed, by_may, by_june]).relations}
    assert ("OPPOSITE", "on-time", "delayed") in relations and ("IMPLIES", "may", "june") in relations


def test_reduce_subsets_keeps_neighbouring_rungs_only() -> None:
    relations = derive(Frame(world()), [level("T3.25", "3.25"), level("T3.50", "3.50"), level("T3.75", "3.75"), level("T4.00", "4.00")]).relations
    kept = {(relation.members[0].id, relation.members[1].id) for relation in reduce_subsets(relations) if relation.shape is Shape.IMPLIES}
    assert kept == {("T4.00", "T3.75"), ("T3.75", "T3.50"), ("T3.50", "T3.25")}


# --------------------------------------------------------------------------------------------
# Baskets
# --------------------------------------------------------------------------------------------

NO_FEES = FeeSchedule(model="PER_CONTRACT", rate="0", version="none")
KALSHI_FEES = FeeSchedule(model="QUADRATIC", rate="0.07", fill_fee_places=6, fill_fee_rounding="UP", order_charge_step="0.0001", version="kalshi")


def asks(*levels: tuple[str, str]) -> list[PriceLevel]:
    return [PriceLevel(price=price, size=size) for price, size in levels]


def test_a_basket_is_bought_while_one_more_unit_still_pays_for_itself() -> None:
    legs = [
        basket.LegBook(asks(("0.44", "60"), ("0.47", "40"), ("0.60", "500")), NO_FEES, Decimal("0.01")),
        basket.LegBook(asks(("0.50", "100"), ("0.55", "900")), NO_FEES, Decimal(5)),
    ]
    quote = basket.quote(legs, Decimal(1))
    assert quote is not None and quote.qty == Decimal(100)  # 0.47 + 0.50 still pays, 0.60 + 0.55 does not
    assert quote.cost == Decimal("95.20") and quote.net == Decimal("4.80") and quote.first_unit_cost == Decimal("0.94")


def test_fees_can_turn_a_gap_into_nothing_and_three_legs_are_priced_like_two() -> None:
    thin = [basket.LegBook(asks(("0.50", "100")), KALSHI_FEES, Decimal("0.01")), basket.LegBook(asks(("0.495", "100")), NO_FEES, Decimal(5))]
    assert basket.quote(thin, Decimal(1)) is None  # 0.5 cents of gap, 1.75 cents of fee
    three = [basket.LegBook(asks(("0.30", "10")), NO_FEES, Decimal(5)), basket.LegBook(asks(("0.30", "25")), NO_FEES, Decimal(5)), basket.LegBook(asks(("0.35", "7"), ("0.50", "50")), NO_FEES, Decimal(5))]
    quote = basket.quote(three, Decimal(1))
    assert quote is not None and quote.qty == Decimal(7) and quote.net == Decimal("0.35")
    assert basket.quote(three, Decimal(1), cap=Decimal(5)).qty == Decimal(5)


def test_a_basket_below_a_venues_minimum_order_is_not_an_opportunity() -> None:
    legs = [basket.LegBook(asks(("0.40", "3")), NO_FEES, Decimal("0.01")), basket.LegBook(asks(("0.40", "500")), NO_FEES, Decimal(5))]
    assert basket.quote(legs, Decimal(1)) is None
    assert basket.quote([basket.LegBook([], NO_FEES, Decimal(1))], Decimal(1)) is None


# --------------------------------------------------------------------------------------------
# What the Seeker asks a model, and how the answer is read
# --------------------------------------------------------------------------------------------


def test_a_models_claims_are_validated_and_its_quotes_looked_up() -> None:
    from arbscan.agents.seeker_prompt import ContractText, claims_request, read_claims, read_json

    contracts = [
        ContractText(venue=K, id="A", title="Will the Fed cut by more than 25bps in June 2026?", rules="If the Federal Reserve does a Cut of   25bps on June 17, 2026, then the market resolves to Yes."),
        ContractText(venue=K, id="B", title="Will the Fed hold in June 2026?", rules="If the Federal Reserve does a Hike of 0bps on June 17, 2026, then the market resolves to Yes."),
        ContractText(venue=K, id="C", title="Something else", rules="Unclear."),
    ]
    request = claims_request(contracts, context="One event.", meetings=[date(2026, 6, 17)])
    assert request.ids == ("A", "B", "C") and 'id="A"' in request.user and "2026-06-17" in request.user
    assert request.key == claims_request(contracts, context="One event.", meetings=[date(2026, 6, 17)]).key
    answer = read_json(
        '```json\n{"contracts": ['
        '{"id": "A", "claim": {"kind": "fed_change", "meeting": "2026-06", "bps": {"max": -25, "max_inclusive": false}}, "quote": "Cut of   25bps on June 17, 2026", "note": "the > sign is missing from the rules"},'
        '{"id": "B", "claim": {"kind": "fed_change", "meeting": "June 2026", "bps": {"min": 0, "max": 0}}, "quote": "not in the text"}'
        "]}\n```"
    )
    first, second, third = read_claims(answer, contracts)
    assert first.claim == FedChange(meeting="2026-06", bps=Range.below(-25)) and first.quote_found is True and first.problem is None
    assert isinstance(second.claim, Unmodelled) and "claim forms" in second.problem  # a malformed claim is dropped, not repaired
    assert isinstance(third.claim, Unmodelled) and third.problem == "missing from the answer"


def test_a_rule_comparison_is_only_as_good_as_its_worst_difference() -> None:
    from arbscan.agents.seeker_prompt import ContractText, read_rules

    contracts = [ContractText(venue=K, id="A", title="A", rules="Emergency rate cuts will qualify."), ContractText(venue=P, id="B", title="B", rules="Only the scheduled meeting counts.")]
    answer = {
        "verdict": "RULES_MATCH",  # the model's own verdict is not taken at its word
        "summary": "Close.",
        "differences": [{"aspect": "unscheduled moves", "case": "an emergency cut before the meeting", "severity": "BREAKS", "quotes": [{"id": "A", "text": "Emergency rate cuts will qualify."}, {"id": "B", "text": "Emergency cuts never count."}]}],
        "claims_misread": [],
    }
    comparison = read_rules(answer, contracts)
    assert comparison.verdict == "RULES_DIFFER"
    assert [quote["found"] for quote in comparison.differences[0].quotes] == [True, False]
    assert read_rules({"verdict": "whatever"}, contracts).verdict == "UNREADABLE"


def test_the_equivalent_subset_of_a_contract_among_another_events_buckets() -> None:
    from arbscan.relations.derive import equivalent_subset

    def score(values: Range) -> Numeric:
        return Numeric(variable="metascore of the game", values=values, integer=True)

    buckets = [("under60", score(Range.below(60))), ("60s", score(Range(min=Decimal(60), max=Decimal(69)))), ("70s", score(Range(min=Decimal(70), max=Decimal(79)))), ("80s", score(Range(min=Decimal(80), max=Decimal(89)))), ("90plus", score(Range.at_least(90)))]
    assert equivalent_subset(score(Range.at_least(80)), buckets) == {"80s", "90plus"}
    assert equivalent_subset(score(Range.at_least(90)), buckets) == {"90plus"}
    assert equivalent_subset(score(Range.at_least(65)), buckets) == set()  # 65 cuts a bucket in two
    assert equivalent_subset(score(Range.at_least(70)), buckets[:2]) == {"under60", "60s"}  # only the opposite side is listed
    other = [("x", Numeric(variable="metascore of another game", values=Range.at_least(80), integer=True))]
    assert equivalent_subset(score(Range.at_least(80)), other) == set()
    assert equivalent_subset(Unmodelled(reason="?"), buckets) == set()


def test_one_venue_listing_the_same_bet_twice_is_pointed_out() -> None:
    first = [change(P, f"a-{index}", "P-SEP-A", bucket, meeting="2026-09") for index, bucket in enumerate((Range.exactly(0), Range.exactly(25)))]
    second = [change(P, f"b-{index}", "P-SEP-B", bucket, meeting="2026-09") for index, bucket in enumerate((Range.exactly(0), Range.exactly(25)))]
    relations = found(first + second)
    assert any("lists this bet twice" in note for note in relations[("SAME", "a-0", "b-0")].notes)
    assert not any("lists this bet twice" in note for note in found(kalshi_june() + polymarket_june())[("SAME", "H0", "none")].notes)
