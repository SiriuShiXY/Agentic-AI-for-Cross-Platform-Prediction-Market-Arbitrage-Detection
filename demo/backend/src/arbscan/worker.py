"""The worker: a long-running process that keeps the Fed-decision pairs scanned.

Every round it reads the order books of every pair that has not been rejected, stores them
(unchanged books are stored once), prices both directions of each pair and updates the arbitrage
episodes. Every few minutes it re-reads the markets and their rule texts and proposes new
candidate pairs. Beside the rounds, a second thread keeps the venues' price history up to date,
from which past arbitrages are estimated (``arbscan.backfill``), and a third runs the Verifier
once a day (``arbscan.agents.verifier``); neither delays a round.
It only reads public market data: there is no order placement anywhere.

Rounds never overlap: a PostgreSQL advisory lock allows one worker at a time, and a round that
cannot read a venue still records what it could, with the reason.
"""

from __future__ import annotations

import signal
import threading
import time
import traceback
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from uuid import UUID, uuid4

from sqlalchemy import select, text

from arbscan.agents import llm, topics, verifier
from arbscan.agents.report import VerifierReport
from arbscan.archive import ArchiveClient
from arbscan.backfill import ArchiveState, BackfillReport, refresh_until_current
from arbscan.contracts import DataOrigin, EvaluationConfig, MarketStatus, Outcome, ReviewStatus, RunMode, RunStatus
from arbscan.db.models import CandidatePairRow, MarketRow, ScanRunRow
from arbscan.db.session import get_engine, session_scope
from arbscan.discovery import DiscoveryReport, discover_fed
from arbscan.evaluator import evaluate_run
from arbscan.review import current_status
from arbscan.settings import Settings
from arbscan.store import store_snapshot
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import JsonHttp, VenueError

_LOCK_KEY = 0x41524253  # "ARBS": one worker at a time
THEME = "fed-decision"


@dataclass
class ScanReport:
    as_of: datetime
    run_id: UUID | None = None
    pairs: int = 0
    books_read: int = 0
    books_stored: int = 0
    evaluations: int = 0
    passed: int = 0
    errors: list[str] = field(default_factory=list)


def live_config(settings: Settings) -> EvaluationConfig:
    return EvaluationConfig(
        method="FULL_PIPELINE",
        sizing="PROFIT_MAX",
        target_qty=settings.max_position_qty,
        max_book_age_seconds=settings.max_book_age_seconds,
        max_venue_skew_seconds=settings.max_venue_skew_seconds,
        assumptions=(
            "Fees: each venue's published taker schedule, read from its API when the market was last refreshed.",
            "Currency: 1 USDC is treated as 1 USD.",
            "Execution: both legs fill in full, at the same time, at the prices and depth in the snapshots; no slippage and no partial fills.",
            f"Sizing: the largest size at which every unit still earns more than it costs, capped at {settings.max_position_qty} contracts "
            f"and limited to the best {settings.book_depth_levels} price levels of each book.",
        ),
    )


def scan_once(settings: Settings, kalshi: kalshi_venue.KalshiClient, polymarket: polymarket_venue.PolymarketClient) -> ScanReport:
    """One round: read the books of every tracked or pending pair, price them, store the result."""
    # 1. What to read: pairs whose markets are both open and that nobody has rejected.
    with session_scope() as session:
        targets: dict[UUID, MarketRow] = {}
        pairs = session.scalars(select(CandidatePairRow)).all()
        scanned = 0
        for pair in pairs:
            markets = (pair.kalshi_market, pair.polymarket_market)
            if any(m.data_origin != DataOrigin.LIVE.value or m.status != MarketStatus.OPEN.value for m in markets):
                continue
            if current_status(session, pair) is ReviewStatus.REJECTED:
                continue
            scanned += 1
            for market in markets:
                targets[market.id] = market
        kalshi_markets = {m.external_id: (m.id, kalshi_venue.tick_size(m.raw_payload)) for m in targets.values() if m.venue == "KALSHI"}
        polymarket_tokens = {
            m.outcome_tokens[outcome.value]: (m.id, m.external_id, outcome)
            for m in targets.values()
            if m.venue == "POLYMARKET"
            for outcome in Outcome
        }

    as_of = datetime.now(timezone.utc)
    report = ScanReport(as_of=as_of, pairs=scanned)
    if not scanned:
        return report

    # 2. Read both venues, one batched call each.
    snapshots = []  # (market row id, OrderBookSnapshot)
    try:
        books = kalshi.orderbooks(list(kalshi_markets), settings.book_depth_levels)
        captured_at = datetime.now(timezone.utc)
        for ticker, (market_id, tick) in kalshi_markets.items():
            if ticker in books:
                for snapshot in kalshi_venue.book_snapshots(ticker, books[ticker], tick=tick, captured_at=captured_at, depth=settings.book_depth_levels):
                    snapshots.append((market_id, snapshot))
    except VenueError as error:
        report.errors.append(f"Kalshi books: {error}")
    try:
        books = polymarket.books(list(polymarket_tokens))
        captured_at = datetime.now(timezone.utc)
        for token, (market_id, external_id, outcome) in polymarket_tokens.items():
            if token in books:
                snapshots.append(
                    (
                        market_id,
                        polymarket_venue.book_snapshot(
                            books[token], market_external_id=external_id, outcome=outcome, captured_at=captured_at, depth=settings.book_depth_levels
                        ),
                    )
                )
    except VenueError as error:
        report.errors.append(f"Polymarket books: {error}")
    report.books_read = len(snapshots)

    # 3. Store the round and evaluate it.
    with session_scope() as session:
        run = ScanRunRow(
            id=uuid4(),
            mode=RunMode.LIVE.value,
            as_of=as_of,
            status=RunStatus.RUNNING.value,
            input_revision=f"live:{THEME}",
            config={
                "evaluation": live_config(settings).model_dump(mode="json"),
                "theme": THEME,
                "scan_interval_seconds": settings.scan_interval_seconds,
                "book_depth_levels": settings.book_depth_levels,
            },
            data_origin=DataOrigin.LIVE.value,
            started_at=as_of,
            error="; ".join(report.errors) or None,
        )
        session.add(run)
        session.flush()
        for market_id, snapshot in snapshots:
            _, stored = store_snapshot(session, run.id, market_id, snapshot)
            report.books_stored += stored
        session.flush()
        result = evaluate_run(session, run)
        report.run_id, report.evaluations, report.passed = run.id, len(result.results), result.passed
    return report


def discover_once(settings: Settings, kalshi: kalshi_venue.KalshiClient, polymarket: polymarket_venue.PolymarketClient) -> DiscoveryReport:
    with session_scope() as session:
        return discover_fed(session, kalshi, polymarket, kalshi_charge_step=settings.kalshi_charge_step)


def clients(settings: Settings, *, timeout: float = 10.0) -> tuple[JsonHttp, kalshi_venue.KalshiClient, polymarket_venue.PolymarketClient]:
    http = JsonHttp(timeout=timeout)
    return (
        http,
        kalshi_venue.KalshiClient(http, settings.kalshi_base_url),
        polymarket_venue.PolymarketClient(http, settings.polymarket_gamma_url, settings.polymarket_clob_url, settings.polymarket_data_url),
    )


def archive_client(settings: Settings) -> tuple[JsonHttp, ArchiveClient] | tuple[None, None]:
    """The order-book archive reader, or nothing when it is switched off.

    Its own connection, with long pauses between retries: the archive asks a reader that hits its
    limit to wait half a minute before trying again.
    """
    if not settings.history_archive:
        return None, None
    http = JsonHttp(timeout=120.0, attempts=5, backoff=15.0)
    return http, ArchiveClient(http, settings.history_archive_url)


def history_summary(report: BackfillReport) -> str:
    read = sum(pair.points_read for pair in report.pairs)
    episodes = sum(pair.episodes for pair in report.pairs)
    confirmed = sum(pair.confirmed for pair in report.pairs)
    text = (
        f"{len(report.pairs)} pairs, {read} intervals rebuilt, {episodes} past arbitrages in the stored history ({confirmed} with a fill at an arbitrage price), "
        f"{report.calibrated_pairs} pairs checked against live book reads"
    )
    if report.archive is not None:
        text = (
            f"archive: {report.archive.hours_read} hours read ({report.archive.megabytes:.0f} MiB, {report.archive.quotes} minute quotes), "
            f"{report.archive.pending} still to read"
            + (f", errors: {report.archive.errors[:3]}" if report.archive.errors else "")
            + "; "
            + text
        )
    return text + (f"; could not refresh: {report.errors}" if report.errors else "")


def _history_loop(stop: threading.Event, settings: Settings) -> None:
    """Keep the price history current until told to stop. Runs beside the scan rounds, on its own connections."""
    http, kalshi, polymarket = clients(settings, timeout=30.0)
    archive_http, archive = archive_client(settings)
    state = ArchiveState()  # the replayed books, kept from one refresh to the next
    try:
        while not stop.is_set():
            pause = float(settings.history_refresh_seconds)
            try:
                for report in refresh_until_current(settings, kalshi, polymarket, archive, state):
                    if report.skipped:
                        _log(f"history: skipped, {report.skipped}")
                    elif report.pairs:
                        _log(f"history: {history_summary(report)}")
                    else:
                        pause = 30.0  # discovery has not proposed any pair yet
                    if stop.is_set():
                        break
            except Exception:
                _log("history refresh failed:\n" + traceback.format_exc())
            stop.wait(pause)
    finally:
        http.close()
        if archive_http is not None:
            archive_http.close()


def verify_once(settings: Settings, *, use_llm: bool = True) -> VerifierReport:
    """One Verifier run on the configured topic, stored with its report."""
    # Patient retries: listing a topic is some forty calls against a request budget shared with the scan rounds.
    http = JsonHttp(timeout=30.0, attempts=5, backoff=2.0)
    kalshi = kalshi_venue.KalshiClient(http, settings.kalshi_base_url)
    polymarket = polymarket_venue.PolymarketClient(http, settings.polymarket_gamma_url, settings.polymarket_clob_url, settings.polymarket_data_url)
    reviewer, off_reason = llm.reviewer_from(settings) if use_llm else (None, "Switched off for this run.")
    try:
        return verifier.run(
            http,
            kalshi,
            polymarket,
            topics.topic(settings.verifier_topic),
            charge_step=settings.kalshi_charge_step,
            pause=settings.verifier_pause_seconds,
            reviewer=reviewer,
            llm_off_reason=off_reason,
        )
    finally:
        http.close()


_VERIFIER_RETRY = timedelta(hours=1)  # after a run that broke, try again this much later


def _verifier_loop(stop: threading.Event, settings: Settings) -> None:
    """Run the Verifier when the last finished run is older than the interval. Checked every ten minutes."""
    topic = topics.topic(settings.verifier_topic)
    interval = timedelta(hours=settings.verifier_interval_hours)
    while not stop.is_set():
        try:
            now = datetime.now(timezone.utc)
            with session_scope() as session:
                finished = verifier.last_run_at(session, topic, finished_only=True)
                attempted = verifier.last_run_at(session, topic, finished_only=False)
            due = finished is None or now - finished >= interval
            if due and (attempted is None or attempted == finished or now - attempted >= _VERIFIER_RETRY):
                report = verify_once(settings)
                _log(f"verifier: {report.status.value} - {report.headline}")
        except verifier.VerifierBusy:
            _log("verifier: another run is in progress; skipped")
        except Exception:
            _log("verifier failed:\n" + traceback.format_exc())
        stop.wait(600.0)


def _log(message: str) -> None:
    print(f"{datetime.now(timezone.utc):%Y-%m-%d %H:%M:%S}Z  {message}", flush=True)


def run_forever(settings: Settings) -> int:
    """Discover and scan until told to stop (SIGTERM / SIGINT). Returns a process exit code."""
    stop = threading.Event()
    for signum in (signal.SIGTERM, signal.SIGINT):
        signal.signal(signum, lambda *_: stop.set())

    http, kalshi, polymarket = clients(settings)
    lock = get_engine().connect()  # held for the life of the process; the lock goes when it closes
    try:
        if not lock.execute(text("SELECT pg_try_advisory_lock(:key)"), {"key": _LOCK_KEY}).scalar():
            _log("another worker holds the scan lock; exiting")
            return 1
        _log(
            f"worker started: theme {THEME}, scan every {settings.scan_interval_seconds}s, discovery every "
            f"{settings.discovery_interval_seconds}s, {settings.book_depth_levels} levels per side, size cap {settings.max_position_qty}"
        )
        if settings.history_refresh_seconds > 0:
            threading.Thread(target=_history_loop, args=(stop, settings), name="history", daemon=True).start()
            _log(
                f"history: last {settings.history_days} days, refreshed every {settings.history_refresh_seconds}s, up to {settings.history_notional_qty} contracts, "
                f"order-book archive {'on' if settings.history_archive else 'off'}"
            )
        if settings.verifier_interval_hours > 0:
            threading.Thread(target=_verifier_loop, args=(stop, settings), name="verifier", daemon=True).start()
            _log(f"verifier: topic {settings.verifier_topic}, every {settings.verifier_interval_hours}h, model review {'off' if llm.reviewer_from(settings)[0] is None else settings.verifier_model}")
        next_discovery = 0.0
        while not stop.is_set():
            started = time.monotonic()
            if started >= next_discovery:
                try:
                    found = discover_once(settings, kalshi, polymarket)
                    _log(
                        f"discovery: markets {found.markets_seen} (+{found.markets_new} new), rule versions +{found.rule_versions_new}, "
                        f"pairs {found.pairs_total} (+{found.pairs_new} new)" + (f"; errors: {found.errors}" if found.errors else "")
                    )
                except Exception:
                    _log("discovery failed:\n" + traceback.format_exc())
                next_discovery = started + settings.discovery_interval_seconds
            try:
                report = scan_once(settings, kalshi, polymarket)
                if report.run_id is None:
                    _log("scan: no pairs to read yet")
                else:
                    _log(
                        f"scan {str(report.run_id)[:8]}: {report.pairs} pairs, {report.books_read} books read ({report.books_stored} changed), "
                        f"{report.evaluations} evaluations, {report.passed} passing" + (f"; errors: {report.errors}" if report.errors else "")
                    )
            except Exception:
                _log("scan failed:\n" + traceback.format_exc())
            stop.wait(max(0.0, settings.scan_interval_seconds - (time.monotonic() - started)))
        _log("worker stopping")
        return 0
    finally:
        lock.close()
        http.close()
