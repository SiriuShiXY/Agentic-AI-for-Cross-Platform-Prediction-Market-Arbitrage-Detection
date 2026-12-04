"""Which relation holds between contracts, decided by going through every case.

Input: contracts with a claim each (what they pay on). Output: ``Relation`` records, each with the
positions that are worth a known amount whenever the relation holds (``baskets``).

    EQUIVALENT     A and B pay in the same cases, or A pays exactly when one of B1..Bn does
    COMPLEMENT     exactly one of A and B pays
    SUBSET         whenever A pays, B pays (and not the other way round)
    PARTITION      exactly one contract of a set pays (or at most one, when the set leaves a case out)
    CROSS_HORIZON  any of the first three between contracts that are decided on different days:
                   the earlier one, once settled, decides or bounds the later one.
                   Also a contract already decided by what has settled (``LOCKED``).

Every relation is checked twice: over all cases, and over the cases without an unscheduled rate
move. One that holds over all cases is ``STRICT``. One that holds only without unscheduled moves is
``NO_UNSCHEDULED_MOVE``: its basket is a bet that the Fed does not move between meetings, small as
that risk is, and is labelled so wherever it is priced.

Nothing here reads a rule text. A wrong claim gives a wrong relation; ``arbscan.agents.seeker``
checks claims before they get here and compares the rule texts of whatever comes out.
"""

from __future__ import annotations

import itertools
from collections.abc import Sequence
from dataclasses import dataclass, field, replace
from datetime import date
from enum import StrEnum

from arbscan.relations.claims import Claim, Unmodelled
from arbscan.relations.world import Compiled, Frame, TooLarge, Unknowable


class RelationType(StrEnum):
    EQUIVALENT = "EQUIVALENT"
    COMPLEMENT = "COMPLEMENT"
    SUBSET = "SUBSET"
    PARTITION = "PARTITION"
    CROSS_HORIZON = "CROSS_HORIZON"


class Strength(StrEnum):
    STRICT = "STRICT"  # holds in every case the model allows
    NO_UNSCHEDULED_MOVE = "NO_UNSCHEDULED_MOVE"  # holds unless the Fed moves between scheduled meetings


class Shape(StrEnum):
    """The logical form, whatever the horizons: what a CROSS_HORIZON relation is underneath."""

    SAME = "SAME"  # A and B pay in the same cases
    OPPOSITE = "OPPOSITE"  # exactly one pays
    IMPLIES = "IMPLIES"  # whenever the first pays, the second pays
    ONE_OF = "ONE_OF"  # exactly one of the set pays
    AT_MOST_ONE = "AT_MOST_ONE"  # no two of the set pay; possibly none does
    SAME_AS_SET = "SAME_AS_SET"  # the first pays exactly when one of the others does
    LOCKED = "LOCKED"  # already decided by what has settled


@dataclass(frozen=True)
class Contract:
    """A contract as the reasoner sees it."""

    venue: str
    id: str
    claim: Claim
    event: str | None = None  # contracts of one event are siblings: buckets of the same question
    title: str = ""
    label: str | None = None

    @property
    def ref(self) -> tuple[str, str]:
        return (self.venue, self.id)

    @property
    def name(self) -> str:
        return f"{self.venue.title()} {self.id}" + (f" ({self.label})" if self.label else "")


@dataclass(frozen=True)
class Leg:
    venue: str
    id: str
    side: str  # "YES" or "NO": the outcome bought


@dataclass(frozen=True)
class Basket:
    """Positions bought together, and the least they pay per unit whenever the relation holds."""

    name: str
    legs: tuple[Leg, ...]
    floor: int  # dollars paid per unit in the worst case
    exact: bool  # True: it pays ``floor`` in every case; False: sometimes more
    when: str  # the price condition that makes it worth buying, in words


@dataclass
class Relation:
    type: RelationType
    shape: Shape
    strength: Strength
    members: tuple[Contract, ...]  # IMPLIES: (the narrower, the wider); SAME_AS_SET: (the one, then the set)
    statement: str
    must_hold: str
    baskets: tuple[Basket, ...]
    cross_venue: bool
    horizons: tuple[date | None, ...] = ()  # the day each member is decided at the latest
    outcome: str | None = None  # LOCKED: "YES" or "NO"
    needs_move_cap: bool = False  # holds only while no single rate move exceeds the model's largest (150 bp)
    notes: list[str] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.shape.value}:" + "|".join(f"{member.venue}:{member.id}" for member in self.members)


@dataclass
class Skipped:
    contract: Contract
    reason: str


@dataclass
class Derivation:
    relations: list[Relation]
    skipped: list[Skipped]
    compared: int = 0
    refused: int = 0  # comparisons with more cases than the limit; nothing is claimed for them


# --------------------------------------------------------------------------------------------
# The positions each relation supports
# --------------------------------------------------------------------------------------------


def _yes(contract: Contract) -> Leg:
    return Leg(contract.venue, contract.id, "YES")


def _no(contract: Contract) -> Leg:
    return Leg(contract.venue, contract.id, "NO")


def _pair_baskets(shape: Shape, a: Contract, b: Contract) -> tuple[Basket, ...]:
    if shape is Shape.SAME:
        return (
            Basket("A yes + B no", (_yes(a), _no(b)), 1, True, "A's YES and B's NO together cost less than $1"),
            Basket("A no + B yes", (_no(a), _yes(b)), 1, True, "A's NO and B's YES together cost less than $1"),
        )
    if shape is Shape.OPPOSITE:
        return (
            Basket("both yes", (_yes(a), _yes(b)), 1, True, "the two YES together cost less than $1"),
            Basket("both no", (_no(a), _no(b)), 1, True, "the two NO together cost less than $1"),
        )
    if shape is Shape.IMPLIES:  # a is the narrower one
        return (Basket("wider yes + narrower no", (_yes(b), _no(a)), 1, False, "B's YES and A's NO together cost less than $1"),)
    raise ValueError(shape)


def _set_baskets(shape: Shape, members: Sequence[Contract]) -> tuple[Basket, ...]:
    count = len(members)
    every_no = Basket("every no", tuple(_no(member) for member in members), count - 1, shape is Shape.ONE_OF, f"all {count} NO together cost less than ${count - 1}")
    if shape is Shape.ONE_OF:
        return (Basket("every yes", tuple(_yes(member) for member in members), 1, True, f"all {count} YES together cost less than $1"), every_no)
    return (every_no,)


def _one_vs_set_baskets(one: Contract, parts: Sequence[Contract]) -> tuple[Basket, ...]:
    count = len(parts)
    return (
        Basket("one no + every part yes", (_no(one), *(_yes(part) for part in parts)), 1, True, f"A's NO and the {count} YES together cost less than $1"),
        Basket("one yes + every part no", (_yes(one), *(_no(part) for part in parts)), count, True, f"A's YES and the {count} NO together cost less than ${count}"),
    )


_STATEMENT = {
    Shape.SAME: ("{a} pays exactly when {b} does", "P(A) = P(B)"),
    Shape.OPPOSITE: ("exactly one of {a} and {b} pays", "P(A) + P(B) = 1"),
    Shape.IMPLIES: ("whenever {a} pays, {b} pays", "P(A) <= P(B)"),
}
_TYPE = {
    Shape.SAME: RelationType.EQUIVALENT,
    Shape.SAME_AS_SET: RelationType.EQUIVALENT,
    Shape.OPPOSITE: RelationType.COMPLEMENT,
    Shape.IMPLIES: RelationType.SUBSET,
    Shape.ONE_OF: RelationType.PARTITION,
    Shape.AT_MOST_ONE: RelationType.PARTITION,
}
_CONDITIONAL = "Holds only if the Fed makes no unscheduled move before these contracts are decided."
_CAPPED = "Holds only while no single rate move is larger than 150 bp: with larger moves allowed it fails, so it is a bound on what is plausible, not a logical tie."
_TWICE = "The same venue lists this bet twice, in two events. One of them may be a duplicate the venue closes early or resolves on its own terms: check both before relying on either."
WIDE_MOVES = tuple(range(-300, 301, 25))


def _pair_shape(full: int, a: int, b: int) -> tuple[Shape | None, bool]:
    """The relation between two contracts from their truth masks, and whether it reads B-to-A."""
    if a in (0, full) or b in (0, full):
        return None, False  # one of the two is already decided: nothing to relate
    if a == b:
        return Shape.SAME, False
    if a == full & ~b:
        return Shape.OPPOSITE, False
    if a & ~b == 0:
        return Shape.IMPLIES, False
    if b & ~a == 0:
        return Shape.IMPLIES, True
    return None, False


# --------------------------------------------------------------------------------------------
# The reasoner
# --------------------------------------------------------------------------------------------


class Reasoner:
    """Derives the relations among a set of contracts."""

    def __init__(self, frame: Frame, contracts: Sequence[Contract]) -> None:
        self.frame = frame
        self.contracts = list(contracts)
        self.compiled: dict[tuple[str, str], Compiled] = {}
        self.skipped: list[Skipped] = []
        self.compared = self.refused = 0
        for contract in self.contracts:
            frame.register(contract.claim)
        by_event: dict[tuple[str, str | None], list[Contract]] = {}
        for contract in self.contracts:
            by_event.setdefault((contract.venue, contract.event), []).append(contract)
        self.events = {key: members for key, members in by_event.items() if key[1] is not None}
        for contract in self.contracts:
            if isinstance(contract.claim, Unmodelled):
                self.skipped.append(Skipped(contract, contract.claim.reason or "not modelled"))
                continue
            siblings = [other.claim for other in by_event[(contract.venue, contract.event)] if other is not contract] if contract.event else []
            try:
                self.compiled[contract.ref] = frame.compile(contract.claim, siblings)
            except Unknowable as error:
                self.skipped.append(Skipped(contract, str(error)))
        self.usable = [contract for contract in self.contracts if contract.ref in self.compiled]
        world = frame.world
        # The same claims in a world where moves can be twice as large and unscheduled ones twice as frequent.
        # A relation that survives there does not rest on the model's limits.
        self.wide: Frame | None = None
        self.wide_compiled: dict[tuple[str, str], Compiled] = {}
        if world is not None:
            self.wide = Frame(replace(world, scheduled_moves=WIDE_MOVES, unscheduled_moves=WIDE_MOVES, gap_days=21))
            for contract in self.usable:
                self.wide.register(contract.claim)
            for contract in self.usable:
                siblings = [other.claim for other in by_event[(contract.venue, contract.event)] if other is not contract] if contract.event else []
                try:
                    self.wide_compiled[contract.ref] = self.wide.compile(contract.claim, siblings)
                except Unknowable:
                    pass
        self._spans: dict[tuple[str, str], list[tuple[date, date]]] = {}
        self._names: dict[tuple[str, str], set] = {}
        for contract in self.usable:
            facts = self.compiled[contract.ref].facts
            self._spans[contract.ref] = [span for fact in facts if world is not None and (span := fact.span(world)) is not None]
            self._names[contract.ref] = {fact.key for fact in facts}

    # -- which contracts can bear on each other at all --

    def _related(self, a: Contract, b: Contract) -> bool:
        if self._names[a.ref] & self._names[b.ref]:
            return True
        return any(first <= other_last and other_first <= last for first, last in self._spans[a.ref] for other_first, other_last in self._spans[b.ref])

    def _masks(self, members: Sequence[Contract], *, unscheduled: bool) -> tuple[int, list[int]] | None:
        self.compared += 1
        compiled = [self.compiled[member.ref] for member in members]
        try:
            table = self.frame.table(compiled, unscheduled=unscheduled)
        except TooLarge:
            self.refused += 1
            return None
        return table.full, [self.frame.mask(item, table) for item in compiled]

    def _wide_masks(self, members: Sequence[Contract], *, unscheduled: bool) -> tuple[int, list[int]] | None:
        """The same comparison with larger and more frequent moves; None when it cannot be made."""
        if self.wide is None or not self._on_path(members):
            return (0, [])  # nothing to widen: the claims are not about the rate path
        try:
            compiled = [self.wide_compiled[member.ref] for member in members]
            table = self.wide.table(compiled, unscheduled=unscheduled)
        except (KeyError, TooLarge):
            return None
        return table.full, [self.wide.mask(item, table) for item in compiled]

    def _on_path(self, members: Sequence[Contract]) -> bool:
        return any(self._spans[member.ref] for member in members)

    def _horizon(self, contract: Contract) -> date | None:
        return self.compiled[contract.ref].last_day

    def _type(self, shape: Shape, members: Sequence[Contract]) -> RelationType:
        days = {self._horizon(member) for member in members}
        return RelationType.CROSS_HORIZON if len(days) > 1 and None not in days else _TYPE[shape]

    # -- the relations --

    def locked(self) -> list[Relation]:
        """Contracts already decided by what has settled: every remaining case gives the same outcome."""
        found = []
        world = self.frame.world
        if world is None:
            return found
        for contract in self.usable:
            if not self._spans[contract.ref] and not any(fact.key[0] in ("change", "level", "count", "extreme", "dissents") for fact in self.compiled[contract.ref].facts):
                continue
            masks = self._masks([contract], unscheduled=True)
            if masks is None or masks[1][0] not in (0, masks[0]):
                continue
            pays = masks[1][0] != 0
            if self._spans[contract.ref]:
                # Still exposed to future moves: constant here may only mean the model's moves are too small or too few to reach it.
                wide = self._wide_masks([contract], unscheduled=True)
                if wide is None or not wide[1] or wide[1][0] not in (0, wide[0]):
                    continue
            outcome = "YES" if pays else "NO"
            found.append(
                Relation(
                    type=RelationType.CROSS_HORIZON,
                    shape=Shape.LOCKED,
                    strength=Strength.STRICT,
                    members=(contract,),
                    statement=f"{contract.name} is already decided by what has settled: it resolves {outcome} whatever happens from here on",
                    must_hold=f"P({outcome}) = 1",
                    baskets=(Basket(f"the decided {outcome.lower()}", (_yes(contract) if pays else _no(contract),), 1, True, f"its {outcome} costs less than $1"),),
                    cross_venue=False,
                    horizons=(self._horizon(contract),),
                    outcome=outcome,
                )
            )
        return found

    def pairs(self) -> list[Relation]:
        found = []
        for a, b in itertools.combinations(self.usable, 2):
            if self._related(a, b) and (relation := self._pair(a, b)) is not None:
                found.append(relation)
        return found

    def _pair(self, a: Contract, b: Contract) -> Relation | None:
        strict = self._masks([a, b], unscheduled=True)
        if strict is None:
            return None
        shape, flipped = _pair_shape(strict[0], *strict[1])
        strength = Strength.STRICT
        if shape is None:
            calm = self._masks([a, b], unscheduled=False)
            if calm is None:
                return None
            shape, flipped = _pair_shape(calm[0], *calm[1])
            strength = Strength.NO_UNSCHEDULED_MOVE
            if shape is None:
                return None
        first, second = (b, a) if flipped else (a, b)
        wide = self._wide_masks([a, b], unscheduled=strength is Strength.STRICT)
        capped = wide is None or (bool(wide[1]) and _pair_shape(wide[0], *wide[1]) != (shape, flipped))
        text, formula = _STATEMENT[shape]
        twice = shape is Shape.SAME and strength is Strength.STRICT and first.venue == second.venue and first.event != second.event and isinstance(first.claim, type(second.claim)) and first.claim == second.claim
        return Relation(
            type=self._type(shape, (first, second)),
            shape=shape,
            strength=strength,
            members=(first, second),
            statement=text.format(a=first.name, b=second.name),
            must_hold=formula,
            baskets=_pair_baskets(shape, first, second),
            cross_venue=first.venue != second.venue,
            horizons=(self._horizon(first), self._horizon(second)),
            needs_move_cap=capped,
            notes=([_CONDITIONAL] if strength is Strength.NO_UNSCHEDULED_MOVE else []) + ([_CAPPED] if capped else []) + ([_TWICE] if twice else []),
        )

    def partitions(self) -> list[Relation]:
        """Events whose contracts cannot pay together: exactly one pays, or at most one."""
        found = []
        for (venue, event), members in sorted(self.events.items(), key=lambda item: (item[0][0], str(item[0][1]))):
            if len(members) < 2 or any(member.ref not in self.compiled for member in members):
                continue  # a bucket that could not be read would make "exactly one" a guess
            for strength, unscheduled in ((Strength.STRICT, True), (Strength.NO_UNSCHEDULED_MOVE, False)):
                masks = self._masks(members, unscheduled=unscheduled)
                if masks is None:
                    break
                full, each = masks
                union = overlap = 0
                for mask in each:
                    overlap |= union & mask
                    union |= mask
                if overlap or union == 0:
                    continue
                shape = Shape.ONE_OF if union == full else Shape.AT_MOST_ONE
                exactly = shape is Shape.ONE_OF
                notes = [] if exactly else ["The contracts leave some outcome uncovered, so only the side that buys every NO is safe."]
                capped = self._set_fails_wide(members, unscheduled=unscheduled, exactly=exactly)
                notes += [_CAPPED] if capped else []
                found.append(
                    Relation(
                        type=self._type(shape, members),
                        shape=shape,
                        strength=strength,
                        members=tuple(members),
                        statement=f"{'exactly' if exactly else 'at most'} one of the {len(members)} contracts of {venue.title()} event {event} pays",
                        must_hold="sum of P(Ai) = 1" if exactly else "sum of P(Ai) <= 1",
                        baskets=_set_baskets(shape, members),
                        cross_venue=False,
                        horizons=tuple(self._horizon(member) for member in members),
                        needs_move_cap=capped,
                        notes=notes + ([_CONDITIONAL] if strength is Strength.NO_UNSCHEDULED_MOVE else []),
                    )
                )
                break
        return found

    def _set_fails_wide(self, members: Sequence[Contract], *, unscheduled: bool, exactly: bool) -> bool:
        wide = self._wide_masks(members, unscheduled=unscheduled)
        if wide is None:
            return True
        full, each = wide
        if not each:
            return False
        union = overlap = 0
        for mask in each:
            overlap |= union & mask
            union |= mask
        return bool(overlap) or (exactly and union != full)

    def one_versus_set(self, *, largest_set: int = 6) -> list[Relation]:
        """A contract that pays exactly when one of several contracts of another event does.

        Left out when the set is all but one contract of its event: the contract is then simply the
        opposite of the one left over, which ``pairs`` reports.
        """
        found = []
        for one in self.usable:
            for (venue, event), members in self.events.items():
                if (venue, event) == (one.venue, one.event):
                    continue
                parts = [member for member in members if member.ref in self.compiled and self._related(one, member)]
                if len(parts) < 2:
                    continue
                for strength, unscheduled in ((Strength.STRICT, True), (Strength.NO_UNSCHEDULED_MOVE, False)):
                    inside = []
                    for part in parts:
                        masks = self._masks([part, one], unscheduled=unscheduled)
                        if masks is not None and masks[1][0] and masks[1][0] & ~masks[1][1] == 0:
                            inside.append(part)
                    if not 2 <= len(inside) <= largest_set or len(inside) >= len(members) - 1:
                        continue
                    masks = self._masks([one, *inside], unscheduled=unscheduled)
                    if masks is None:
                        continue
                    full, (target, *each) = masks
                    union = overlap = 0
                    for mask in each:
                        overlap |= union & mask
                        union |= mask
                    if overlap or union != target or target in (0, full):
                        continue
                    names = ", ".join(part.label or part.id for part in inside)
                    wide = self._wide_masks([one, *inside], unscheduled=unscheduled)
                    capped = wide is None
                    if wide is not None and wide[1]:
                        wide_union = wide_overlap = 0
                        for mask in wide[1][1:]:
                            wide_overlap |= wide_union & mask
                            wide_union |= mask
                        capped = bool(wide_overlap) or wide_union != wide[1][0]
                    found.append(
                        Relation(
                            type=self._type(Shape.SAME_AS_SET, (one, *inside)),
                            shape=Shape.SAME_AS_SET,
                            strength=strength,
                            members=(one, *inside),
                            statement=f"{one.name} pays exactly when one of {venue.title()} {event}: {names} does",
                            must_hold="P(A) = sum of P(Bi)",
                            baskets=_one_vs_set_baskets(one, inside),
                            cross_venue=one.venue != venue,
                            horizons=tuple(self._horizon(member) for member in (one, *inside)),
                            needs_move_cap=capped,
                            notes=([_CONDITIONAL] if strength is Strength.NO_UNSCHEDULED_MOVE else []) + ([_CAPPED] if capped else []),
                        )
                    )
                    break
        return found

    def derive(self) -> Derivation:
        relations = self.locked() + self.pairs() + self.one_versus_set() + self.partitions()
        return Derivation(relations=relations, skipped=self.skipped, compared=self.compared, refused=self.refused)


def derive(frame: Frame, contracts: Sequence[Contract]) -> Derivation:
    return Reasoner(frame, contracts).derive()


def equivalent_subset(target: Claim, candidates: Sequence[tuple[str, Claim]]) -> set[str]:
    """The candidates that together pay exactly when the target does - or exactly when it does not.

    This is the question the cross-platform matching task asks: given one contract and the
    contracts of an event on the other venue, which of them, taken together, are the same bet.
    A set on the same side is preferred; the opposite side ("above 60" against "under 45" and
    "45 to 60") is returned when only that exists. Only candidates about the same quantity as the
    target are considered, and the comparison runs over every value that quantity can take, so
    "above 74" and "75 or higher" agree for a whole-number score and differ for a continuous one.
    """
    contracts = [Contract("TARGET", "target", target)] + [Contract("CANDIDATE", ident, claim) for ident, claim in candidates]
    reasoner = Reasoner(Frame(None), contracts)
    wanted = reasoner.compiled.get(("TARGET", "target"))
    if wanted is None:
        return set()
    names = {fact.key for fact in wanted.facts}
    comparable = [contract for contract in contracts[1:] if contract.ref in reasoner.compiled and {fact.key for fact in reasoner.compiled[contract.ref].facts} == names]
    if not comparable:
        return set()
    items = [wanted] + [reasoner.compiled[contract.ref] for contract in comparable]
    try:
        table = reasoner.frame.table(items)
    except TooLarge:
        return set()
    goal, *masks = (reasoner.frame.mask(item, table) for item in items)
    if goal in (0, table.full):
        return set()
    for side in (goal, table.full & ~goal):
        chosen = [(contract, mask) for contract, mask in zip(comparable, masks) if mask and mask & ~side == 0]
        union = overlap = 0
        for _, mask in chosen:
            overlap |= union & mask
            union |= mask
        if chosen and not overlap and union == side:
            return {contract.id for contract, _ in chosen}
    return set()


def reduce_subsets(relations: Sequence[Relation]) -> list[Relation]:
    """Drop the "whenever A pays, B pays" relations that follow from two others.

    A ladder of thresholds otherwise yields every pair of rungs; only neighbouring rungs are kept.
    A strict relation is only ever replaced by a chain of strict ones; a conditional one by a chain
    of either kind.
    """
    implies = [relation for relation in relations if relation.shape is Shape.IMPLIES]
    strict = {(relation.members[0].ref, relation.members[1].ref) for relation in implies if relation.strength is Strength.STRICT}
    either = {(relation.members[0].ref, relation.members[1].ref) for relation in implies}

    def chained(edges: set[tuple[tuple[str, str], tuple[str, str]]], narrow: tuple[str, str], wide: tuple[str, str]) -> bool:
        return any(first == narrow and (middle, wide) in edges for first, middle in edges if middle != wide)

    kept = []
    for relation in relations:
        if relation.shape is Shape.IMPLIES:
            narrow, wide = relation.members[0].ref, relation.members[1].ref
            if chained(strict if relation.strength is Strength.STRICT else either, narrow, wide):
                continue
        kept.append(relation)
    return kept
