"""Every open contract of a topic, as each venue lists it now.

Kalshi is read series by series (the topic is a tag on its series), with a pause between calls:
unauthenticated readers share a small request budget per address, and the worker's own rounds
draw on it too. Polymarket is read as the open events carrying any of the topic's tags.

A venue or a series that cannot be read is reported and left out. Nothing listed there before is
then treated as gone.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from arbscan.agents import fee_sources
from arbscan.agents.topics import Topic
from arbscan.contracts import Venue, rule_text_hash
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import VenueError

_KALSHI_OPEN = {"active", "open"}


@dataclass(frozen=True)
class Listed:
    """One open contract as its venue describes it."""

    venue: Venue
    external_id: str  # Kalshi ticker / Polymarket condition id
    title: str
    event_ref: str | None  # Kalshi event ticker / Polymarket event slug
    event_title: str | None
    series_ref: str | None  # Kalshi series ticker / Polymarket series slug
    family: str | None  # the topic family it belongs to, if any
    outcome_label: str | None
    listed_at: datetime | None
    close_at: datetime | None
    rules: str
    url: str | None
    fee: dict[str, Any]  # the venue's own fee fields for it

    @property
    def rules_hash(self) -> str:
        return rule_text_hash(self.rules)


@dataclass
class Listing:
    venue: Venue
    contracts: list[Listed] = field(default_factory=list)
    groups: int = 0  # Kalshi series / Polymarket events scanned
    events: int = 0
    errors: list[str] = field(default_factory=list)
    unread_series: set[str] = field(default_factory=set)  # Kalshi series that could not be read this time
    failed: bool = False  # nothing of the venue could be read
    series: list[dict[str, Any]] = field(default_factory=list)  # Kalshi: the topic's series as returned
    markets: list[dict[str, Any]] = field(default_factory=list)  # Polymarket: the open markets as returned

    def covers(self, series_ref: str | None) -> bool:
        """Whether this reading can vouch that a contract of that series is no longer listed."""
        return not self.failed and series_ref not in self.unread_series


def _when(value: Any) -> datetime | None:
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _rules(*parts: Any) -> str:
    return "\n\n".join(part.strip() for part in parts if isinstance(part, str) and part.strip())


def read_kalshi(client: kalshi_venue.KalshiClient, topic: Topic, *, pause: float) -> Listing:
    listing = Listing(venue=Venue.KALSHI)
    try:
        listing.series = sorted(client.series_list(category=topic.kalshi_category, tag=topic.kalshi_tag), key=lambda item: item["ticker"])
    except VenueError as error:
        listing.failed = True
        listing.errors.append(f"series of the topic: {error}")
        return listing
    listing.groups = len(listing.series)
    for series in listing.series:
        ticker = series["ticker"]
        family = topic.kalshi_family(ticker)
        try:
            events = client.open_events(ticker)
        except VenueError as error:
            listing.unread_series.add(ticker)
            listing.errors.append(f"series {ticker}: {error}")
            continue
        finally:
            if pause > 0:
                time.sleep(pause)
        listing.events += len(events)
        fee = {"fee_type": series.get("fee_type"), "fee_multiplier": series.get("fee_multiplier")}
        for event in events:
            for market in event.get("markets") or []:
                if market.get("status") not in _KALSHI_OPEN:
                    continue
                listing.contracts.append(
                    Listed(
                        venue=Venue.KALSHI,
                        external_id=market["ticker"],
                        title=market.get("title") or market["ticker"],
                        event_ref=market.get("event_ticker") or event.get("event_ticker"),
                        event_title=event.get("title"),
                        series_ref=ticker,
                        family=family.key if family else None,
                        outcome_label=market.get("yes_sub_title") or market.get("subtitle") or None,
                        listed_at=_when(market.get("open_time")) or _when(market.get("created_time")),
                        close_at=_when(market.get("close_time")),
                        rules=_rules(market.get("rules_primary"), market.get("rules_secondary")),
                        url=f"https://kalshi.com/markets/{ticker.lower()}",
                        fee=fee,
                    )
                )
    if listing.series and len(listing.unread_series) == len(listing.series):
        listing.failed = True
    return listing


def read_polymarket(client: polymarket_venue.PolymarketClient, topic: Topic) -> Listing:
    listing = Listing(venue=Venue.POLYMARKET)
    by_slug: dict[str, dict[str, Any]] = {}
    for tag in topic.polymarket_tags:
        try:
            for event in client.open_events(tag_slug=tag):
                by_slug.setdefault(event.get("slug") or str(event.get("id")), event)
        except VenueError as error:
            # Without one of the tags the listing has holes, and a hole would read as contracts delisted.
            listing.failed = True
            listing.errors.append(f"events tagged {tag}: {error}")
            return listing
    events = [by_slug[slug] for slug in sorted(by_slug)]
    listing.groups = listing.events = len(events)
    for event in events:
        slugs = tuple(item.get("slug") for item in event.get("series") or [] if item.get("slug"))
        family = topic.polymarket_family(slugs, event.get("title"))
        slug = event.get("slug")
        for market in event.get("markets") or []:
            if market.get("closed") or not market.get("active") or not market.get("conditionId"):
                continue
            listing.markets.append(market)
            listing.contracts.append(
                Listed(
                    venue=Venue.POLYMARKET,
                    external_id=market["conditionId"],
                    title=market.get("question") or market["conditionId"],
                    event_ref=slug,
                    event_title=event.get("title"),
                    series_ref=slugs[0] if slugs else None,
                    family=family.key if family else None,
                    outcome_label=market.get("groupItemTitle") or None,
                    listed_at=_when(market.get("createdAt")) or _when(market.get("startDate")),
                    close_at=_when(market.get("endDate")),
                    rules=_rules(market.get("description")),
                    url=f"https://polymarket.com/event/{slug}" if slug else None,
                    fee=fee_sources.polymarket_fee_fields(market),
                )
            )
    return listing
