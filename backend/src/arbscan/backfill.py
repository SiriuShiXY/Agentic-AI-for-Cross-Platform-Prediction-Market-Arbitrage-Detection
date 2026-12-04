"""Reading the past into PostgreSQL and deriving the past arbitrages from it.

Two passes, in this order:

1. **The order-book archive** (``arbscan.archive``). Every published hour not read yet is fetched
   once, the tracked Polymarket markets are replayed (``arbscan.replay``) and their real quotes
   are stored minute by minute in ``archive_quotes``. The newest day is read first, so the pages
   have real quotes for it within a minute; the older hours follow in time order.
2. **Each pair.** Kalshi's one-minute quote bars, Polymarket's midpoints and Polymarket's fills
   are read from the venues, lined up with the archived quotes and stored as ``history_points``.
   An interval the archive covers carries Polymarket's real quotes; the others - the newest two
   or three hours, or a hole in the archive - carry the midpoint and a half spread measured
   from fills. The pair's ``history_episodes`` are then replaced and ``history_coverage`` says
   what the result rests on.

The first read of a pair covers ``HISTORY_DAYS``. Later ones start shortly before where the last
one stopped, or where newly archived hours begin. Each pair is its own transaction: one that
cannot be read leaves the others, and its own previous result, in place.

Only public market data is read. The logic itself is in ``arbscan.history``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from uuid import UUID

from sqlalchemy import Numeric, delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from arbscan import history, ids
from arbscan.archive import DEFAULT_UNITS, ArchiveClient, TrackedMarket
from arbscan.contracts import DataOrigin, FeeSchedule, MarketStatus, Outcome, ReviewStatus
from arbscan.db.models import (
    ArchiveHourRow,
    ArchiveQuoteRow,
    BookSnapshotRow,
    CandidatePairRow,
    HistoryCoverageRow,
    HistoryEpisodeRow,
    HistoryPointRow,
    RunSnapshotRow,
)
from arbscan.replay import BookReplay, MinuteQuote
from arbscan.db.session import get_engine, session_scope
from arbscan.review import current_status
from arbscan.settings import Settings
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import VenueError

OVERLAP = timedelta(hours=2)  # re-read this much before the last stored interval, to pick up late data
SEED = timedelta(days=3)  # Kalshi bars read before the window, so that a quote is standing when it begins
FINE_DAYS = 10  # one-minute midpoints are asked for this far back; the venue keeps a little over a week
SETTLED = timedelta(seconds=90)  # an interval is stored once it has been over for this long
SPREAD_LOOKBACK = timedelta(hours=24)  # live book reads used for the fallback spread
CALIBRATION_WINDOW = timedelta(hours=24)  # live evaluations the estimate is checked against
_LOCK_KEY = 0x41524248  # "ARBH": one refresh at a time (the worker's thread and `make backfill` can meet)
NEWEST_FIRST = timedelta(hours=24)  # the archive's last day is read before its older hours
NOT_OUT_YET = timedelta(hours=12)  # an hour this recent that the archive lacks is simply not published yet
HOUR = timedelta(hours=1)
_INSERT_BATCH = 2000


@dataclass
class PairReport:
    pair_id: UUID
    name: str
    full_read: bool = False
    points_read: int = 0
    points_total: int = 0
    episodes: int = 0
    confirmed: int = 0
    error: str | None = None


@dataclass
class ArchiveReport:
    hours_read: int = 0
    quotes: int = 0
    megabytes: float = 0.0
    earliest: datetime | None = None  # start of the earliest hour read in this pass
    pending: int = 0  # hours of the window still to read after this pass (older hours, or ones not published yet)
    more: bool = False  # another pass has older hours to read right away
    errors: list[str] = field(default_factory=list)


@dataclass
class BackfillReport:
    at: datetime
    days: int
    notional_qty: Decimal
    archive: ArchiveReport | None = None  # None when the archive is switched off
    pairs: list[PairReport] = field(default_factory=list)
    calibrated_pairs: int = 0  # pairs whose estimate could be checked against live book reads
    skipped: str | None = None  # why nothing was done, when nothing was

    @property
    def errors(self) -> list[str]:
        return [f"{pair.name}: {pair.error}" for pair in self.pairs if pair.error]


_POINT_COLUMNS = (
    HistoryPointRow.at,
    HistoryPointRow.seconds,
    HistoryPointRow.kalshi_yes_bid,
    HistoryPointRow.kalshi_yes_ask,
    HistoryPointRow.polymarket_yes_mid,
    HistoryPointRow.polymarket_half_spread,
    HistoryPointRow.fill_distance,
    HistoryPointRow.fill_yes_ask,
    HistoryPointRow.fill_yes_ask_size,
    HistoryPointRow.fill_yes_bid,
    HistoryPointRow.fill_yes_bid_size,
    HistoryPointRow.polymarket_real,
    HistoryPointRow.polymarket_yes_bid,
    HistoryPointRow.polymarket_yes_ask,
    HistoryPointRow.polymarket_yes_bid_size,
    HistoryPointRow.polymarket_yes_ask_size,
)


def stored_points(session: Session, pair_id: UUID, *, since: datetime | None = None, until: datetime | None = None) -> list[history.Point]:
    """A pair's stored history as ``Point``s, oldest first."""
    query = select(*_POINT_COLUMNS).where(HistoryPointRow.pair_id == pair_id)
    if since is not None:
        query = query.where(HistoryPointRow.at >= since)
    if until is not None:
        query = query.where(HistoryPointRow.at < until)
    return [
        history.Point(
            at=at,
            seconds=seconds,
            kalshi_yes_bid=bid,
            kalshi_yes_ask=ask,
            polymarket_yes_mid=mid,
            polymarket_half_spread=half,
            fills=(
                None
                if distance is None and fill_ask is None and fill_bid is None
                else history.FillMark(distance=distance, yes_ask=fill_ask, yes_ask_size=fill_ask_size, yes_bid=fill_bid, yes_bid_size=fill_bid_size)
            ),
            real=real,
            polymarket_yes_bid=real_bid,
            polymarket_yes_ask=real_ask,
            polymarket_yes_bid_size=real_bid_size,
            polymarket_yes_ask_size=real_ask_size,
        )
        for (
            at, seconds, bid, ask, mid, half, distance, fill_ask, fill_ask_size, fill_bid, fill_bid_size,
            real, real_bid, real_ask, real_bid_size, real_ask_size,
        ) in session.execute(query.order_by(HistoryPointRow.at))  # fmt: skip
    ]


def _point_row(pair_id: UUID, point: history.Point) -> dict[str, object]:
    marks = point.fills
    return {
        "pair_id": pair_id,
        "at": point.at,
        "seconds": point.seconds,
        "kalshi_yes_bid": point.kalshi_yes_bid,
        "kalshi_yes_ask": point.kalshi_yes_ask,
        "polymarket_real": point.real,
        "polymarket_yes_bid": point.polymarket_yes_bid,
        "polymarket_yes_ask": point.polymarket_yes_ask,
        "polymarket_yes_bid_size": point.polymarket_yes_bid_size,
        "polymarket_yes_ask_size": point.polymarket_yes_ask_size,
        "polymarket_yes_mid": point.polymarket_yes_mid,
        "polymarket_half_spread": point.polymarket_half_spread,
        "fill_distance": marks.distance if marks else None,
        "fill_yes_ask": marks.yes_ask if marks else None,
        "fill_yes_ask_size": marks.yes_ask_size if marks else None,
        "fill_yes_bid": marks.yes_bid if marks else None,
        "fill_yes_bid_size": marks.yes_bid_size if marks else None,
    }


def archived_quotes(session: Session, market_id: UUID, since: datetime, until: datetime) -> list[MinuteQuote]:
    """A Polymarket market's real minute quotes stored from the archive, oldest first."""
    rows = session.execute(
        select(
            ArchiveQuoteRow.at,
            ArchiveQuoteRow.yes_bid,
            ArchiveQuoteRow.yes_ask,
            ArchiveQuoteRow.yes_bid_close,
            ArchiveQuoteRow.yes_ask_close,
            ArchiveQuoteRow.yes_bid_size,
            ArchiveQuoteRow.yes_ask_size,
        )
        .where(ArchiveQuoteRow.market_id == market_id, ArchiveQuoteRow.at >= since, ArchiveQuoteRow.at < until)
        .order_by(ArchiveQuoteRow.at)
    )
    return [MinuteQuote(*row) for row in rows]


def estimator_for(pair: CandidatePairRow, notional_qty: Decimal) -> history.Estimator:
    """The estimator of a pair, with each venue's taker fees as last read from it."""
    schedules = []
    for market in (pair.kalshi_market, pair.polymarket_market):
        if market.fee_schedule is None:
            raise ValueError(f"the {market.venue.title()} fee schedule is unknown")
        schedules.append(FeeSchedule.model_validate(market.fee_schedule))
    return history.Estimator(notional_qty=notional_qty, kalshi_fees=schedules[0], polymarket_fees=schedules[1])


def _live_half_spread(session: Session, market_id: UUID, since: datetime) -> tuple[Decimal | None, int]:
    """Half the median spread of a Polymarket market's YES book over the scanner's own reads, and how many there were."""
    spread = BookSnapshotRow.asks[0]["price"].astext.cast(Numeric) - BookSnapshotRow.bids[0]["price"].astext.cast(Numeric)
    median, reads = session.execute(
        select(func.percentile_disc(0.5).within_group(spread), func.count())
        .select_from(RunSnapshotRow)
        .join(BookSnapshotRow, BookSnapshotRow.id == RunSnapshotRow.snapshot_id)
        .where(
            RunSnapshotRow.observed_at >= since,
            BookSnapshotRow.market_id == market_id,
            BookSnapshotRow.outcome == Outcome.YES.value,
            func.jsonb_array_length(BookSnapshotRow.asks) > 0,
            func.jsonb_array_length(BookSnapshotRow.bids) > 0,
        )
    ).one()
    return (median / 2 if median is not None else None), reads


def _refresh_pair(
    session: Session,
    pair: CandidatePairRow,
    kalshi: kalshi_venue.KalshiClient,
    polymarket: polymarket_venue.PolymarketClient,
    *,
    now: datetime,
    days: int,
    notional_qty: Decimal,
    full: bool,
    rebuild_from: datetime | None,
    report: PairReport,
) -> None:
    estimator = estimator_for(pair, notional_qty)
    window_start = now - timedelta(days=days)
    coverage = session.get(HistoryCoverageRow, pair.id)
    incremental = (
        not full
        and coverage is not None
        and coverage.covered_to is not None
        and coverage.version == history.HISTORY_VERSION
        and coverage.requested_from <= window_start  # a longer window than last time needs the older part too
    )
    read_from = max(window_start, coverage.covered_to - OVERLAP) if incremental else window_start  # type: ignore[union-attr]
    if rebuild_from is not None:  # hours newly read from the archive: their intervals are rebuilt on real quotes
        read_from = max(window_start, min(read_from, rebuild_from))
    # On a five-minute boundary, so that no interval of either grain straddles the start of the read.
    read_from = datetime.fromtimestamp(int(read_from.timestamp()) // 300 * 300, tz=timezone.utc)
    report.full_read = not incremental

    # 1. Read both venues.
    ticker = pair.kalshi_market.external_id
    yes_token = pair.polymarket_market.outcome_tokens[Outcome.YES.value]
    no_token = pair.polymarket_market.outcome_tokens[Outcome.NO.value]
    bars = kalshi_venue.quote_bars(kalshi.candlesticks(ticker.split("-", 1)[0], ticker, read_from - SEED, now))
    coarse = polymarket_venue.mids(polymarket.price_history(yes_token, read_from, now, 300), 300)
    fine = polymarket_venue.mids(polymarket.price_history(yes_token, max(read_from, now - timedelta(days=FINE_DAYS)), now, 60), 60)
    mids = [mid for mid in history.merge_grains(fine, coarse) if mid.at + timedelta(seconds=mid.seconds) <= now - SETTLED]
    fills = polymarket_venue.fills(polymarket.trades(pair.polymarket_market.external_id, read_from), yes_token=yes_token, no_token=no_token)

    # 2. Line them up, and measure the half spreads over the pair's whole history: the stretch
    #    just read together with what was stored before it, because new fills also inform the
    #    intervals shortly before them.
    fresh = [point for point in history.align(bars, mids, history.fill_marks(mids, fills)) if point.at >= read_from]
    # Where the archive covers a minute, Polymarket's real quotes take the place of the midpoint.
    quotes = archived_quotes(session, pair.polymarket_market_id, read_from, now - SETTLED)
    real = history.real_points(bars, quotes, history.fill_marks(history.quote_mids(quotes), fills))
    fresh = history.merge_points(real, fresh)
    earlier = stored_points(session, pair.id, until=read_from)
    fallback, reads = _live_half_spread(session, pair.polymarket_market_id, now - SPREAD_LOOKBACK)
    measured = history.with_half_spreads([*earlier, *fresh], fallback=fallback)
    fill_intervals = sum(1 for point in measured if point.fills is not None)
    if fill_intervals >= history.MIN_FILL_INTERVALS:
        basis = (
            f"Median distance between the midpoint and the prices takers paid, over the {history.NEAREST_FILL_INTERVALS} "
            f"intervals with fills nearest in time ({fill_intervals} intervals with fills in all)."
        )
    elif fallback is not None:
        basis = f"Too few fills in this market's history ({fill_intervals} intervals): half the median spread of {reads} live book reads in the last 24 hours."
    else:
        basis = f"Unknown: too few fills in this market's history ({fill_intervals} intervals) and no live book reads yet."

    # 3. Store: the stretch just read replaces what was there, earlier intervals only get their new half spread.
    changed = [
        {"pair_id": pair.id, "at": after.at, "polymarket_half_spread": after.polymarket_half_spread}
        for before, after in zip(earlier, measured, strict=False)
        if before.polymarket_half_spread != after.polymarket_half_spread
    ]
    if changed:
        session.execute(update(HistoryPointRow), changed)
    session.execute(delete(HistoryPointRow).where(HistoryPointRow.pair_id == pair.id, HistoryPointRow.at >= read_from))
    rows = [_point_row(pair.id, point) for point in measured[len(earlier) :]]
    for offset in range(0, len(rows), _INSERT_BATCH):
        session.execute(insert(HistoryPointRow), rows[offset : offset + _INSERT_BATCH])
    session.flush()
    report.points_read, report.points_total = len(rows), len(measured)

    # 4. Episodes, both directions.
    session.execute(delete(HistoryEpisodeRow).where(HistoryEpisodeRow.pair_id == pair.id))
    for direction in (history.A, history.B):
        for episode in history.episodes(measured, direction, estimator):
            session.add(
                HistoryEpisodeRow(
                    id=ids.history_episode_id(pair.id, direction.value, episode.started_at.isoformat()),
                    pair_id=pair.id,
                    direction=direction.value,
                    started_at=episode.started_at,
                    seen_until=episode.seen_until,
                    ended_at=episode.ended_at,
                    end_reason=episode.end_reason,
                    intervals=episode.intervals,
                    resolution_seconds=episode.resolution_seconds,
                    notional_qty=notional_qty,
                    first_net_profit=episode.first_net_profit,
                    peak_net_profit=episode.peak_net_profit,
                    peak_at=episode.peak_at,
                    peak_kalshi_ask=episode.peak_kalshi_ask,
                    peak_polymarket_ask=episode.peak_polymarket_ask,
                    peak_qty=episode.peak_qty,
                    real_intervals=episode.real_intervals,
                    fill_intervals=episode.fill_intervals,
                    fill_size=episode.fill_size,
                )
            )
            report.episodes += 1
            report.confirmed += episode.confirmed

    # 5. What the estimate rests on.
    if coverage is None:
        coverage = HistoryCoverageRow(pair_id=pair.id, requested_from=window_start)
        session.add(coverage)
    if not incremental:
        coverage.requested_from = window_start
    one_minute = [point.at for point in measured if point.seconds == 60]
    with_real_quotes = [point for point in measured if point.real]
    coverage.covered_from = measured[0].at if measured else None
    coverage.covered_to = measured[-1].until if measured else None
    coverage.fine_from = min(one_minute) if one_minute else None
    coverage.points = len(measured)
    coverage.real_points = len(with_real_quotes)
    coverage.real_from = with_real_quotes[0].at if with_real_quotes else None
    coverage.real_to = with_real_quotes[-1].until if with_real_quotes else None
    coverage.fill_intervals = fill_intervals
    coverage.notional_qty = notional_qty
    coverage.spread_fallback = fallback if fill_intervals < history.MIN_FILL_INTERVALS else None
    coverage.spread_basis = basis
    coverage.version = history.HISTORY_VERSION
    coverage.computed_at = now
    coverage.error = None
    session.flush()


def _record_failure(pair_id: UUID, error: str, *, now: datetime, days: int, notional_qty: Decimal) -> None:
    with session_scope() as session:
        coverage = session.get(HistoryCoverageRow, pair_id)
        if coverage is None:
            coverage = HistoryCoverageRow(
                pair_id=pair_id,
                requested_from=now - timedelta(days=days),
                points=0,
                real_points=0,
                fill_intervals=0,
                notional_qty=notional_qty,
                spread_basis="Not computed yet.",
                version=history.HISTORY_VERSION,
                computed_at=now,
            )
            session.add(coverage)
        coverage.error = error


# Every live evaluation of the window against the historical interval that contains it: the real
# best ask of each leg next to the one the estimate used. One index probe per evaluation.
_CALIBRATION_SQL = text(
    """
    WITH live AS (
        SELECT e.pair_id, e.direction, r.as_of,
               (e.details -> 'kalshi_leg' ->> 'best_ask')::numeric AS kalshi_ask,
               (e.details -> 'polymarket_leg' ->> 'best_ask')::numeric AS polymarket_ask
        FROM scan_runs r JOIN evaluations e ON e.run_id = r.id
        WHERE r.mode = 'LIVE' AND r.as_of >= :since
    ), matched AS (
        SELECT live.pair_id, live.kalshi_ask, live.polymarket_ask,
               CASE WHEN live.direction = 'KALSHI_YES_POLYMARKET_NO' THEN h.kalshi_yes_ask ELSE 1 - h.kalshi_yes_bid END AS est_kalshi_ask,
               h.polymarket_real AS real,
               CASE WHEN h.polymarket_real AND live.direction = 'KALSHI_YES_POLYMARKET_NO' THEN 1 - h.polymarket_yes_bid
                    WHEN h.polymarket_real THEN h.polymarket_yes_ask
                    WHEN live.direction = 'KALSHI_YES_POLYMARKET_NO' THEN 1 - h.polymarket_yes_mid + h.polymarket_half_spread
                    ELSE h.polymarket_yes_mid + h.polymarket_half_spread END AS est_polymarket_ask
        FROM live CROSS JOIN LATERAL (
            SELECT * FROM history_points p WHERE p.pair_id = live.pair_id AND p.at <= live.as_of ORDER BY p.at DESC LIMIT 1
        ) h
        WHERE live.as_of < h.at + make_interval(secs => h.seconds)
    )
    SELECT pair_id,
           count(*) FILTER (WHERE kalshi_ask IS NOT NULL AND est_kalshi_ask IS NOT NULL) AS kalshi_compared,
           count(*) FILTER (WHERE est_kalshi_ask = kalshi_ask) AS kalshi_same,
           count(*) FILTER (WHERE est_kalshi_ask > kalshi_ask) AS kalshi_estimate_higher,
           count(*) FILTER (WHERE polymarket_ask IS NOT NULL AND est_polymarket_ask IS NOT NULL) AS polymarket_compared,
           count(*) FILTER (WHERE polymarket_ask IS NOT NULL AND est_polymarket_ask IS NOT NULL AND real) AS polymarket_real_compared,
           count(*) FILTER (WHERE est_polymarket_ask = polymarket_ask AND real) AS polymarket_real_same,
           count(*) FILTER (WHERE est_polymarket_ask > polymarket_ask AND real) AS polymarket_real_higher,
           count(*) FILTER (WHERE est_polymarket_ask < polymarket_ask AND real) AS polymarket_real_lower,
           count(*) FILTER (WHERE abs(est_polymarket_ask - polymarket_ask) <= 0.005 AND real) AS polymarket_real_within_half_cent,
           count(*) FILTER (WHERE est_polymarket_ask > polymarket_ask) AS polymarket_estimate_higher,
           count(*) FILTER (WHERE est_polymarket_ask = polymarket_ask) AS polymarket_same,
           count(*) FILTER (WHERE abs(est_polymarket_ask - polymarket_ask) <= 0.005) AS polymarket_within_half_cent,
           count(*) FILTER (WHERE est_polymarket_ask < polymarket_ask) AS polymarket_estimate_lower,
           coalesce(sum(est_polymarket_ask - polymarket_ask), 0) AS polymarket_difference_sum,
           count(*) FILTER (WHERE kalshi_ask IS NOT NULL AND est_kalshi_ask IS NOT NULL AND polymarket_ask IS NOT NULL AND est_polymarket_ask IS NOT NULL) AS spread_compared,
           count(*) FILTER (WHERE (1 - est_kalshi_ask - est_polymarket_ask > 0) = (1 - kalshi_ask - polymarket_ask > 0)) AS spread_same_sign
    FROM matched GROUP BY pair_id
    """
)


def calibrate(session: Session, now: datetime) -> int:
    """Check the estimate against the scanner's own order books and store the counts with each pair.

    Where live collection and the price history overlap, every live evaluation has the real best
    asks of both legs. Counting how often the estimate used the same prices is the one direct
    test of it. Returns the number of pairs that had something to compare.
    """
    since = now - CALIBRATION_WINDOW
    found = {row.pair_id: row for row in session.execute(_CALIBRATION_SQL, {"since": since})}
    for coverage in session.scalars(select(HistoryCoverageRow)):
        row = found.get(coverage.pair_id)
        coverage.calibration = (
            None
            if row is None
            else {"since": since.isoformat(), **{key: (str(value) if isinstance(value, Decimal) else value) for key, value in row._mapping.items() if key != "pair_id"}}
        )
    return len(found)


def _live_pairs(session: Session, now: datetime) -> list[CandidatePairRow]:
    """Pairs whose history is kept: both markets live and open, and nobody rejected the pair."""
    kept = []
    for pair in session.scalars(select(CandidatePairRow)).all():
        markets = (pair.kalshi_market, pair.polymarket_market)
        if any(market.data_origin != DataOrigin.LIVE.value or market.status != MarketStatus.OPEN.value for market in markets):
            continue
        if current_status(session, pair, now) is ReviewStatus.REJECTED:
            continue
        kept.append(pair)
    return kept


def _floor_hour(moment: datetime) -> datetime:
    return moment.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


@dataclass
class ArchiveState:
    """What a long-running reader keeps between passes: each market's replayed book and where it stands.

    With it, an hour that follows the last one read continues from the same books. Without it
    (a new process) the first hour is seeded from the archive's own opening state instead.
    """

    replays: dict[UUID, BookReplay] = field(default_factory=dict)
    previous: datetime | None = None  # the last hour replayed into ``replays``
    units: set[tuple[str, str | None]] | None = None  # where the archive files the tracked markets


def _quote_row(market_id: UUID, quote: MinuteQuote) -> dict[str, object]:
    return {
        "market_id": market_id,
        "at": quote.at,
        "yes_bid": quote.yes_bid,
        "yes_ask": quote.yes_ask,
        "yes_bid_close": quote.yes_bid_close,
        "yes_ask_close": quote.yes_ask_close,
        "yes_bid_size": quote.yes_bid_size,
        "yes_ask_size": quote.yes_ask_size,
    }


def ingest_archive(archive: ArchiveClient, state: ArchiveState, *, now: datetime, days: int) -> ArchiveReport:
    """Read one stretch of not-yet-read hours from the order-book archive into ``archive_quotes``.

    One call reads one stretch: the missing hours of the last day, or - once those are in or not
    published yet - everything older. Within a stretch the hours are replayed in time order, so
    each market's book carries over from hour to hour; wherever the sequence breaks, the books are
    seeded again from the archive's own state of that hour's opening. An hour is committed on its
    own, so a pass that is interrupted resumes where it stopped.
    """
    report = ArchiveReport()
    first, last = _floor_hour(now - timedelta(days=days)) + HOUR, _floor_hour(now) - HOUR  # whole hours inside the window
    with session_scope() as session:
        done = set(session.scalars(select(ArchiveHourRow.hour).where(ArchiveHourRow.hour >= first)))
        tracked = {
            pair.polymarket_market_id: TrackedMarket.from_ids(
                pair.polymarket_market.external_id,
                pair.polymarket_market.outcome_tokens[Outcome.YES.value],
                pair.polymarket_market.outcome_tokens[Outcome.NO.value],
            )
            for pair in _live_pairs(session, now)
        }
    missing = [first + index * HOUR for index in range(int((last - first) / HOUR) + 1) if first + index * HOUR not in done]
    if not tracked or not missing:
        return report
    markets = list(tracked.values())
    cut = _floor_hour(now) - NEWEST_FIRST
    read: set[datetime] = set()

    older = [hour for hour in missing if hour < cut]
    for stretch in ([hour for hour in missing if hour >= cut], older):
        for hour in stretch:
            try:
                manifest = archive.manifest(hour)
                if manifest is None:
                    if hour >= now - NOT_OUT_YET:
                        break  # not published yet, and neither is anything after it
                    continue  # a hole in the archive; the next hour read will not follow on from the last
                if state.units is None:
                    try:
                        state.units = archive.units(hour, manifest, markets) or set(DEFAULT_UNITS)
                    except VenueError:
                        state.units = set(DEFAULT_UNITS)
                events: dict[bytes, list] = {}
                entries = archive.lean_files(manifest, state.units)
                for entry in entries:
                    report.megabytes += entry.get("size", 0) / 2**20
                    for condition, found in archive.events(hour, entry, markets).items():
                        events.setdefault(condition, []).extend(found)
                if state.previous != hour - HOUR:
                    # The sequence breaks here: start again from the books as they stood when the hour began.
                    # Messages the venue stamped before that instant are already part of that state.
                    state.replays = {}
                    opening = archive.opening_books(hour, manifest, markets)
                    events = {market.condition: [*opening.get(market.condition, []), *(e for e in events.get(market.condition, []) if e.at >= hour)] for market in markets}
            except VenueError as error:
                report.errors.append(f"{hour:%Y-%m-%dT%H}: {error}")
                state.previous = None
                continue

            rows = []
            for market_id, market in tracked.items():
                replay = state.replays.setdefault(market_id, BookReplay())
                for quote in replay.replay(events.get(market.condition, []), hour + HOUR):
                    if hour <= quote.at < hour + HOUR:
                        rows.append(_quote_row(market_id, quote))
            with session_scope() as session:
                session.execute(delete(ArchiveQuoteRow).where(ArchiveQuoteRow.at >= hour, ArchiveQuoteRow.at < hour + HOUR, ArchiveQuoteRow.market_id.in_(list(tracked))))
                for offset in range(0, len(rows), _INSERT_BATCH):
                    session.execute(insert(ArchiveQuoteRow), rows[offset : offset + _INSERT_BATCH])
                session.merge(
                    ArchiveHourRow(
                        hour=hour,
                        generation=str(manifest.get("generation", "")),
                        files=[{"file": entry["file"], "sha256": entry.get("sha256")} for entry in entries],
                        events=sum(len(found) for found in events.values()),
                        quotes=len(rows),
                        ingested_at=now,
                    )
                )
            state.previous = hour
            read.add(hour)
            report.hours_read += 1
            report.quotes += len(rows)
            report.earliest = hour if report.earliest is None else min(report.earliest, hour)
        if read:
            report.more = stretch is not older and bool(older)
            break  # one stretch a pass: the pairs are brought up to date before the next one starts

    report.pending = len([hour for hour in missing if hour not in read])
    return report


def refresh_history(
    settings: Settings,
    kalshi: kalshi_venue.KalshiClient,
    polymarket: polymarket_venue.PolymarketClient,
    archive: ArchiveClient | None = None,
    state: ArchiveState | None = None,
    *,
    days: int | None = None,
    full: bool = False,
    now: datetime | None = None,
) -> BackfillReport:
    """One pass: read a stretch of the order-book archive (if given), then bring every pair's history up to date.

    ``report.archive.pending`` says whether another pass has more archive hours to read; callers
    repeat while it makes progress (``refresh_until_current``).
    """
    now = (now or datetime.now(timezone.utc)).replace(microsecond=0)
    days = days or settings.history_days
    report = BackfillReport(at=now, days=days, notional_qty=settings.history_notional_qty)

    # A transaction-level lock on a connection of its own: it lasts until that transaction ends,
    # which closing the connection does. (A session-level lock would stay with the pooled connection.)
    lock = get_engine().connect()
    try:
        if not lock.execute(text("SELECT pg_try_advisory_xact_lock(:key)"), {"key": _LOCK_KEY}).scalar():
            report.skipped = "another refresh of the price history is running"
            return report
        if archive is not None:
            report.archive = ingest_archive(archive, state if state is not None else ArchiveState(), now=now, days=days)
        _refresh_pairs(settings, kalshi, polymarket, report, full=full, rebuild_from=report.archive.earliest if report.archive else None)
        return report
    finally:
        lock.close()


def refresh_until_current(
    settings: Settings,
    kalshi: kalshi_venue.KalshiClient,
    polymarket: polymarket_venue.PolymarketClient,
    archive: ArchiveClient | None = None,
    state: ArchiveState | None = None,
    *,
    days: int | None = None,
    full: bool = False,
):
    """Passes of ``refresh_history`` until the archive has nothing more to give; yields each pass's report.

    The first pass makes the last day real and usable within a minute or two; the next one reads
    the older hours, which for a month of history takes a good while.
    """
    state = state if state is not None else ArchiveState()
    while True:
        report = refresh_history(settings, kalshi, polymarket, archive, state, days=days, full=full)
        yield report
        full = False
        if report.skipped or report.archive is None or not report.archive.more:
            return


def _refresh_pairs(
    settings: Settings,
    kalshi: kalshi_venue.KalshiClient,
    polymarket: polymarket_venue.PolymarketClient,
    report: BackfillReport,
    *,
    full: bool,
    rebuild_from: datetime | None,
) -> None:
    now, days = report.at, report.days
    with session_scope() as session:
        targets = [(pair.id, pair.note or pair.kalshi_market.external_id) for pair in _live_pairs(session, now)]

    for pair_id, name in targets:
        pair_report = PairReport(pair_id=pair_id, name=name)
        report.pairs.append(pair_report)
        try:
            with session_scope() as session:
                pair = session.get(CandidatePairRow, pair_id)
                if pair is None:
                    continue
                _refresh_pair(
                    session, pair, kalshi, polymarket, now=now, days=days, notional_qty=settings.history_notional_qty, full=full, rebuild_from=rebuild_from, report=pair_report
                )
        except Exception as error:  # one pair must not take the others down; the reason is kept with the pair
            pair_report.error = f"{type(error).__name__}: {error}"
            _record_failure(pair_id, pair_report.error, now=now, days=days, notional_qty=settings.history_notional_qty)

    with session_scope() as session:
        report.calibrated_pairs = calibrate(session, now)
