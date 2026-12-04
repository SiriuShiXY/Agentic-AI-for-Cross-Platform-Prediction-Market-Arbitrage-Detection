"""Summarise what a live recorder stored (REST or websocket): coverage, gaps, change rates, an example book.

Usage:
  python scripts/live_report.py [--db-url URL] [--source kalshi_ws] [--example KXFEDDECISION-26DEC-H25]
Writes data/kalshi_live_report_<UTC time>.json and prints it.
"""
import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from sqlalchemy import create_engine  # noqa: E402

from kalshi_live.report import latest_book, sources_in, summarize  # noqa: E402
from run_live import env_value  # noqa: E402  (same folder as this script)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db-url")
    ap.add_argument("--source", help="kalshi_rest or kalshi_ws; default: the only source in the database")
    ap.add_argument("--example", help="market whose latest YES book to include; default: most active")
    args = ap.parse_args()
    db_url = args.db_url or env_value("DATABASE_URL") or f"sqlite:///{ROOT / 'data' / 'kalshi_live.sqlite'}"
    engine = create_engine(db_url)

    source = args.source
    if not source:
        found = sources_in(engine)
        if len(found) != 1:
            sys.exit(f"database has sources {found}; pick one with --source")
        source = found[0]
    rep = summarize(engine, source)
    if "error" not in rep:
        ex = args.example or (rep["most_active_markets"][0]["market_id"] if rep["most_active_markets"] else None)
        rep["example_latest_yes_book"] = latest_book(engine, ex, source=source) if ex else None
        for k in ("first_round_ms", "last_round_ms"):
            rep[k.replace("_ms", "_utc")] = datetime.fromtimestamp(rep[k] / 1000, timezone.utc).isoformat(timespec="seconds")
        if db_url.startswith("sqlite:///"):
            rep["db_size_mb"] = round(Path(db_url[len("sqlite:///"):]).stat().st_size / 1e6, 2)

    out = ROOT / "data" / f"kalshi_live_report_{datetime.now(timezone.utc):%Y%m%dT%H%M%S}.json"
    out.parent.mkdir(exist_ok=True)
    out.write_text(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    print(json.dumps(rep, indent=2, ensure_ascii=False, default=str))
    print(f"\nwrote {out}")


if __name__ == "__main__":
    main()
