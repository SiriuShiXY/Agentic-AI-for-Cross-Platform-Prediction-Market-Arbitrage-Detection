#!/usr/bin/env python3
"""What the Fed has already decided, read from how Kalshi settled its own contracts.

A relation between a contract about one meeting and one about a whole year depends on what has
happened so far. This writes that history to a file, so that the backtest of a past window can
rebuild the Fed as it stood on any day without asking the venue again. The reading itself is
``arbscan.relations.fed_history``, the same code the Seeker uses on a live run.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/fed_history.py --out /Volumes/T7/data/seeker_eval/universe/fed_history.json
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timezone
from pathlib import Path

from arbscan.relations import fed_history
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues.http import JsonHttp


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--since", default="2025-01-01", help="first decision day to read")
    parser.add_argument("--pause", type=float, default=0.7, help="seconds between Kalshi calls")
    args = parser.parse_args()
    http = JsonHttp(timeout=30.0, attempts=5, backoff=2.0)
    try:
        history = fed_history.read(http, kalshi_venue.DEFAULT_BASE, since=date.fromisoformat(args.since), pause=args.pause)
    finally:
        http.close()
    args.out.write_text(json.dumps({"read_at": datetime.now(timezone.utc).isoformat(), **history.as_json()}, indent=2) + "\n")
    for meeting in history.meetings:
        print(f"{meeting.day}  level after {meeting.level_after}  change {meeting.change_bps}  decision {meeting.decision}")
    for problem in history.problems:
        print("PROBLEM:", problem)
    return 0


if __name__ == "__main__":
    sys.exit(main())
