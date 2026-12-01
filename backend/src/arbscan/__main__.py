"""Command line: ``python -m arbscan <command>``.

    seed <fixture.json>     import a frozen sample (markets, rules, pair, verdict, books, a PENDING run)
    evaluate [--run-id ID]  price every PENDING run, or one run by id
    verify [...]            check that database, API and rendered pages agree
    urls [...]              print the page and API addresses of the latest completed run
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from arbscan.contracts import RunStatus
from arbscan.db.models import EvaluationRow, ScanRunRow
from arbscan.db.session import session_scope
from arbscan.evaluator import evaluate_runs
from arbscan.fixtures import seed_fixture
from arbscan.verify import run_checks


def _seed(args: argparse.Namespace) -> int:
    with session_scope() as session:
        report = seed_fixture(session, args.fixture)
    added = " · ".join(f"{table} {count}" for table, count in report.inserted.items())
    print(f"Imported fixture {report.fixture_id}  [{report.data_origin}]")
    print(f"  input revision  {report.input_revision}")
    print(f"  run             {report.run_id}")
    print(f"  rows added      {added}")
    if not any(report.inserted.values()):
        print("  (everything was already in the database)")
    return 0


def _evaluate(args: argparse.Namespace) -> int:
    with session_scope() as session:
        reports = evaluate_runs(session, args.run_id)
    if not reports:
        print("No pending runs.")
        return 0
    for report in reports:
        print(f"Run {report.run_id}  [{report.mode} · {report.data_origin}]  {report.pairs} pair(s), {len(report.results)} evaluation(s)")
        for result in report.results:
            line = f"  {result.direction:<26} {result.status:<26}"
            if result.gross_spread is not None:
                line += f" gross spread {result.gross_spread}"
            if result.net_profit is not None:
                line += (
                    f" · position {result.position_qty} · cost {result.kalshi_cost} + {result.polymarket_cost}"
                    f" · fees {result.total_fees} · net profit {result.net_profit}"
                )
            if result.reason_codes:
                line += f" · {', '.join(result.reason_codes)}"
            print(line)
    return 0


def _verify(args: argparse.Namespace) -> int:
    with session_scope() as session:
        ok = run_checks(session, api_url=args.api_url, web_url=args.web_url, fixture_path=args.fixture, run_id=args.run_id)
    return 0 if ok else 1


def _urls(args: argparse.Namespace) -> int:
    web, api = args.web_base.rstrip("/"), args.api_base.rstrip("/")
    with session_scope() as session:
        run = session.scalars(
            select(ScanRunRow).where(ScanRunRow.status == RunStatus.COMPLETED.value).order_by(ScanRunRow.finished_at.desc()).limit(1)
        ).first()
        if run is None:
            print("No completed run yet.")
            return 1
        evaluations = session.scalars(
            select(EvaluationRow).where(EvaluationRow.run_id == run.id).order_by(EvaluationRow.net_profit.desc().nulls_last(), EvaluationRow.direction.desc())
        ).all()
        print(f"Scanner      {web}/")
        for evaluation in evaluations:
            print(f"Pair Detail  {web}/runs/{run.id}/evaluations/{evaluation.id}   ({evaluation.direction} · {evaluation.status})")
        print(f"API          {api}/api/runs   (docs: {api}/docs)")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m arbscan", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = parser.add_subparsers(dest="command", required=True)

    seed = commands.add_parser("seed", help="import a frozen sample")
    seed.add_argument("fixture", type=Path)
    seed.set_defaults(handler=_seed)

    evaluate = commands.add_parser("evaluate", help="price pending runs")
    evaluate.add_argument("--run-id", type=UUID, default=None)
    evaluate.set_defaults(handler=_evaluate)

    verify = commands.add_parser("verify", help="check that database, API and pages agree")
    verify.add_argument("--fixture", type=Path, default=None, help="also require the fixture's expected values")
    verify.add_argument("--run-id", type=UUID, default=None, help="default: the most recently completed run")
    verify.add_argument("--api-url", default=os.environ.get("API_URL", "http://api:8000"))
    verify.add_argument("--web-url", default=os.environ.get("WEB_URL", "http://web:3000"))
    verify.set_defaults(handler=_verify)

    urls = commands.add_parser("urls", help="print page and API addresses of the latest completed run")
    urls.add_argument("--web-base", default="http://localhost:3000", help="address of the web app as seen from the browser")
    urls.add_argument("--api-base", default="http://localhost:8000", help="address of the API as seen from the host")
    urls.set_defaults(handler=_urls)

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
