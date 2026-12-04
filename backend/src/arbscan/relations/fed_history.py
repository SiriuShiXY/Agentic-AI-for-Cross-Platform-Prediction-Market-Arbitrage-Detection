"""What the Fed has already decided, read from how Kalshi settled its own contracts.

A relation between a contract about one meeting and one about a whole year depends on what has
happened so far: how many cuts are already in, where the rate stands. Nothing here is typed in by
hand. Two settled Kalshi series give it:

    KXFEDDECISION-<yy><MON>   the bucket that resolved Yes names each decision
    KXFED-<yy><MON>           the highest "above x%" that resolved Yes pins the level after it

The size of a move is the difference between consecutive levels, so a 50 bp move is not mistaken
for 25. A level that moves while the decision settled as "no change" is an unscheduled move (or a
settlement to look at) and is reported as a problem, never smoothed over.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any

from arbscan.relations.world import FedWorld, RateMove
from arbscan.venues.http import JsonHttp

DECISION_SERIES, LEVEL_SERIES = "KXFEDDECISION", "KXFED"


@dataclass
class Meeting:
    day: date
    decision: str | None = None  # the label of the bucket that resolved Yes
    level_after: Decimal | None = None  # upper bound of the target range after the meeting, percent
    change_bps: int | None = None


@dataclass
class History:
    meetings: list[Meeting] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)

    def world(self, as_of: date) -> FedWorld:
        """The rate path as it stood at the start of ``as_of``. Raises ``ValueError`` when the settlements do not pin it down."""
        moves: list[RateMove] = []
        level: Decimal | None = None
        settled = [meeting for meeting in self.meetings if meeting.day < as_of]
        for meeting in settled:
            change = meeting.change_bps
            if change is None and meeting.decision is not None and _direction(meeting.decision) == 0:
                change = 0
            if change is None:
                if level is None:
                    continue  # before the first meeting whose level is known: outside the history
                raise ValueError(f"the decision of {meeting.day} is not known from the settlements")
            if change:
                moves.append(RateMove(meeting.day, change, scheduled=True))
            level = meeting.level_after if meeting.level_after is not None else level
        if level is None:
            raise ValueError(f"no settled level before {as_of}")
        known = [meeting.day for meeting in settled if meeting.change_bps is not None or (meeting.decision is not None and _direction(meeting.decision) == 0)]
        return FedWorld(as_of=as_of, level_bps=int(level * 100), history=tuple(moves), history_from=date(known[0].year, 1, 1) if known else as_of)

    def as_json(self) -> dict[str, Any]:
        return {
            "source": "Kalshi settlements of KXFEDDECISION and KXFED",
            "meetings": [{"day": m.day.isoformat(), "decision": m.decision, "level_after": str(m.level_after) if m.level_after is not None else None, "change_bps": m.change_bps} for m in self.meetings],
            "problems": self.problems,
        }

    @classmethod
    def from_json(cls, data: dict[str, Any]) -> History:
        return cls(
            meetings=[Meeting(day=date.fromisoformat(m["day"]), decision=m.get("decision"), level_after=Decimal(m["level_after"]) if m.get("level_after") else None, change_bps=m.get("change_bps")) for m in data["meetings"]],
            problems=list(data.get("problems") or []),
        )


def _direction(decision: str) -> int:
    text = decision.lower()
    if "maintain" in text or "no change" in text or "hike 0" in text:
        return 0
    return -1 if "cut" in text else 1 if "hike" in text else 0


def _markets(http: JsonHttp, base: str, event_ticker: str, pause: float) -> list[dict[str, Any]]:
    """A settled event's markets: from the archive, or from the live store when it settled recently."""
    for path in ("historical/markets", "markets"):
        found = http.get(f"{base}/{path}", {"event_ticker": event_ticker, "limit": 1000}).get("markets") or []
        time.sleep(pause)
        if found:
            return found
    return []


def read(http: JsonHttp, base: str, *, since: date, pause: float = 0.5, now: datetime | None = None) -> History:
    """Every settled meeting from ``since`` on. Network only; a venue failure raises ``VenueError``."""
    now = now or datetime.now(timezone.utc)
    meetings: dict[date, Meeting] = {}
    for series in (DECISION_SERIES, LEVEL_SERIES):
        events: list[dict[str, Any]] = []
        cursor = ""
        while True:
            page = http.get(f"{base}/events", {"series_ticker": series, "limit": 200, **({"cursor": cursor} if cursor else {})})
            events += page.get("events") or []
            cursor = page.get("cursor") or ""
            time.sleep(pause)
            if not cursor:
                break
        for event in events:
            strike = event.get("strike_date")
            if not strike or datetime.fromisoformat(strike.replace("Z", "+00:00")) >= now or date.fromisoformat(strike[:10]) < since:
                continue
            meeting = meetings.setdefault(date.fromisoformat(strike[:10]), Meeting(day=date.fromisoformat(strike[:10])))
            markets = _markets(http, base, event["event_ticker"], pause)
            if series == DECISION_SERIES:
                yes = [market for market in markets if market.get("result") == "yes"]
                meeting.decision = (yes[0].get("yes_sub_title") or yes[0].get("subtitle")) if len(yes) == 1 else None
            else:
                above = sorted(Decimal(str(market["floor_strike"])) for market in markets if market.get("result") == "yes" and market.get("floor_strike") is not None)
                not_above = sorted(Decimal(str(market["floor_strike"])) for market in markets if market.get("result") == "no" and market.get("floor_strike") is not None)
                # The upper bound sits on a 25 bp grid: above x and not above x + 0.25 pins it to x + 0.25.
                if above and not_above and not_above[0] - above[-1] == Decimal("0.25"):
                    meeting.level_after = not_above[0]
    history = History(meetings=[meetings[day] for day in sorted(meetings)])
    for before, after in zip(history.meetings, history.meetings[1:]):
        if before.level_after is None or after.level_after is None:
            continue
        after.change_bps = int((after.level_after - before.level_after) * 100)
        moved = (after.change_bps > 0) - (after.change_bps < 0)
        if after.decision is not None and moved != _direction(after.decision):
            history.problems.append(f"{after.day}: the level moved by {after.change_bps} bp but the decision settled as {after.decision!r} - an unscheduled move, or a settlement to look at")
    return history
