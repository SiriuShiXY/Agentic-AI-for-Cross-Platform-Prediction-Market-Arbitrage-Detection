"""Which outcomes are possible, and what each claim says about every one of them.

A relation between two contracts is a statement about every case that can still happen:
"whenever A pays, B pays" has to hold in all of them. This module goes through the cases.

For the Fed claims the cases are paths of the target range from a given day on. Time is cut into
slots - each scheduled meeting, and each stretch between meetings - and in every slot the range
can move by any amount in a list: ``scheduled_moves`` at a meeting, ``unscheduled_moves`` in
between (an emergency move). What happened before ``as_of`` is fixed, which is how a settled
meeting bounds a contract about the whole year.

Paths are not listed one by one. Each claim needs only a few facts about a path (the level after
one meeting, a running count); those facts are carried forward slot by slot and paths that agree
on them are merged. The result is the set of combinations of facts that can occur, which is all a
comparison needs, and it is exact for the moves the model allows.

What the model allows, and so what a relation derived here rests on:

* moves are multiples of 25 bp - the venues' rules differ, or are silent, on other sizes;
* at most one unscheduled move between two neighbouring slot boundaries;
* a scheduled meeting takes place on its scheduled day.

``reachable(..., unscheduled=False)`` gives the cases without emergency moves. A relation that
holds only there is real in every year but 2008 and 2020, and is reported as conditional.
"""

from __future__ import annotations

from collections.abc import Callable, Hashable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, timedelta
from decimal import Decimal
from math import ceil, floor
from typing import Any

from arbscan.relations.claims import (
    AllOf,
    Category,
    Claim,
    Deadline,
    FedChange,
    FedCount,
    FedDissents,
    FedLevel,
    FedSequence,
    FedTouch,
    Numeric,
    OtherBucket,
    Unmodelled,
)

DAY = timedelta(days=1)

# Decision days of the scheduled FOMC meetings, as both venues list them (the Kalshi events
# KXFED-<yy><MON> carry them as ``strike_date``). Read from the venue on 2026-12-02.
FOMC_DECISION_DAYS: tuple[date, ...] = tuple(
    date.fromisoformat(day)
    for day in (
        "2025-01-29", "2025-03-19", "2025-05-07", "2025-06-18", "2025-07-30", "2025-09-17", "2025-10-29", "2025-12-10",
        "2026-01-28", "2026-03-18", "2026-04-29", "2026-06-17", "2026-07-29", "2026-09-16", "2026-10-28", "2026-12-09",
        "2027-01-27", "2027-03-17", "2027-04-28", "2027-06-09", "2027-07-28", "2027-09-15", "2027-10-27", "2027-12-08",
        "2028-01-26",
    )
)  # fmt: skip

MAX_DISSENTS = 12  # voting members of the FOMC
FRONTIER_LIMIT = 400_000  # combinations of facts carried at once; beyond it a comparison is refused, not approximated


class Unknowable(ValueError):
    """A claim cannot be evaluated in this world: it needs a fact the world does not hold."""


class TooLarge(RuntimeError):
    """The cases of a comparison do not fit ``FRONTIER_LIMIT``."""


@dataclass(frozen=True)
class RateMove:
    on: date
    bps: int
    scheduled: bool = True


@dataclass(frozen=True, eq=False)
class FedWorld:
    """The Fed's rate path: what is settled before ``as_of`` and what can still happen from that day on."""

    as_of: date
    level_bps: int  # upper bound of the target range at the start of ``as_of``
    history: tuple[RateMove, ...] = ()  # every move from ``history_from`` up to the day before ``as_of``
    history_from: date = date.max  # ``history`` is complete from this day on; a claim reaching further back cannot be evaluated
    dissents: Mapping[str, int] = field(default_factory=dict)  # settled meetings: votes against the rate decision
    meetings: tuple[date, ...] = FOMC_DECISION_DAYS
    scheduled_moves: tuple[int, ...] = tuple(range(-150, 151, 25))
    unscheduled_moves: tuple[int, ...] = tuple(range(-150, 151, 25))
    gap_days: int | None = None  # cut the stretches between meetings into pieces this long: one unscheduled move can happen in each

    def meeting_day(self, key: str) -> date:
        for day in self.meetings:
            if meeting_key(day) == key:
                return day
        raise Unknowable(f"no scheduled meeting is known for {key}")

    def _needs(self, day: date) -> None:
        if day < self.history_from:
            raise Unknowable(f"the history of rate moves is known from {self.history_from} only, and {day} is needed")

    def change_on(self, day: date) -> int:
        """The scheduled change decided on a past meeting day (0 when the meeting left the range alone)."""
        self._needs(day)
        return sum(move.bps for move in self.history if move.on == day and move.scheduled)

    def level_at(self, day: date) -> int:
        """The upper bound at the end of a past day."""
        self._needs(day + DAY)
        return self.level_bps - sum(move.bps for move in self.history if move.on > day)

    def moves_between(self, start: date, end: date) -> list[RateMove]:
        """Settled moves from ``start`` to ``end``, both included."""
        if start < self.as_of:
            self._needs(start)
        return [move for move in self.history if start <= move.on <= end]


def meeting_key(day: date) -> str:
    return f"{day.year:04d}-{day.month:02d}"


def count_key(claim: FedCount) -> Hashable:
    """What a count counts: two claims with the same key read the same number."""
    return ("count", claim.what, claim.unit, claim.meetings, claim.larger_than_bps, claim.start, claim.end)


# --------------------------------------------------------------------------------------------
# Slots: the pieces of time, and the quantities outside the rate path
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Slot:
    kind: str  # "meeting", "gap" (a stretch without a scheduled meeting) or "variable"
    start: date | None = None
    end: date | None = None
    key: Hashable = None  # "variable" slots: the fact they set
    values: tuple[Any, ...] = ()


class _Fact:
    """One thing a claim needs to know about a case. Carried forward slot by slot."""

    key: Hashable
    last_day: date | None = None  # the day after which it can no longer change

    def cuts(self) -> tuple[date, ...]:
        """Days on which a stretch between meetings has to end, so that every slot is wholly inside or outside this fact's period."""
        return ()

    def span(self, world: FedWorld) -> tuple[date, date] | None:
        """The days on which a rate move can still change this fact; None when it is settled or not about the rate path."""
        return None

    def slot(self) -> Slot | None:
        return None

    def start(self, world: FedWorld) -> Any:
        raise NotImplementedError

    def touches(self, slot: Slot) -> bool:
        raise NotImplementedError

    def step(self, state: Any, slot: Slot, value: Any) -> Any:
        raise NotImplementedError

    def finish(self, state: Any) -> Any:
        return state


class _Change(_Fact):
    """The scheduled change at one meeting, in bp."""

    def __init__(self, day: date) -> None:
        self.day, self.key, self.last_day = day, ("change", day), day

    def span(self, world: FedWorld) -> tuple[date, date] | None:
        return (self.day, self.day) if self.day >= world.as_of else None

    def start(self, world: FedWorld) -> Any:
        return world.change_on(self.day) if self.day < world.as_of else None

    def touches(self, slot: Slot) -> bool:
        return slot.kind == "meeting" and slot.end == self.day

    def step(self, state: Any, slot: Slot, value: Any) -> Any:
        return value


class _Level(_Fact):
    """The upper bound at the end of one day, in bp. Runs as an int until that day, then ``("=", level)``."""

    def __init__(self, day: date) -> None:
        self.day, self.key, self.last_day = day, ("level", day), day

    def cuts(self) -> tuple[date, ...]:
        return (self.day,)

    def span(self, world: FedWorld) -> tuple[date, date] | None:
        return (world.as_of, self.day) if self.day >= world.as_of else None

    def start(self, world: FedWorld) -> Any:
        return ("=", world.level_at(self.day)) if self.day < world.as_of else world.level_bps

    def touches(self, slot: Slot) -> bool:
        return slot.kind != "variable" and slot.end <= self.day

    def step(self, state: Any, slot: Slot, value: Any) -> Any:
        if isinstance(state, tuple):
            return state
        level = state + value
        return ("=", level) if slot.end == self.day else level

    def finish(self, state: Any) -> Any:
        return state[1] if isinstance(state, tuple) else state


class _Count(_Fact):
    """How many moves of one kind fall in a period."""

    def __init__(self, claim: FedCount, ceiling: int | None = None) -> None:
        self.what, self.unit, self.meetings, self.larger = claim.what, claim.unit, claim.meetings, claim.larger_than_bps
        self.first, self.last_day = claim.start, claim.end
        self.key = count_key(claim)
        self.ceiling = ceiling  # counts above it are indistinguishable to every claim, so they are merged

    def cuts(self) -> tuple[date, ...]:
        return (self.first - DAY, self.last_day)

    def span(self, world: FedWorld) -> tuple[date, date] | None:
        return (max(self.first, world.as_of), self.last_day) if self.last_day >= world.as_of else None

    def _worth(self, bps: int, scheduled: bool) -> int:
        if self.meetings == "scheduled" and not scheduled or self.meetings == "unscheduled" and scheduled:
            return 0
        size = -bps if self.what == "cuts" else bps if self.what == "hikes" else abs(bps)
        if size <= 0 or (self.larger is not None and size <= self.larger):
            return 0
        return 1 if self.unit == "moves" else size // 25

    def start(self, world: FedWorld) -> Any:
        if self.first >= world.as_of:
            return 0
        return self._capped(sum(self._worth(move.bps, move.scheduled) for move in world.moves_between(self.first, min(self.last_day, world.as_of - DAY))))

    def _capped(self, count: int) -> int:
        return count if self.ceiling is None else min(count, self.ceiling)

    def touches(self, slot: Slot) -> bool:
        return slot.kind != "variable" and slot.start >= self.first and slot.end <= self.last_day

    def step(self, state: Any, slot: Slot, value: Any) -> Any:
        return self._capped(state + self._worth(value, slot.kind == "meeting"))


class _Extreme(_Fact):
    """The highest (or lowest) upper bound seen at any moment of a period, in bp.

    State ``(level now, extreme so far or None while the period has not opened)``, then ``("=", extreme)``.
    """

    def __init__(self, highest: bool, first: date, last: date, limit: int | None = None) -> None:
        self.highest, self.first, self.last_day = highest, first, last
        self.key = ("extreme", highest, first, last)
        self.limit = limit  # beyond the outermost level a claim names, how far it went makes no difference

    def _of(self, *levels: int) -> int:
        extreme = max(levels) if self.highest else min(levels)
        if self.limit is None:
            return extreme
        return min(extreme, self.limit) if self.highest else max(extreme, self.limit)

    def cuts(self) -> tuple[date, ...]:
        return (self.first - DAY, self.last_day)

    def span(self, world: FedWorld) -> tuple[date, date] | None:
        return (world.as_of, self.last_day) if self.last_day >= world.as_of else None

    def start(self, world: FedWorld) -> Any:
        if self.first >= world.as_of:
            return (world.level_bps, None)
        seen = [world.level_at(self.first - DAY)] + [world.level_at(move.on) for move in world.moves_between(self.first, min(self.last_day, world.as_of - DAY))]
        return ("=", self._of(*seen)) if self.last_day < world.as_of else (world.level_bps, self._of(*seen, world.level_bps))

    def touches(self, slot: Slot) -> bool:
        return slot.kind != "variable" and slot.end <= self.last_day

    def step(self, state: Any, slot: Slot, value: Any) -> Any:
        if state[0] == "=":
            return state
        before, extreme = state
        level = before + value
        if slot.start >= self.first:
            extreme = self._of(before, level) if extreme is None else self._of(extreme, level)
        return ("=", extreme) if slot.end == self.last_day and extreme is not None else (level, extreme)

    def finish(self, state: Any) -> Any:
        if state[0] == "=":
            return state[1]
        level, extreme = state
        return self._of(level) if extreme is None else extreme


class _Variable(_Fact):
    """A quantity outside the rate path: it takes one of ``values``, once."""

    def __init__(self, key: Hashable, values: Sequence[Any], settled: Any = None, last_day: date | None = None) -> None:
        self.key, self.values, self.settled, self.last_day = key, tuple(values), settled, last_day

    def slot(self) -> Slot | None:
        return None if self.settled is not None else Slot(kind="variable", key=self.key, values=self.values)

    def start(self, world: FedWorld) -> Any:
        return self.settled

    def touches(self, slot: Slot) -> bool:
        return slot.kind == "variable" and slot.key == self.key

    def step(self, state: Any, slot: Slot, value: Any) -> Any:
        return value


def timeline(world: FedWorld | None, facts: Sequence[_Fact]) -> list[Slot]:
    """The slots a set of facts needs: meetings and the stretches between them, then the other quantities."""
    slots: list[Slot] = []
    dated = [fact for fact in facts if fact.last_day is not None and not isinstance(fact, _Variable)]
    if dated:
        assert world is not None
        last = max(fact.last_day for fact in dated)
        if last >= world.as_of:
            meetings = {day for day in world.meetings if world.as_of <= day <= last}
            ends = {day for fact in dated for day in fact.cuts() if world.as_of <= day <= last} | meetings | {last}
            ends |= {day - DAY for day in meetings if day - DAY >= world.as_of}
            if world.gap_days:
                ends |= {world.as_of + timedelta(days=step) for step in range(world.gap_days, (last - world.as_of).days, world.gap_days)}
            cursor = world.as_of
            for end in sorted(ends):
                if end < cursor:
                    continue
                slots.append(Slot(kind="meeting", start=end, end=end) if end in meetings else Slot(kind="gap", start=cursor, end=end))
                cursor = end + DAY
    slots += [slot for fact in facts if (slot := fact.slot()) is not None]
    return slots


def reachable(world: FedWorld | None, facts: Sequence[_Fact], *, unscheduled: bool = True) -> set[tuple[Any, ...]]:
    """Every combination of the facts' final values that some possible case produces."""
    frontier: set[tuple[Any, ...]] = {tuple(fact.start(world) for fact in facts)}  # type: ignore[arg-type]
    for slot in timeline(world, facts):
        active = [index for index, fact in enumerate(facts) if fact.touches(slot)]
        if not active:
            continue
        if slot.kind == "variable":
            values: tuple[Any, ...] = slot.values
        elif slot.kind == "meeting":
            values = world.scheduled_moves  # type: ignore[union-attr]
        else:
            values = world.unscheduled_moves if unscheduled else (0,)  # type: ignore[union-attr]
        following: set[tuple[Any, ...]] = set()
        for state in frontier:
            for value in values:
                moved = list(state)
                for index in active:
                    moved[index] = facts[index].step(state[index], slot, value)
                following.add(tuple(moved))
        if len(following) > FRONTIER_LIMIT:
            raise TooLarge(f"{len(following):,} combinations after {slot.kind} slot ending {slot.end}")
        frontier = following
    return {tuple(fact.finish(value) for fact, value in zip(facts, state)) for state in frontier}


# --------------------------------------------------------------------------------------------
# Claims compiled to facts and a test on them
# --------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Compiled:
    facts: tuple[_Fact, ...]
    accept: Callable[[Mapping[Hashable, Any]], bool]  # final value of each fact, by key -> does the contract pay?
    last_day: date | None  # the day after which the outcome can no longer change; None for a quantity without a date


class Frame:
    """A set of claims prepared for comparison.

    Register every claim first: the quantities named by ``numeric``, ``category`` and ``deadline``
    claims get their possible values from all the claims that mention them.
    """

    def __init__(self, world: FedWorld | None = None) -> None:
        self.world = world
        self._numbers: dict[str, set[Decimal]] = {}
        self._whole: dict[str, bool] = {}
        self._names: dict[str, set[str]] = {}
        self._days: dict[str, set[date]] = {}
        self._tables: dict[tuple[frozenset[Hashable], bool], Table | None] = {}  # None: refused as too large
        self._counts: dict[Hashable, int] = {}
        self._levels: dict[Hashable, list[int]] = {}
        self._masks: dict[tuple[int, int], int] = {}
        self._keep: list[Compiled] = []

    def register(self, claim: Claim) -> None:
        if isinstance(claim, Numeric):
            self._numbers.setdefault(claim.variable, set()).update(claim.values.bounds())
            self._whole[claim.variable] = self._whole.get(claim.variable, True) and claim.integer
        elif isinstance(claim, Category):
            self._names.setdefault(claim.variable, set()).update(claim.values)
        elif isinstance(claim, Deadline):
            self._days.setdefault(claim.event, set()).add(claim.by)
        elif isinstance(claim, FedCount):
            key = count_key(claim)
            self._counts[key] = max(self._counts.get(key, 0), *(ceil(bound) for bound in claim.count.bounds()), 0)
        elif isinstance(claim, FedTouch):
            self._levels.setdefault(("extreme", claim.direction == "at_or_above", claim.start, claim.end), []).append(int(claim.percent * 100))
        elif isinstance(claim, AllOf):
            for part in claim.parts:
                self.register(part)

    # -- the values a quantity outside the rate path can take: one per case that some claim tells apart --

    def _number_values(self, variable: str) -> tuple[Decimal, ...]:
        bounds = sorted(self._numbers.get(variable, ()))
        if not bounds:
            return (Decimal(0),)
        if self._whole.get(variable):
            low, high = floor(bounds[0]) - 1, ceil(bounds[-1]) + 1
            if high - low <= 20_000:
                return tuple(Decimal(value) for value in range(low, high + 1))
            near = {Decimal(edge + shift) for bound in bounds for edge in (floor(bound), ceil(bound)) for shift in (-1, 0, 1)}
            return tuple(sorted(near))
        values = set(bounds) | {bounds[0] - 1, bounds[-1] + 1}
        values |= {(low + high) / 2 for low, high in zip(bounds, bounds[1:])}
        return tuple(sorted(values))

    def _day_values(self, event: str) -> tuple[date, ...]:
        days = sorted(self._days.get(event, ()))
        return tuple(sorted(set(days) | {day + DAY for day in days}))  # on each deadline, just after each; the last one stands for "later or never"

    def compile(self, claim: Claim, siblings: Sequence[Claim] = ()) -> Compiled:
        """A claim as facts and a test. Raises ``Unknowable`` when it cannot be evaluated here.

        ``siblings`` are the other contracts of the same event; only an ``other_bucket`` claim uses them.
        """
        world = self.world
        if isinstance(claim, Unmodelled):
            raise Unknowable(claim.reason or "the claim is not modelled")
        if isinstance(claim, (FedChange, FedLevel, FedCount, FedTouch, FedSequence, FedDissents)) and world is None:
            raise Unknowable("a Fed claim needs the state of the Fed's rate path")

        if isinstance(claim, FedChange):
            fact = _Change(world.meeting_day(claim.meeting))
            fact.start(world)  # fails now rather than later when the history does not reach that far back
            return Compiled((fact,), lambda facts, key=fact.key, bps=claim.bps: bps.contains(facts[key]), fact.last_day)
        if isinstance(claim, FedLevel):
            day = world.meeting_day(claim.after_meeting) if claim.after_meeting else claim.on_date
            fact = _Level(day)
            fact.start(world)
            return Compiled((fact,), lambda facts, key=fact.key, percent=claim.percent: percent.contains(Decimal(facts[key]) / 100), day)
        if isinstance(claim, FedCount):
            fact = _Count(claim, self._counts.get(count_key(claim), 0) + 1 if count_key(claim) in self._counts else None)
            fact.start(world)
            return Compiled((fact,), lambda facts, key=fact.key, count=claim.count: count.contains(facts[key]), claim.end)
        if isinstance(claim, FedTouch):
            highest = claim.direction == "at_or_above"
            named = self._levels.get(("extreme", highest, claim.start, claim.end))
            fact = _Extreme(highest, claim.start, claim.end, (max(named) if highest else min(named)) if named else None)
            fact.start(world)
            level = int(claim.percent * 100)
            return Compiled((fact,), lambda facts, key=fact.key: facts[key] >= level if highest else facts[key] <= level, claim.end)
        if isinstance(claim, FedSequence):
            steps = [(_Change(world.meeting_day(step.meeting)), step.move) for step in claim.decisions]
            for fact, _ in steps:
                fact.start(world)

            def sequence(facts: Mapping[Hashable, Any]) -> bool:
                return all((facts[fact.key] < 0) if move == "cut" else (facts[fact.key] > 0) if move == "hike" else facts[fact.key] == 0 for fact, move in steps)

            return Compiled(tuple(fact for fact, _ in steps), sequence, max(fact.last_day for fact, _ in steps))
        if isinstance(claim, FedDissents):
            day = world.meeting_day(claim.meeting)
            settled = world.dissents.get(claim.meeting) if day < world.as_of else None
            if day < world.as_of and settled is None:
                raise Unknowable(f"the dissents of the {claim.meeting} meeting are not known")
            fact = _Variable(("dissents", day), range(MAX_DISSENTS + 1), settled, day)
            return Compiled((fact,), lambda facts, key=fact.key, count=claim.count: count.contains(facts[key]), day)
        if isinstance(claim, Numeric):
            fact = _Variable(("number", claim.variable), self._number_values(claim.variable))
            return Compiled((fact,), lambda facts, key=fact.key, values=claim.values: values.contains(facts[key]), None)
        if isinstance(claim, Category):
            names = sorted(self._names.get(claim.variable, set(claim.values)))
            # A yes/no proposition has exactly two answers; any other question may come out as none of the answers listed.
            fact = _Variable(("name", claim.variable), ["no", "yes"] if set(names) <= {"yes", "no"} else names + ["\x00none of these"])
            return Compiled((fact,), lambda facts, key=fact.key, values=frozenset(claim.values): facts[key] in values, None)
        if isinstance(claim, Deadline):
            fact = _Variable(("day", claim.event), self._day_values(claim.event))
            return Compiled((fact,), lambda facts, key=fact.key, by=claim.by: facts[key] <= by, claim.by)
        if isinstance(claim, AllOf):
            parts = [self.compile(part) for part in claim.parts]
            days = [part.last_day for part in parts if part.last_day is not None]
            return Compiled(_merge(part.facts for part in parts), lambda facts: all(part.accept(facts) for part in parts), max(days) if days else None)
        if isinstance(claim, OtherBucket):
            others = [self.compile(sibling) for sibling in siblings if not isinstance(sibling, OtherBucket)]
            if not others:
                raise Unknowable("an 'anything else' contract needs the event's other contracts")
            days = [other.last_day for other in others if other.last_day is not None]
            return Compiled(_merge(other.facts for other in others), lambda facts: not any(other.accept(facts) for other in others), max(days) if days else None)
        raise Unknowable(f"no rule for a {type(claim).__name__} claim")

    def table(self, compiled: Sequence[Compiled], *, unscheduled: bool = True) -> Table:
        """The possible cases for a group of contracts: every combination of their facts that can occur."""
        facts = _merge(item.facts for item in compiled)
        key = (frozenset(fact.key for fact in facts), unscheduled)
        if key not in self._tables:
            try:
                rows = reachable(self.world, facts, unscheduled=unscheduled)
                self._tables[key] = Table(keys=tuple(fact.key for fact in facts), rows=tuple(rows))
            except TooLarge:
                self._tables[key] = None  # remembered, so the same comparison is not attempted for every pair of contracts
        table = self._tables[key]
        if table is None:
            raise TooLarge("this combination of facts has more cases than the limit")
        return table

    def mask(self, item: Compiled, table: Table) -> int:
        """In which of the table's cases the contract pays: bit i is set when it pays in case i."""
        key = (id(item), id(table))
        if key not in self._masks:
            names = [fact.key for fact in item.facts]
            columns = [table.keys.index(name) for name in names]
            seen: dict[tuple[Any, ...], bool] = {}
            mask = 0
            for index, row in enumerate(table.rows):
                values = tuple(row[column] for column in columns)
                pays = seen.get(values)
                if pays is None:
                    pays = seen[values] = bool(item.accept(dict(zip(names, values))))
                if pays:
                    mask |= 1 << index
            self._masks[key] = mask
            self._keep.append(item)  # the cache is keyed by identity: keep the object alive
        return self._masks[key]

    def cases(self, compiled: Sequence[Compiled], *, unscheduled: bool = True) -> set[tuple[bool, ...]]:
        """Every combination of pay / not pay that the given contracts can end in."""
        table = self.table(compiled, unscheduled=unscheduled)
        masks = [self.mask(item, table) for item in compiled]
        return {tuple(bool(mask >> index & 1) for mask in masks) for index in range(len(table.rows))}


@dataclass(frozen=True, eq=False)
class Table:
    keys: tuple[Hashable, ...]
    rows: tuple[tuple[Any, ...], ...]

    @property
    def full(self) -> int:
        return (1 << len(self.rows)) - 1


def _merge(groups: Iterable[Sequence[_Fact]]) -> tuple[_Fact, ...]:
    seen: dict[Hashable, _Fact] = {}
    for group in groups:
        for fact in group:
            seen.setdefault(fact.key, fact)
    return tuple(seen.values())
