"""What a contract pays on, stated as a set of outcomes of a named quantity.

A claim is the structure the Seeker extracts from a contract's title and rules. It is deliberately
small: enough to say "the change at the June meeting is a cut of exactly 25 bp" or "the count is
between 60 and 74", and nothing that needs judgement to evaluate. Whether two claims describe the
same cases is then a question for ``arbscan.relations.world``, not for a model.

Two families:

* The Fed claims name parts of the path of the federal funds target range (its upper bound):
  the change at one meeting, the level after a meeting or on a date, how many cuts or hikes fall
  in a period, whether a level is reached, a sequence of decisions, the dissents at a meeting.
  They share one model of the path, so a claim about a single meeting can be compared with one
  about a whole year.
* The general claims (``numeric``, ``category``, ``deadline``) name a quantity by a key. Two of
  them are comparable only when they carry the same key.

``Range`` bounds are exact decimals; a missing bound is open-ended.
"""

from __future__ import annotations

from datetime import date
from decimal import Decimal
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field, TypeAdapter, field_validator, model_validator

Number = Annotated[Decimal, Field(allow_inf_nan=False)]


class Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class Range(Model):
    """The numbers between two bounds. ``min`` or ``max`` left out means no bound on that side."""

    min: Number | None = None
    max: Number | None = None
    min_inclusive: bool = True
    max_inclusive: bool = True

    @model_validator(mode="after")
    def _not_empty(self) -> Range:
        if self.min is not None and self.max is not None:
            if self.min > self.max or (self.min == self.max and not (self.min_inclusive and self.max_inclusive)):
                raise ValueError(f"the range from {self.min} to {self.max} holds no number")
        return self

    def contains(self, value: Decimal | int) -> bool:
        if self.min is not None and (value < self.min or (value == self.min and not self.min_inclusive)):
            return False
        if self.max is not None and (value > self.max or (value == self.max and not self.max_inclusive)):
            return False
        return True

    def bounds(self) -> list[Decimal]:
        return [bound for bound in (self.min, self.max) if bound is not None]

    def __str__(self) -> str:
        if self.min is not None and self.max is not None and self.min == self.max:
            return f"= {self.min}"
        low = "" if self.min is None else f"{'>=' if self.min_inclusive else '>'} {self.min}"
        high = "" if self.max is None else f"{'<=' if self.max_inclusive else '<'} {self.max}"
        return " and ".join(part for part in (low, high) if part) or "any"

    @classmethod
    def exactly(cls, value: Decimal | int | str) -> Range:
        return cls(min=Decimal(str(value)), max=Decimal(str(value)))

    @classmethod
    def at_least(cls, value: Decimal | int | str) -> Range:
        return cls(min=Decimal(str(value)))

    @classmethod
    def at_most(cls, value: Decimal | int | str) -> Range:
        return cls(max=Decimal(str(value)))

    @classmethod
    def above(cls, value: Decimal | int | str) -> Range:
        return cls(min=Decimal(str(value)), min_inclusive=False)

    @classmethod
    def below(cls, value: Decimal | int | str) -> Range:
        return cls(max=Decimal(str(value)), max_inclusive=False)


def _meeting(value: str) -> str:
    year, _, month = value.partition("-")
    if not (len(year) == 4 and year.isdigit() and len(month) == 2 and month.isdigit() and 1 <= int(month) <= 12):
        raise ValueError(f"a meeting is named by its year and month, e.g. 2026-06; got {value!r}")
    return value


Meeting = Annotated[str, Field(description="A scheduled FOMC meeting, by the year and month of its decision: 2026-06")]


# --------------------------------------------------------------------------------------------
# The path of the federal funds target range
# --------------------------------------------------------------------------------------------


class FedChange(Model):
    """The change decided at one scheduled meeting, in basis points; a cut is negative, no change is 0."""

    kind: Literal["fed_change"] = "fed_change"
    meeting: Meeting
    bps: Range

    _check = field_validator("meeting")(_meeting)


class FedLevel(Model):
    """The upper bound of the target range, in percent, right after a meeting or at the end of a date."""

    kind: Literal["fed_level"] = "fed_level"
    after_meeting: Meeting | None = None
    on_date: date | None = None
    percent: Range

    @model_validator(mode="after")
    def _one_moment(self) -> FedLevel:
        if (self.after_meeting is None) == (self.on_date is None):
            raise ValueError("give either after_meeting or on_date")
        if self.after_meeting is not None:
            _meeting(self.after_meeting)
        return self


class FedCount(Model):
    """How many rate moves of one kind happen from ``start`` to ``end``, both days included.

    ``what``            cuts, hikes, or changes in either direction
    ``unit``            ``moves``: each decision counts once whatever its size;
                        ``steps_25bp``: a move counts once per 25 bp (a 50 bp cut is two)
    ``larger_than_bps`` count only single moves bigger than this (a "cut of more than 25 bp")
    ``meetings``        ``any``: scheduled meetings and moves between them;
                        ``scheduled``: only scheduled meetings; ``unscheduled``: only moves between them
    """

    kind: Literal["fed_count"] = "fed_count"
    what: Literal["cuts", "hikes", "changes"]
    unit: Literal["moves", "steps_25bp"] = "moves"
    meetings: Literal["any", "scheduled", "unscheduled"] = "any"
    larger_than_bps: int | None = Field(default=None, ge=0)
    start: date
    end: date
    count: Range

    @model_validator(mode="after")
    def _ordered(self) -> FedCount:
        if self.end < self.start:
            raise ValueError("the period ends before it starts")
        return self


class FedTouch(Model):
    """Whether the upper bound of the target range is at or beyond a level at any time in a period."""

    kind: Literal["fed_touch"] = "fed_touch"
    direction: Literal["at_or_above", "at_or_below"]
    percent: Number
    start: date
    end: date


class Decision(Model):
    meeting: Meeting
    move: Literal["cut", "hold", "hike"]

    _check = field_validator("meeting")(_meeting)


class FedSequence(Model):
    """One decision named for each of several scheduled meetings; all of them have to come true."""

    kind: Literal["fed_sequence"] = "fed_sequence"
    decisions: tuple[Decision, ...] = Field(min_length=1)


class FedDissents(Model):
    """How many members vote against the rate decision at one scheduled meeting."""

    kind: Literal["fed_dissents"] = "fed_dissents"
    meeting: Meeting
    count: Range

    _check = field_validator("meeting")(_meeting)


# --------------------------------------------------------------------------------------------
# Any other quantity, named by a key
# --------------------------------------------------------------------------------------------


class Numeric(Model):
    """A number - a score, a yield, a count - falls in a range.

    ``variable`` names the number, with what is measured, by whom and when: two claims are compared
    only when their keys are equal. ``integer`` says the number can only be whole, which is what
    makes "above 74" and "75 or higher" the same set.
    """

    kind: Literal["numeric"] = "numeric"
    variable: str = Field(min_length=1)
    values: Range
    integer: bool = False


class Category(Model):
    """A question with named answers - who wins, who is nominated - comes out as one of ``values``."""

    kind: Literal["category"] = "category"
    variable: str = Field(min_length=1)
    values: tuple[str, ...] = Field(min_length=1)

    @field_validator("values")
    @classmethod
    def _normalised(cls, values: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(sorted({" ".join(value.lower().split()) for value in values}))


class Deadline(Model):
    """An event - someone leaves office, a rule is passed - happens on or before a day."""

    kind: Literal["deadline"] = "deadline"
    event: str = Field(min_length=1)
    by: date


# --------------------------------------------------------------------------------------------
# Combinations, and what cannot be stated
# --------------------------------------------------------------------------------------------


class AllOf(Model):
    """Every part has to come true (a combination market)."""

    kind: Literal["all_of"] = "all_of"
    parts: tuple[Claim, ...] = Field(min_length=2)


class OtherBucket(Model):
    """The "anything else" contract of an event: it pays when none of its sibling contracts does."""

    kind: Literal["other_bucket"] = "other_bucket"


class Unmodelled(Model):
    """The contract pays on something these claims cannot state. It takes part in no relation."""

    kind: Literal["unmodelled"] = "unmodelled"
    reason: str = ""


Claim = Annotated[
    FedChange | FedLevel | FedCount | FedTouch | FedSequence | FedDissents | Numeric | Category | Deadline | AllOf | OtherBucket | Unmodelled,
    Field(discriminator="kind"),
]
AllOf.model_rebuild()

_ADAPTER: TypeAdapter[Claim] = TypeAdapter(Claim)


def parse_claim(data: Any) -> Claim:
    """A claim from its JSON form. Raises ``pydantic.ValidationError`` when it is not one."""
    return _ADAPTER.validate_python(data)


def claim_json(claim: Claim) -> dict[str, Any]:
    return _ADAPTER.dump_python(claim, mode="json", exclude_defaults=False)


def claim_schema() -> dict[str, Any]:
    """The JSON schema of a claim, for a model asked to produce one."""
    return _ADAPTER.json_schema()


def describe(claim: Claim) -> str:
    """A claim in one line of plain words, for reports and review pages."""
    if isinstance(claim, FedChange):
        return f"change at the {claim.meeting} meeting {claim.bps} bp"
    if isinstance(claim, FedLevel):
        moment = f"after the {claim.after_meeting} meeting" if claim.after_meeting else f"at the end of {claim.on_date}"
        return f"upper bound {moment} {claim.percent} %"
    if isinstance(claim, FedCount):
        size = f" of more than {claim.larger_than_bps} bp" if claim.larger_than_bps is not None else ""
        where = {"any": "", "scheduled": " at scheduled meetings", "unscheduled": " between scheduled meetings"}[claim.meetings]
        unit = "" if claim.unit == "moves" else " (counted per 25 bp)"
        return f"number of {claim.what}{size}{where} from {claim.start} to {claim.end}{unit} {claim.count}"
    if isinstance(claim, FedTouch):
        return f"upper bound {'reaches or exceeds' if claim.direction == 'at_or_above' else 'falls to or below'} {claim.percent} % between {claim.start} and {claim.end}"
    if isinstance(claim, FedSequence):
        return "decisions " + ", ".join(f"{step.meeting}: {step.move}" for step in claim.decisions)
    if isinstance(claim, FedDissents):
        return f"dissents at the {claim.meeting} meeting {claim.count}"
    if isinstance(claim, Numeric):
        return f"{claim.variable} {claim.values}"
    if isinstance(claim, Category):
        return f"{claim.variable} is {' or '.join(claim.values)}"
    if isinstance(claim, Deadline):
        return f"{claim.event} by {claim.by}"
    if isinstance(claim, AllOf):
        return " and ".join(f"({describe(part)})" for part in claim.parts)
    if isinstance(claim, OtherBucket):
        return "none of the event's other contracts"
    return f"not modelled: {claim.reason}" if claim.reason else "not modelled"
