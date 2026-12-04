"""Candidate pairs for the Fed-decision theme.

Both venues list one event per FOMC meeting, split into the same five buckets:

    Kalshi (KXFEDDECISION-<yy><MON>-...)     Polymarket ("Fed decision in <month>?")
    C26  Cut >25bps                          50+ bps decrease
    C25  Cut 25bps                           25 bps decrease
    H0   Fed maintains rate                  No change
    H25  Hike 25bps                          25 bps increase
    H26  Hike >25bps                         50+ bps increase

This matcher pairs markets of the same meeting and the same bucket by reading the Kalshi ticker
and the Polymarket question. It looks at names only - it does not read the rules - so every pair
it proposes is a candidate for a person to review, with the points worth checking attached.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from arbscan.contracts import NormalizedMarket, Venue

Move = Literal["CUT", "HOLD", "HIKE"]
Size = Literal["NONE", "25", "OVER_25"]

_MONTHS = {
    "JAN": 1, "FEB": 2, "MAR": 3, "APR": 4, "MAY": 5, "JUN": 6,
    "JUL": 7, "AUG": 8, "SEP": 9, "OCT": 10, "NOV": 11, "DEC": 12,
}  # fmt: skip
_MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]

_KALSHI_TICKER = re.compile(r"^KXFEDDECISION-(\d{2})([A-Z]{3})-([CH])(\d+)$")
_POLYMARKET_MOVE = re.compile(r"\b(decrease|increase) interest rates by (\d+)(\+)? bps after the (\w+) (\d{4}) meeting", re.IGNORECASE)
_POLYMARKET_HOLD = re.compile(r"\bno change in fed interest rates after the (\w+) (\d{4}) meeting", re.IGNORECASE)


@dataclass(frozen=True)
class FedBucket:
    year: int
    month: int
    move: Move
    size: Size

    @property
    def meeting(self) -> str:
        return f"{_MONTH_NAMES[self.month - 1]} {self.year}"

    @property
    def label(self) -> str:
        if self.move == "HOLD":
            return "no change"
        verb = "cut" if self.move == "CUT" else "hike"
        return f"{verb} of exactly 25 bps" if self.size == "25" else f"{verb} of more than 25 bps"


@dataclass(frozen=True)
class PairSuggestion:
    kalshi: NormalizedMarket
    polymarket: NormalizedMarket
    bucket: FedBucket

    @property
    def details(self) -> dict:
        """Why the pair was proposed and what a reviewer should check; stored with the candidate."""
        checks = [
            "Matched by name only: same meeting and same bucket. Compare the two rule texts before approving.",
            "Check how each venue treats a move that is not a multiple of 25 bps, and a meeting that is cancelled or postponed.",
        ]
        if self.bucket.size == "OVER_25":
            checks.insert(1, "Kalshi's bucket is \">25bps\" and Polymarket's is \"50+ bps\": they agree only if moves come in 25 bp steps.")
        return {
            "matcher": "fed-decision-v1",
            "meeting": self.bucket.meeting,
            "bucket": self.bucket.label,
            "kalshi_label": self.kalshi.outcome_label,
            "polymarket_label": self.polymarket.outcome_label,
            "checks": checks,
        }


def _month_number(name: str) -> int | None:
    return _MONTHS.get(name[:3].upper())


def kalshi_bucket(market: NormalizedMarket) -> FedBucket | None:
    match = _KALSHI_TICKER.match(market.external_id)
    if match is None:
        return None
    year, month_code, kind, number = match.groups()
    month = _MONTHS.get(month_code)
    if month is None:
        return None
    if number == "0":
        move, size = "HOLD", "NONE"
    elif number == "25":
        move, size = ("CUT" if kind == "C" else "HIKE"), "25"
    elif number == "26":
        move, size = ("CUT" if kind == "C" else "HIKE"), "OVER_25"
    else:
        return None
    return FedBucket(year=2000 + int(year), month=month, move=move, size=size)


def polymarket_bucket(market: NormalizedMarket) -> FedBucket | None:
    hold = _POLYMARKET_HOLD.search(market.title)
    if hold is not None:
        month = _month_number(hold.group(1))
        return FedBucket(year=int(hold.group(2)), month=month, move="HOLD", size="NONE") if month else None
    move = _POLYMARKET_MOVE.search(market.title)
    if move is None:
        return None
    direction, amount, plus, month_name, year = move.groups()
    month = _month_number(month_name)
    if month is None:
        return None
    if amount == "25" and not plus:
        size: Size = "25"
    elif amount == "50" and plus:
        size = "OVER_25"
    else:
        return None
    return FedBucket(year=int(year), month=month, move="CUT" if direction.lower() == "decrease" else "HIKE", size=size)


def suggest_pairs(markets: Iterable[NormalizedMarket]) -> list[PairSuggestion]:
    """One suggestion per (meeting, bucket) that exists on both venues."""
    kalshi: dict[FedBucket, NormalizedMarket] = {}
    polymarket: dict[FedBucket, NormalizedMarket] = {}
    for market in markets:
        if market.venue is Venue.KALSHI:
            bucket = kalshi_bucket(market)
            if bucket is not None:
                kalshi[bucket] = market
        else:
            bucket = polymarket_bucket(market)
            if bucket is not None:
                polymarket[bucket] = market
    shared = sorted(kalshi.keys() & polymarket.keys(), key=lambda b: (b.year, b.month, b.move, b.size))
    return [PairSuggestion(kalshi=kalshi[bucket], polymarket=polymarket[bucket], bucket=bucket) for bucket in shared]
