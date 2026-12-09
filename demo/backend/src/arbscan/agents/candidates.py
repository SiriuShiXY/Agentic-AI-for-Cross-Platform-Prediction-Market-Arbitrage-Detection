"""Which pending pairs the Watchlist lists under "Candidates awaiting review".

Discovery's name matcher proposes a pair for every Fed-decision outcome both venues list, as soon
as the worker starts. So by default (``WATCHLIST_CANDIDATES=matcher``) the list is full from the
first minute.

With ``WATCHLIST_CANDIDATES=seeker`` the Seeker feeds the list instead. A name-matched pair is
listed only once the Seeker's newest run over the live markets (``make seeker-live``, stored as
``fed-live``) has read both rule texts and found that the two contracts pay in exactly the same
cases. The list is empty before that run, fills while it reads, and starts empty again with the
next run.

Only what the list shows changes. No pair is written or deleted here: the name-matched pairs stay
stored, the worker keeps pricing them and the Live page keeps showing them (unless
``LIVE_PAIRS=approved`` keeps that page to approved pairs, see ``arbscan.api.ticker``). A pair a
person has approved or rejected is never held back, and neither is one proposed through the
"Ask the Seeker" box or by hand.

``clear`` (``make seeker-clear``) empties the list without a new run: it marks the newest run as
no longer feeding it. The run itself is kept.

    python -m arbscan.agents.candidates          # what feeds the list now
    python -m arbscan.agents.candidates clear    # empty it until the Seeker's next run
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
from arbscan.db.models import AgentRunRow

MATCHER, SEEKER = "matcher", "seeker"  # the values of WATCHLIST_CANDIDATES
RUN_NAME = "fed-live"  # what `python -m arbscan.agents.rules_seeker --source live` stores its runs under
HELD_BACK = "RULE_BASED"  # the source of the pairs the name matcher proposes: the only ones ever held back
CLEARED_AT = "candidates_cleared_at"  # in a run's report: when `clear` took it off the list
LAST_ITEM_AT = "last_item_at"  # in a run's report: when its latest item was answered
STALE = timedelta(minutes=15)  # a running run that kept nothing for this long has stopped (one item may take ten minutes)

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

    def shows(self, source: str, kalshi_id: str, polymarket_id: str) -> bool:
        """Whether a pending pair is listed."""
        if self.mode != SEEKER or source != HELD_BACK:
            return True
        return self.state in (RUNNING, STOPPED, FINISHED) and (kalshi_id, polymarket_id) in self.same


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
        return Feed(mode=SEEKER, state=CLEARED, cleared_at=cleared, **counted)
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


def clear(session: Session, now: datetime) -> Feed:
    """Take the Seeker's newest run over the live markets off the list. Returns what fed the list before."""
    newest = _newest_id(session)
    if newest is None:
        return Feed(mode=SEEKER, state=NONE)
    run = session.get(AgentRunRow, newest, with_for_update=True)  # a run in progress writes its report too
    before = of_run(run, now)
    if before.state != CLEARED:
        run.report[CLEARED_AT] = now.isoformat()
        flag_modified(run, "report")
    return before


def _words(found: Feed) -> str:
    """What feeds the list, for the command line."""
    if found.state == ALL:
        return "every pending pair (WATCHLIST_CANDIDATES is not 'seeker')"
    if found.state == NONE:
        return "empty, because the Seeker has not read the live markets yet (make seeker-live)"
    started = f"{found.run.started_at:%Y-%m-%d %H:%M} UTC"
    counts = f"{found.read} of {found.contracts} Kalshi contracts answered, {len(found.same)} read as the same as a Polymarket contract"
    if found.failed:
        counts += f", {found.failed} not answered ({found.problem or 'no reason kept'})"
    if found.state == CLEARED:
        return f"empty, because the Seeker's run of {started} was taken off the list at {found.cleared_at:%Y-%m-%d %H:%M} UTC ({counts})"
    state = {RUNNING: "is reading now", STOPPED: "stopped before the end", FINISHED: "has finished"}[found.state]
    return f"fed by the Seeker's run of {started}, which {state} ({counts})"


def main(argv: list[str] | None = None) -> int:
    from arbscan.db.session import session_scope

    parser = argparse.ArgumentParser(prog="python -m arbscan.agents.candidates", description=__doc__.split("\n\n")[0])
    parser.add_argument("action", nargs="?", choices=("show", "clear"), default="show")
    args = parser.parse_args(argv)
    now = datetime.now(timezone.utc)
    with session_scope() as session:
        if args.action == "show":
            print("Candidates awaiting review: " + _words(feed(session, now)) + ".")
            return 0
        before = clear(session, now)
    if before.state == NONE:
        print("Nothing to clear: the Seeker has not read the live markets yet, so it lists no candidates.")
    elif before.state == CLEARED:
        print(f"Already cleared at {before.cleared_at:%Y-%m-%d %H:%M} UTC. The Seeker's next run fills the list again (make seeker-live).")
    else:
        print(
            f"Cleared: the Seeker's run of {before.run.started_at:%Y-%m-%d %H:%M} UTC ({len(before.same)} read as the same) no longer feeds the list. "
            "The run, every pair and every decision are kept. The Seeker's next run fills the list again (make seeker-live)."
        )
    if mode() != SEEKER:
        print("Note: WATCHLIST_CANDIDATES is not 'seeker', so the Watchlist lists every pending pair whatever the Seeker read.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
