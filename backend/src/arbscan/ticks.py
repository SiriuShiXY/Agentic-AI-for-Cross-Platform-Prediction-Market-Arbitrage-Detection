"""The tick store: recorded order books in SQL, written once and read in time order.

A *stream* is one venue's YES book of one market from one source. Its rows in ``tick_updates``
are, in ``seq`` order:

    R   the book starts again; the L rows at the same instant rebuild it
    L   the size resting at a side and price is now this much (0: the level is gone)
    U   from here the book, or one side of it, cannot be trusted - the recording has a hole
    K   it can be trusted again

Replaying a stream from any R row gives the book, so a reader can start in the middle: a writer
puts an R with the full book at least once a day. ``tick_quotes`` holds the best bid and ask
after every update that changed them, so that most questions can be asked in SQL alone.

Both recorded history and a live recorder write this shape; the executor reads only this shape.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from arbscan.db.models import TickQuoteRow, TickStreamRow, TickUpdateRow

RESET, LEVEL, UNUSABLE, USABLE = "R", "L", "U", "K"
BID, ASK = "B", "A"

SOURCE_PMXT = "pmxt-archive"  # pmxt's hourly order-book archive (CC BY 4.0)

# One written row of each table, as tuples in column order (COPY takes them as they are).
UpdateRow = tuple[int, datetime, str, str | None, Decimal | str | None, Decimal | str | None]  # seq, ts, kind, side, price, size
QuoteRow = tuple[int, datetime, Any, Any, Any, Any, bool]  # seq, ts, bid, bid size, ask, ask size, usable


@dataclass(frozen=True)
class Tick:
    """One update as the executor reads it."""

    stream_id: int
    seq: int
    ts: datetime
    kind: str
    side: str | None
    price: Decimal | None
    size: Decimal | None


def ensure_stream(
    session: Session,
    *,
    venue: str,
    instrument: str,
    source: str,
    market_ref: str | None,
    label: str | None,
    pair_key: str | None,
    settles_at: datetime | None,
    price_tick: Decimal | None,
    min_order: Decimal | None,
    fee_schedule: dict[str, Any] | None,
) -> TickStreamRow:
    """The stream of an instrument from a source, created if it is not there, with its description brought up to date."""
    stream = session.scalars(select(TickStreamRow).where(TickStreamRow.venue == venue, TickStreamRow.instrument == instrument, TickStreamRow.source == source)).first()
    if stream is None:
        stream = TickStreamRow(venue=venue, instrument=instrument, source=source, quality={})
        session.add(stream)
    stream.market_ref, stream.label, stream.pair_key, stream.settles_at = market_ref, label, pair_key, settles_at
    stream.price_tick, stream.min_order, stream.fee_schedule = price_tick, min_order, fee_schedule
    session.flush()
    return stream


def _copy(session: Session, statement: str, rows: Iterable[Sequence[Any]]) -> int:
    """COPY rows into a table through the session's own connection, so they commit or roll back with it."""
    cursor = session.connection().connection.cursor()
    count = 0
    try:
        with cursor.copy(statement) as copy:
            for row in rows:
                copy.write_row(row)
                count += 1
    finally:
        cursor.close()
    return count


def replace_stream(session: Session, stream: TickStreamRow, updates: Iterable[UpdateRow], quotes: Iterable[QuoteRow], quality: dict[str, Any]) -> tuple[int, int]:
    """Store a stream's whole history, replacing what was stored for it before. Returns the rows written to each table."""
    session.execute(delete(TickQuoteRow).where(TickQuoteRow.stream_id == stream.id))
    session.execute(delete(TickUpdateRow).where(TickUpdateRow.stream_id == stream.id))
    written = _copy(
        session,
        "COPY tick_updates (stream_id, seq, ts, kind, side, price, size) FROM STDIN",
        ((stream.id, *row) for row in updates),
    )
    quoted = _copy(
        session,
        "COPY tick_quotes (stream_id, seq, ts, bid, bid_size, ask, ask_size, usable) FROM STDIN",
        ((stream.id, *row) for row in quotes),
    )
    first, last = session.execute(select(func.min(TickUpdateRow.ts), func.max(TickUpdateRow.ts)).where(TickUpdateRow.stream_id == stream.id)).one()
    stream.first_ts, stream.last_ts, stream.updates, stream.quotes = first, last, written, quoted
    stream.quality, stream.loaded_at = quality, datetime.now(timezone.utc)
    session.flush()
    return written, quoted


def streams_of(session: Session, source: str) -> list[TickStreamRow]:
    return list(session.scalars(select(TickStreamRow).where(TickStreamRow.source == source).order_by(TickStreamRow.pair_key, TickStreamRow.venue)))


def checkpoint_before(session: Session, stream_ids: Sequence[int], moment: datetime) -> datetime | None:
    """The earliest instant from which every stream can be replayed so that its book at ``moment`` is right.

    That is the oldest of the streams' latest restarts at or before ``moment``; a stream that only
    starts later simply begins when its first restart comes.
    """
    latest = (
        select(TickUpdateRow.stream_id, func.max(TickUpdateRow.ts).label("ts"))
        .where(TickUpdateRow.stream_id.in_(stream_ids), TickUpdateRow.kind == RESET, TickUpdateRow.ts <= moment)
        .group_by(TickUpdateRow.stream_id)
        .subquery()
    )
    return session.scalar(select(func.min(latest.c.ts)))


def read(session: Session, stream_ids: Sequence[int], start: datetime, end: datetime, *, batch: int = 50_000) -> Iterator[Tick]:
    """Every update of the streams in ``[start, end)``, in time order across streams and in ``seq`` order within one."""
    query = (
        select(TickUpdateRow.stream_id, TickUpdateRow.seq, TickUpdateRow.ts, TickUpdateRow.kind, TickUpdateRow.side, TickUpdateRow.price, TickUpdateRow.size)
        .where(TickUpdateRow.stream_id.in_(stream_ids), TickUpdateRow.ts >= start, TickUpdateRow.ts < end)
        .order_by(TickUpdateRow.ts, TickUpdateRow.stream_id, TickUpdateRow.seq)
        .execution_options(stream_results=True, yield_per=batch)
    )
    for row in session.execute(query):
        yield Tick(*row)
