"""Which pending pairs the Watchlist lists under "Candidates awaiting review".

Discovery's name matcher proposes a pair for every Fed-decision outcome both venues list, as soon
as the worker starts. So by default (``WATCHLIST_CANDIDATES=matcher``) the list is full from the
first minute.

With ``WATCHLIST_CANDIDATES=seeker`` the Seeker feeds the list instead, in two ways:

- its newest run over the live markets (``make seeker-live``, stored as ``fed-live``): a pair is
  listed once that run has read both rule texts and found that the two contracts pay in exactly
  the same cases;
- the "Ask the Seeker" box: a pair the box adds is listed from that moment
  (``arbscan.agents.propose`` stamps it), whether the pair was stored before or not.

The list is empty before either, fills while the run reads or the box is asked, and starts empty
again with the next run. ``clear`` (``make seeker-clear``) empties it without a new run: it marks
the newest run with the moment, and what was listed before that moment is off the list - the
run's own pairs and the ones added through the box. The run itself is kept.

``clear`` also takes every rejection back, so that a pair someone rejected can be found and listed
again (a rejected pair is not scanned, and neither a run nor the box lists it). Each one is
recorded like a person's "Back to awaiting review": a new verdict under the name of the command,
with the rejection kept in the pair's review history. Approved pairs are left as they are, and a
new run does not take rejections back: only ``clear`` does.

Only what the list shows changes. No pair is written or deleted here: the pairs stay stored, the
worker keeps pricing the open ones and the Live page keeps showing them (unless
``LIVE_PAIRS=approved`` keeps that page to approved pairs, see ``arbscan.api.ticker``). A pair a
person has approved or rejected is never held back, and neither is one proposed by hand. A pair
that code proposed without being asked - the name matcher's, or one the Seeker's run over the
listing stored by itself - is held back until one of the two ways above lists it.

    python -m arbscan.agents.candidates          # what feeds the list now
    python -m arbscan.agents.candidates clear    # empty it until the Seeker's next run or the next pair the box adds
    python -m arbscan.agents.candidates clear --keep-rejected   # the same, leaving rejected pairs rejected
"""

from __future__ import annotations

import argparse
import os
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session
from sqlalchemy.orm.attributes import flag_modified

from arbscan.agents import seeker
from arbscan.agents.report import AgentStatus
from arbscan.contracts import DataOrigin, ReviewDecision, ReviewStatus
from arbscan.db.models import AgentRunRow, CandidatePairRow
from arbscan.review import ReviewError, current_status, review_pair

MATCHER, SEEKER = "matcher", "seeker"  # the values of WATCHLIST_CANDIDATES
RUN_NAME = "fed-live"  # what `python -m arbscan.agents.rules_seeker --source live` stores its runs under
HELD_BACK = "RULE_BASED"  # the source of the pairs the name matcher proposes: held back until the Seeker puts them forward
BY_SEEKER = "SEEKER"  # the source of a pair the Seeker created: through the box, or as a listing run's own proposal
ASKED_AT = "asked_at"  # in a pair's suggestion: when the "Ask the Seeker" box last put it on the list
THROUGH_DESK = ("asked_through", "desk")  # in a pair's suggestion: the box created it (arbscan.agents.propose.pair_note)
CLEARED_AT = "candidates_cleared_at"  # in a run's report: when `clear` last emptied the list
LAST_ITEM_AT = "last_item_at"  # in a run's report: when its latest item was answered
STALE = timedelta(minutes=15)  # a running run that kept nothing for this long has stopped (one item may take ten minutes)
RELEASED_BY = "make seeker-clear"  # the name a released rejection is recorded under, in the pair's review history
RELEASE_NOTE = "Rejection taken back when the candidates list was emptied, so the pair can be found again. Not a review of the rules."

# What the list is fed by right now.
ALL = "all"  # matcher mode: every pending pair
NONE = "none"  # the Seeker has not read the live markets yet
CLEARED = "cleared"  # its newest run was taken off the list
RUNNING = "running"  # it is reading now
STOPPED = "stopped"  # its newest run stopped before the end
FINISHED = "finished"


def mode() -> str:
    return SEEKER if (os.environ.get("WATCHLIST_CANDIDATES") or "").strip().lower() == SEEKER else MATCHER


def read_as_same(report: dict[str, Any] | None) -> set[tuple[str, str]]:
    """(Kalshi ticker, Polymarket condition id) of each pair a run read as paying in exactly the same cases.

    These are the pairs ``rules_seeker.run.recommend`` turns into strict one-to-one equivalences
    when the run ends: the verdict is ``same``, one Polymarket contract carries it, and the agent
    had the rule texts of both sides. They are read from the items' outcomes, which are kept as
    each item is answered, so the list can fill while the run is still going.
    """
    report = report or {}
    items = report.get("agent_items") or {}
    found = set()
    for key, outcome in (report.get("agent_results") or {}).items():
        numbers = outcome.get("polymarket_ids") or []
        if outcome.get("verdict") != "same" or len(numbers) != 1 or outcome.get("basis") != "rules":
            continue
        contract = ((items.get(key) or {}).get("polymarket_ids") or {}).get(str(numbers[0]))
        if contract:
            found.add((key, contract))
    return found


def _short(error: Any) -> str | None:
    """Why an item was not answered, without what follows the first colon (a provider repeats part of the key there)."""
    text = str(error or "").strip()
    return text.split(": ")[0][:120] or None


def _moment(text: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text))
    except ValueError:
        return None


def put_forward_at(source: str, suggestion: dict[str, Any] | None, created_at: datetime | None) -> datetime | None:
    """When the "Ask the Seeker" box last put a pair on the list, or None when it never did.

    That is the stamp ``arbscan.agents.propose`` leaves (``ASKED_AT``); for a pair the box created
    before stamps were kept, the moment it was created.
    """
    suggestion = suggestion or {}
    stamp = suggestion.get(ASKED_AT)
    if stamp and _moment(stamp) is not None:
        return _moment(stamp)
    return created_at if source == BY_SEEKER and suggestion.get(THROUGH_DESK[0]) == THROUGH_DESK[1] else None


@dataclass
class Feed:
    """What the list is fed by, as of one moment."""

    mode: str
    state: str
    run: AgentRunRow | None = None
    contracts: int = 0  # Kalshi contracts the run was given
    read: int = 0  # of which the agent has answered
    failed: int = 0  # of which did not complete
    problem: str | None = None  # why, for the first of them
    same: set[tuple[str, str]] = field(default_factory=set)  # what the run read as the same so far
    cleared_at: datetime | None = None
    emptied_at: datetime | None = None  # when the list last started empty: the run's start, or the last `clear`

    def shows(self, source: str, kalshi_id: str, polymarket_id: str, put_forward: datetime | None = None) -> bool:
        """Whether a pending pair is listed. ``put_forward``: see ``put_forward_at``."""
        if self.mode != SEEKER:
            return True
        if self.state in (RUNNING, STOPPED, FINISHED) and (kalshi_id, polymarket_id) in self.same:
            return True
        if put_forward is not None:  # through the box: listed until the list is emptied again
            return self.emptied_at is None or put_forward > self.emptied_at
        return source not in (HELD_BACK, BY_SEEKER)  # proposed by code and never asked for: held back


def of_run(run: AgentRunRow | None, now: datetime) -> Feed:
    """The feed of seeker mode, given the Seeker's newest run over the live markets (or none)."""
    if run is None:
        return Feed(mode=SEEKER, state=NONE)
    report = run.report or {}
    results = report.get("agent_results") or {}
    unanswered = [result for result in results.values() if result.get("job") != "completed"]
    counted = {
        "run": run,
        "contracts": len(report.get("agent_items") or {}),
        "read": len(results),
        "failed": len(unanswered),
        "problem": next((short for short in (_short(result.get("error")) for result in unanswered) if short), None),
        "same": read_as_same(report),
    }
    cleared = _moment(report.get(CLEARED_AT)) if report.get(CLEARED_AT) else None
    if cleared is not None:
        return Feed(mode=SEEKER, state=CLEARED, cleared_at=cleared, emptied_at=cleared, **counted)
    counted["emptied_at"] = run.started_at
    if run.status != AgentStatus.RUNNING.value:
        return Feed(mode=SEEKER, state=FINISHED, **counted)
    latest = max(filter(None, (run.started_at, _moment(report.get(LAST_ITEM_AT)))))
    return Feed(mode=SEEKER, state=STOPPED if now - latest > STALE else RUNNING, **counted)


def _newest_id(session: Session) -> Any:
    return session.scalars(
        select(AgentRunRow.id).where(AgentRunRow.agent == seeker.AGENT, AgentRunRow.topic == RUN_NAME).order_by(AgentRunRow.started_at.desc()).limit(1)
    ).first()


def feed(session: Session, now: datetime) -> Feed:
    if mode() != SEEKER:
        return Feed(mode=MATCHER, state=ALL)
    newest = _newest_id(session)
    return of_run(session.get(AgentRunRow, newest) if newest is not None else None, now)


def release_rejected(session: Session, now: datetime) -> int:
    """Take the rejection of every pair on the Watchlist back; returns how many pairs that was.

    A released pair waits for review again: the worker scans it, and the Seeker's next run or the
    box can list it. Nothing is deleted: the release is one more verdict (``arbscan.review``), and
    the rejection stays in the pair's history. The sample's pairs are not on the Watchlist and are
    left alone.
    """
    released = 0
    for pair in session.scalars(select(CandidatePairRow)).all():
        if any(market.data_origin != DataOrigin.LIVE.value for market in (pair.kalshi_market, pair.polymarket_market)):
            continue
        if current_status(session, pair, now) is not ReviewStatus.REJECTED:
            continue
        try:
            review_pair(session, pair.id, ReviewDecision.RESET, reviewer=RELEASED_BY, note=RELEASE_NOTE, now=now)
        except ReviewError:  # no rule text on one side any more: nothing a verdict could be recorded for
            continue
        released += 1
    return released


@dataclass
class Cleared:
    """What ``clear`` did."""

    before: Feed  # what fed the list until now
    released: int = 0  # rejected pairs that wait for review again


def clear(session: Session, now: datetime, *, release: bool = True) -> Cleared:
    """Empty the list: the Seeker's newest run over the live markets no longer feeds it, and neither does what the box added before now.

    Clearing again moves the mark, so pairs the box added since the last time go too. The mark is
    kept with the newest run: without one there is nothing to keep it with, and the list is not
    emptied. With ``release`` every rejection is taken back as well (``release_rejected``), run or
    no run.
    """
    released = release_rejected(session, now) if release else 0
    newest = _newest_id(session)
    if newest is None:
        return Cleared(Feed(mode=SEEKER, state=NONE), released)
    run = session.get(AgentRunRow, newest, with_for_update=True)  # a run in progress writes its report too
    before = of_run(run, now)
    run.report[CLEARED_AT] = now.isoformat()
    flag_modified(run, "report")
    return Cleared(before, released)


def _words(found: Feed) -> str:
    """What feeds the list, for the command line. Pairs the box added since the list was last emptied are listed besides."""
    if found.state == ALL:
        return "every pending pair (WATCHLIST_CANDIDATES is not 'seeker')"
    if found.state == NONE:
        return "nothing from a run, because the Seeker has not read the live markets yet (make seeker-live)"
    started = f"{found.run.started_at:%Y-%m-%d %H:%M} UTC"
    counts = f"{found.read} of {found.contracts} Kalshi contracts answered, {len(found.same)} read as the same as a Polymarket contract"
    if found.failed:
        counts += f", {found.failed} not answered ({found.problem or 'no reason kept'})"
    if found.state == CLEARED:
        return f"nothing from a run, because the Seeker's run of {started} was taken off the list at {found.cleared_at:%Y-%m-%d %H:%M} UTC ({counts})"
    state = {RUNNING: "is reading now", STOPPED: "stopped before the end", FINISHED: "has finished"}[found.state]
    return f"fed by the Seeker's run of {started}, which {state} ({counts})"


def main(argv: list[str] | None = None) -> int:
    from arbscan.db.session import session_scope

    parser = argparse.ArgumentParser(prog="python -m arbscan.agents.candidates", description=__doc__.split("\n\n")[0])
    parser.add_argument("action", nargs="?", choices=("show", "clear"), default="show")
    parser.add_argument("--keep-rejected", action="store_true", help="with clear: leave rejected pairs rejected")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    with session_scope() as session:
        if args.action == "show":
            found = feed(session, now)
            besides = "" if found.state == ALL else " Pairs added through the \"Ask the Seeker\" box since the list was last emptied are listed too."
            print("Candidates awaiting review: " + _words(found) + "." + besides)
            return 0
        done = clear(session, now, release=not args.keep_rejected)
    before = done.before
    again = "The Seeker's next run fills the list again (make seeker-live), and so does asking in the \"Ask the Seeker\" box."
    if before.state == NONE:
        print(
            "The list was not emptied: the mark is kept with the Seeker's newest run over the live markets, and it has not run yet (make seeker-live). "
            "Pairs added through the box stay listed until then."
        )
    elif before.state == CLEARED:
        print(f"Cleared again (the last time was {before.cleared_at:%Y-%m-%d %H:%M} UTC): pairs added through the box since then are off the list too. " + again)
    else:
        print(
            f"Cleared: the Seeker's run of {before.run.started_at:%Y-%m-%d %H:%M} UTC ({len(before.same)} read as the same) no longer feeds the list, "
            "and pairs added through the box are off it too. The run, every pair and every decision are kept. " + again
        )
    if done.released:
        one = done.released == 1
        print(
            f"Released: {done.released} rejected pair{' waits' if one else 's wait'} for review again, so the Seeker or the box can list {'it' if one else 'them'} again. "
            f"The rejection{'' if one else 's'} stay{'s' if one else ''} in the review history."
        )
    elif not args.keep_rejected:
        print("No pair was rejected, so none was released.")
    if mode() != SEEKER:
        print("Note: WATCHLIST_CANDIDATES is not 'seeker', so the Watchlist lists every pending pair whatever the Seeker read.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
