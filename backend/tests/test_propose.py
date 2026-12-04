"""What the desk's agent may put on the watchlist, decided without a database or a venue."""

from __future__ import annotations

from arbscan.agents.propose import REF_LENGTH, not_eligible, pair_note, ref_of


def relation(**changes):
    item = {
        "key": "SAME:KALSHI:KXFED-26DEC-T4.25|POLYMARKET:0x3d20",
        "type": "EQUIVALENT", "shape": "SAME", "strength": "STRICT", "needs_move_cap": False, "cross_venue": True,
        "statement": "Kalshi KXFED-26DEC-T4.25 (Above 4.25%) pays exactly when Polymarket 0x3d20 (>= 4.5%) does",
        "members": [
            {"venue": "KALSHI", "id": "KXFED-26DEC-T4.25", "label": "Above 4.25%", "claim": "upper bound after the 2026-12 meeting > 4.25 %", "event": "KXFED-26DEC"},
            {"venue": "POLYMARKET", "id": "0x3d20", "label": ">= 4.5%", "claim": "upper bound after the 2026-12 meeting >= 4.5 %", "event": "what-will-the-fed-rate-be-at-the-end-of-2026"},
        ],
    }  # fmt: skip
    item.update(changes)
    return item


def test_a_ref_is_short_stable_and_differs_between_relations():
    first = ref_of("SAME:KALSHI:A|POLYMARKET:B")
    assert len(first) == REF_LENGTH and first == ref_of("SAME:KALSHI:A|POLYMARKET:B") and first != ref_of("SAME:KALSHI:A|POLYMARKET:C")


def test_only_a_strict_equivalence_across_the_venues_can_be_a_watchlist_pair():
    assert not_eligible(relation()) is None
    assert "complement" in not_eligible(relation(type="COMPLEMENT", shape="OPPOSITE"))
    assert "subset" in not_eligible(relation(type="SUBSET", shape="IMPLIES"))
    assert "cross-horizon" in not_eligible(relation(type="CROSS_HORIZON", shape="IMPLIES"))
    assert "no move between meetings" in not_eligible(relation(strength="NO_UNSCHEDULED_MOVE"))
    assert "size of a rate move" in not_eligible(relation(needs_move_cap=True))
    both_on_kalshi = relation(members=[{"venue": "KALSHI", "id": "A"}, {"venue": "KALSHI", "id": "B"}])
    assert "one venue" in not_eligible(both_on_kalshi)
    three = relation(members=relation()["members"] + [{"venue": "POLYMARKET", "id": "C"}])
    assert not_eligible(three) is not None


def test_the_pair_carries_what_the_reviewer_needs():
    note, suggestion = pair_note(relation())
    assert note == "Seeker: upper bound after the 2026-12 meeting > 4.25 %"
    assert suggestion["relation"].startswith("SAME:") and suggestion["asked_through"] == "desk"
    assert suggestion["kalshi_label"] == "Above 4.25%" and suggestion["polymarket_label"] == ">= 4.5%"
    assert any("rule texts" in check for check in suggestion["checks"])
