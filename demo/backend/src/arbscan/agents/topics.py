"""Topics: which contracts on each venue the agents look at.

A topic is wider than what the scanner can pair today. The Fed topic covers every Fed-tagged
contract on both venues; inside it, a *family* is a set of contracts that are listed the same way
on both venues and that a matcher can pair by name (``arbscan.pairing``). Contracts outside every
family are still watched and handed on, so that a new kind of contract does not go unnoticed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue


@dataclass(frozen=True)
class Family:
    key: str
    title: str
    kalshi_series: tuple[str, ...]  # series tickers
    polymarket_series: tuple[str, ...]  # series slugs
    polymarket_event_title: re.Pattern[str]  # which events of those series belong
    matcher: str | None  # the name matcher that pairs it, if there is one

    def has_kalshi(self, series_ticker: str | None) -> bool:
        return series_ticker in self.kalshi_series

    def has_polymarket(self, series_slugs: tuple[str, ...], event_title: str | None) -> bool:
        return any(slug in self.polymarket_series for slug in series_slugs) and bool(self.polymarket_event_title.match(event_title or ""))


@dataclass(frozen=True)
class Topic:
    key: str
    title: str
    kalshi_category: str
    kalshi_tag: str  # Kalshi tags its series
    polymarket_tags: tuple[str, ...]  # Polymarket tags its events; an event under any of these belongs
    families: tuple[Family, ...]

    def kalshi_family(self, series_ticker: str | None) -> Family | None:
        return next((family for family in self.families if family.has_kalshi(series_ticker)), None)

    def polymarket_family(self, series_slugs: tuple[str, ...], event_title: str | None) -> Family | None:
        return next((family for family in self.families if family.has_polymarket(series_slugs, event_title)), None)

    def family(self, key: str | None) -> Family | None:
        return next((family for family in self.families if family.key == key), None)


FED_DECISION = Family(
    key="fed-decision",
    title="Fed decision by meeting",
    kalshi_series=(kalshi_venue.FED_DECISION_SERIES,),
    polymarket_series=(polymarket_venue.FED_SERIES_SLUG,),
    polymarket_event_title=re.compile(r"^fed decision in \w+\?$", re.IGNORECASE),
    matcher="fed-decision-v1",
)

FED = Topic(
    key="fed",
    title="Federal Reserve",
    kalshi_category="Economics",
    kalshi_tag="Fed",
    # "fed-rates" adds the Treasury-yield events, which Kalshi's Fed tag covers too.
    polymarket_tags=("fed", "fed-rates"),
    families=(FED_DECISION,),
)

TOPICS: dict[str, Topic] = {FED.key: FED}


def topic(key: str) -> Topic:
    try:
        return TOPICS[key]
    except KeyError:
        raise ValueError(f"unknown topic {key!r}; known topics: {', '.join(sorted(TOPICS))}") from None
