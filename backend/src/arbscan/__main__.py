"""Command line: ``python -m arbscan <command>``.

    seed <fixture.json>     import a frozen sample (markets, rules, pair, verdict, books, a PENDING run)
    evaluate [--run-id ID]  price every PENDING run, or one run by id
    verify [...]            check that database, API and rendered pages agree
    urls [...]              print the page and API addresses of the latest completed run

Live collection (public market data only; nothing is ever traded):

    discover                read the open Fed-decision markets and propose candidate pairs
    scan                    one round: read the books of every pair not rejected, and price them
    worker                  discover and scan on a schedule until stopped
    rebuild-episodes        recompute the arbitrage episodes from the stored evaluations
    backfill [--days N]     read the venues' history and the order-book archive, and work out the arbitrages of the past

The agents:

    verifier [--no-llm]     check both venues' fee rules and list the topic's contracts; queue what is new for the Seeker

The trading side (simulated: no order is ever sent to a venue):

    executor run ...        run the executor over stored ticks and store what it decided and what its orders got
    executor scenarios ...  the standard set of runs, each printed when it is done (replaces its earlier results)
    executor list           the stored runs
"""

from __future__ import annotations

import argparse
import os
import sys
from dataclasses import replace
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from sqlalchemy import select

from arbscan import executor, ticks
from arbscan.backfill import refresh_until_current
from arbscan.contracts import RunStatus
from arbscan.db.models import EvaluationRow, ScanRunRow
from arbscan.db.session import session_scope
from arbscan.evaluator import evaluate_runs, rebuild_episodes
from arbscan.fixtures import seed_fixture
from arbscan.settings import Settings
from arbscan.verify import run_checks
from arbscan import worker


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
        print(f"Live         {web}/live")
        print(f"Watchlist    {web}/watchlist")
        run = session.scalars(
            select(ScanRunRow)
            .where(ScanRunRow.status == RunStatus.COMPLETED.value, ScanRunRow.mode == args.mode)
            .order_by(ScanRunRow.as_of.desc())
            .limit(1)
        ).first()
        if run is not None:
            evaluations = session.scalars(
                select(EvaluationRow)
                .where(EvaluationRow.run_id == run.id)
                .order_by(EvaluationRow.net_profit.desc().nulls_last(), EvaluationRow.direction.desc())
                .limit(4)
            ).all()
            print(f"Latest {args.mode.lower()} run {run.id}")
            for evaluation in evaluations:
                print(f"Pair Detail  {web}/runs/{run.id}/evaluations/{evaluation.id}   ({evaluation.direction} · {evaluation.status})")
        print(f"API          {api}/api/runs   (docs: {api}/docs)")
    return 0


def _discover(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    http, kalshi, polymarket = worker.clients(settings)
    try:
        report = worker.discover_once(settings, kalshi, polymarket)
    finally:
        http.close()
    print(f"Discovery at {report.at:%Y-%m-%d %H:%M:%S}Z")
    print(f"  markets read    {report.markets_seen}  ({report.markets_new} new)")
    print(f"  rule versions   {report.rule_versions_new} new")
    print(f"  candidate pairs {report.pairs_total}  ({report.pairs_new} new)")
    for error in report.errors:
        print(f"  could not read  {error}")
    return 1 if report.errors else 0


def _scan(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    http, kalshi, polymarket = worker.clients(settings)
    try:
        report = worker.scan_once(settings, kalshi, polymarket)
    finally:
        http.close()
    if report.run_id is None:
        print("No pairs to scan yet - run `discover` first.")
        return 0
    print(f"Scan {report.run_id} at {report.as_of:%Y-%m-%d %H:%M:%S}Z")
    print(f"  pairs           {report.pairs}")
    print(f"  books           {report.books_read} read, {report.books_stored} changed since the last round")
    print(f"  evaluations     {report.evaluations}  ({report.passed} passing)")
    for error in report.errors:
        print(f"  could not read  {error}")
    return 0


def _worker(args: argparse.Namespace) -> int:
    return worker.run_forever(Settings.from_env())


def _rebuild_episodes(args: argparse.Namespace) -> int:
    with session_scope() as session:
        total = rebuild_episodes(session)
    print(f"Rebuilt {total} episode(s) from the stored live evaluations.")
    return 0


def _backfill(args: argparse.Namespace) -> int:
    settings = Settings.from_env()
    if args.no_archive:
        settings = replace(settings, history_archive=False)
    http, kalshi, polymarket = worker.clients(settings, timeout=30.0)
    archive_http, archive = worker.archive_client(settings)
    failed = False
    try:
        for report in refresh_until_current(settings, kalshi, polymarket, archive, days=args.days, full=args.full):
            if report.skipped:
                print(f"Nothing done: {report.skipped}.")
                return 1
            if not report.pairs:
                print("No pairs yet - run `discover` first.")
                return 0
            print(f"History at {report.at:%Y-%m-%d %H:%M:%S}Z: last {report.days} days, priced for up to {report.notional_qty} contracts", flush=True)
            for pair in report.pairs:
                if pair.error:
                    print(f"  {pair.name:<52} could not be refreshed: {pair.error}")
                else:
                    print(
                        f"  {pair.name:<52} {'full read' if pair.full_read else 'extended':<9} {pair.points_read:>6} intervals rebuilt, {pair.points_total:>6} stored, "
                        f"{pair.episodes:>3} past arbitrages ({pair.confirmed} with a fill at an arbitrage price)"
                    )
            print(f"  {worker.history_summary(report)}", flush=True)
            failed = failed or bool(report.errors)
    finally:
        http.close()
        if archive_http is not None:
            archive_http.close()
    return 1 if failed else 0


def _verifier(args: argparse.Namespace) -> int:
    try:
        report = worker.verify_once(Settings.from_env(), use_llm=not args.no_llm)
    except worker.verifier.VerifierBusy as busy:
        print(f"Nothing done: {busy}.")
        return 1
    print(f"Verifier, topic {report.topic_title}, {report.started_at:%Y-%m-%d %H:%M:%S}Z: {report.status.value}")
    print(f"  {report.headline}")
    print("  Fee sources")
    for source in report.sources:
        state = source.state.value.lower().replace("_", " ")
        print(f"    {source.venue.value:<10} {state:<11} {source.title}" + (f"  [{source.error}]" if source.error else f"  ({source.summary})" if source.summary else ""))
    print("  Published fee figures against the scanner's code")
    for anchor in report.anchors:
        print(f"    {anchor.venue.value:<10} {anchor.state:<8} {anchor.what}: page {anchor.published or '-'} | scanner {anchor.scanner or '-'}")
    print("  Listings")
    for item in report.listings:
        if not item.ok:
            print(f"    {item.venue.value:<10} could not be read: {item.error}")
            continue
        families = ", ".join(f"{count} {name}" for name, count in sorted(item.by_family.items()))
        note = "recorded as the baseline" if item.baseline else f"{item.new_total} new, {item.gone_total} no longer listed, {item.rules_changed_total} with changed rules"
        print(f"    {item.venue.value:<10} {item.open_contracts} open contracts in {item.events} events ({families}); {item.paired} already paired; {note}")
        for contract in item.new[:10]:
            print(f"        new: {contract.external_id[:44]:<44} {contract.title[:70]}")
    reasons = ", ".join(f"{count} {reason.lower().replace('_', ' ')}" for reason, count in sorted(report.handoff.queued_by_reason.items()))
    print(f"  Seeker queue: {report.handoff.queued} added" + (f" ({reasons})" if reasons else "") + f", {report.handoff.pending} waiting")
    print(f"  Model review: {report.llm.state.lower().replace('_', ' ')}" + (f" ({report.llm.model})" if report.llm.model else "") + (f" - {report.llm.reason}" if report.llm.reason else ""))
    for verdict in report.llm.fee_rules:
        print(f"    {verdict.venue.value:<10} {verdict.verdict}: {verdict.summary}")
    if report.findings:
        print("  Findings")
        for finding in report.findings:
            print(f"    [{finding.severity.value}] {finding.title}" + (f"\n        {finding.detail}" if finding.detail else ""))
    return 1 if report.status.value == "FAILED" else 0


def _moment(text: str) -> datetime:
    parsed = datetime.fromisoformat(text)
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


def _print_run(run) -> None:
    summary, config = run.summary or {}, run.config
    print(f"{run.name}  [{run.status}]  {run.span_start:%Y-%m-%d %H:%M} to {run.span_end:%Y-%m-%d %H:%M} UTC  run {run.id}")
    print(
        f"  cash {config['bankroll']}, up to {config['max_trade_qty']} contracts a decision, a pair at most {Decimal(config['pair_capital_share']):.0%} of the cash, "
        f"delay Kalshi {config['kalshi_delay_ms']} ms / Polymarket {config['polymarket_delay_ms']} ms, Polymarket fee {config['polymarket_fee']}"
    )
    if not summary:
        return
    print(
        f"  decisions {summary['decisions']} ({summary['both_filled_in_full']} filled in full on both venues, {summary['partly_filled']} in part, "
        f"{summary['one_leg_only']} on one venue only, {summary['nothing_filled']} not at all)"
    )
    print(
        f"  held pairs {summary['paired_qty']} contracts tying up {summary['capital']}; locked profit {summary['locked_profit']}, "
        f"selling back unpaired contracts {summary['residual_pnl']}, net {summary['net_profit']} (expected at the decisions {summary['expected_net_at_decisions']})"
    )
    print(f"  return on the cash tied up {summary['return_on_capital']}, a year {summary['return_a_year']}; cash left {summary['cash_left']}")


def _executor(args: argparse.Namespace) -> int:
    if args.action == "list":
        with session_scope() as session:
            runs = executor.latest_runs(session)
            if not runs:
                print("No executor runs yet.")
            for run in runs:
                _print_run(run)
        return 0
    if args.action == "scenarios":
        start, end = _moment(args.start), _moment(args.end)
        for name, config in executor.scenarios():
            with session_scope() as session:
                executor.forget(session, name=name, source=args.source, start=start, end=end)
                _print_run(executor.replay(session, name=name, source=args.source, start=start, end=end, config=config))
            sys.stdout.flush()
        return 0
    config = executor.Config(
        bankroll=Decimal(args.bankroll),
        max_trade_qty=Decimal(args.max_trade),
        pair_capital_share=Decimal(args.pair_share),
        kalshi_delay_ms=args.kalshi_delay_ms if args.kalshi_delay_ms is not None else args.delay_ms,
        polymarket_delay_ms=args.polymarket_delay_ms if args.polymarket_delay_ms is not None else args.delay_ms,
        min_net=Decimal(args.min_net),
        min_annual_yield=Decimal(args.min_yield),
        polymarket_fee="none" if args.no_polymarket_fee else "stored",
    )
    with session_scope() as session:
        run = executor.replay(session, name=args.name, source=args.source, start=_moment(args.start), end=_moment(args.end), config=config)
        _print_run(run)
        for key, values in (run.summary or {}).get("by_pair", {}).items():
            print(f"    {key:<11} {values['trades']:>5} trades  {values['paired_qty']:>14} contracts  capital {values['capital']:>14}  net {values['net_profit']:>12}")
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
    urls.add_argument("--mode", default="REPLAY", choices=["REPLAY", "LIVE"], help="which kind of run to link to")
    urls.set_defaults(handler=_urls)

    commands.add_parser("discover", help="read the open Fed-decision markets and propose candidate pairs").set_defaults(handler=_discover)
    commands.add_parser("scan", help="one live round over every pair not rejected").set_defaults(handler=_scan)
    commands.add_parser("worker", help="discover and scan on a schedule until stopped").set_defaults(handler=_worker)
    commands.add_parser("rebuild-episodes", help="recompute arbitrage episodes from stored evaluations").set_defaults(handler=_rebuild_episodes)

    backfill = commands.add_parser("backfill", help="read the venues' price history and estimate past arbitrages")
    backfill.add_argument("--days", type=int, default=None, help="how far back to read (default: HISTORY_DAYS)")
    backfill.add_argument("--full", action="store_true", help="read the whole window again instead of extending what is stored")
    backfill.add_argument("--no-archive", action="store_true", help="skip the order-book archive: Polymarket's side is then estimated from its midpoint")
    backfill.set_defaults(handler=_backfill)

    verify_agent = commands.add_parser("verifier", help="check the venues' fee rules and the topic's listings, and queue what is new for the Seeker")
    verify_agent.add_argument("--no-llm", action="store_true", help="skip the model's review even when a Claude API key is configured")
    verify_agent.set_defaults(handler=_verifier)

    execute = commands.add_parser("executor", help="run the simulated executor over stored ticks, or list its runs")
    actions = execute.add_subparsers(dest="action", required=True)
    actions.add_parser("list", help="the stored runs")
    run = actions.add_parser("run", help="one run over a span of stored ticks")
    run.add_argument("--name", required=True, help="what to call the run")
    run.add_argument("--source", default=ticks.SOURCE_PMXT, help="which recording of the ticks to read")
    run.add_argument("--start", required=True, help="first moment decisions are made, e.g. 2026-05-14T14:00 (UTC)")
    run.add_argument("--end", required=True, help="where the run stops (UTC)")
    run.add_argument("--bankroll", default="10000", help="cash at the start, in dollars")
    run.add_argument("--max-trade", default="1000", help="contracts one decision may buy")
    run.add_argument("--pair-share", default="0.25", help="the most of the cash one pair may tie up")
    run.add_argument("--delay-ms", type=int, default=250, help="from a decision to its orders reaching the venues")
    run.add_argument("--kalshi-delay-ms", type=int, default=None)
    run.add_argument("--polymarket-delay-ms", type=int, default=None)
    run.add_argument("--min-net", default="0.01", help="the least a decision must expect to earn, in dollars")
    run.add_argument("--min-yield", default="0", help="the least return a year on the cash a decision ties up, e.g. 0.2")
    run.add_argument("--no-polymarket-fee", action="store_true", help="charge no Polymarket fee instead of the stored schedule")
    standard = actions.add_parser("scenarios", help="the standard set of runs over a span of stored ticks; replaces its earlier results")
    standard.add_argument("--source", default=ticks.SOURCE_PMXT, help="which recording of the ticks to read")
    standard.add_argument("--start", required=True, help="first moment decisions are made, e.g. 2026-05-14T14:00 (UTC)")
    standard.add_argument("--end", required=True, help="where the runs stop (UTC)")
    execute.set_defaults(handler=_executor)

    args = parser.parse_args(argv)
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
