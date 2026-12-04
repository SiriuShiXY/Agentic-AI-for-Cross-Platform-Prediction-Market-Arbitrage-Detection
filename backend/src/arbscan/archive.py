"""Reading Polymarket order-book history from the Pendulum Flow archive.

https://archive.pendulumflow.com records Polymarket's public market channel for every market and
publishes it hour by hour, two to three hours behind real time: one manifest per UTC hour and a
set of Parquet files split by market category. It is free and needs no account. The data is
published under CC BY-NC 4.0 - non-commercial use, with attribution - and the archive is paid for
by donations, so this reader asks for little: one request for an hour's manifest and one for each
data file that holds the tracked markets, each file exactly once.

Layout used here ("v3.1", https://archive.pendulumflow.com/formats/v3.1):

    v3.1/YYYY-MM-DD/HH/<hour>.manifest.json                 the hour's files, with their sha256
    v3.1/YYYY-MM-DD/HH/<hour>.<category>[...].parquet       "lean" files: the events themselves
    v3.1/YYYY-MM-DD/HH/<hour>.opening_state.parquet         every book as it stood when the hour began
    v3.1/YYYY-MM-DD/HH/<hour>.x_market_index.<gen>.parquet  which files hold which market

Only public market data is read. Turning the events into quotes is ``arbscan.replay``.
"""

from __future__ import annotations

import hashlib
import io
import json
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from arbscan.replay import BookEvent
from arbscan.venues.http import JsonHttp, VenueError

DEFAULT_BASE = "https://dl.pendulumflow.com"
LAYOUT = "v3.1"
CREDIT = "Polymarket order-book history: Pendulum Flow archive (https://archive.pendulumflow.com), CC BY-NC 4.0"
DEFAULT_UNITS = frozenset({("economy", None)})  # where Fed-decision markets are filed; the market index overrides it

_COLUMNS = ["event_type", "timestamp", "market", "asset_id", "best_bid", "best_ask", "bids", "asks", "price", "size", "side", "row_ordinal"]
_KINDS = {"book": "BOOK", "price_change": "LEVEL", "best_bid_ask": "QUOTE"}

Unit = tuple[str, str | None]  # (category, sub_tag): the archive files a market's events under one


@dataclass(frozen=True)
class TrackedMarket:
    """A Polymarket market as the archive identifies it."""

    condition: bytes  # the 32-byte condition id
    yes_token: bytes  # the outcome tokens, as 32-byte ids
    no_token: bytes

    @classmethod
    def from_ids(cls, condition_id: str, yes_token: str, no_token: str) -> TrackedMarket:
        return cls(bytes.fromhex(condition_id.removeprefix("0x")), int(yes_token).to_bytes(32, "big"), int(no_token).to_bytes(32, "big"))


def _hour(hour: datetime) -> datetime:
    return hour.astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)


class ArchiveClient:
    def __init__(self, http: JsonHttp, base_url: str = DEFAULT_BASE) -> None:
        self._http = http
        self.base_url = base_url.rstrip("/")

    def _url(self, hour: datetime, name: str) -> str:
        return f"{self.base_url}/{LAYOUT}/{hour:%Y-%m-%d}/{hour:%H}/{name}"

    def manifest(self, hour: datetime) -> dict[str, Any] | None:
        """The manifest of a UTC hour, or None while the hour is not published."""
        hour = _hour(hour)
        data = self._http.get_bytes(self._url(hour, f"{hour:%Y-%m-%dT%H}.manifest.json"))
        return None if data is None else json.loads(data)

    def units(self, hour: datetime, manifest: dict[str, Any], markets: list[TrackedMarket]) -> set[Unit]:
        """The (category, sub_tag) units the tracked markets are filed under in this hour, from its market index."""
        hour = _hour(hour)
        data = self._http.get_bytes(self._url(hour, f"{hour:%Y-%m-%dT%H}.x_market_index.{str(manifest['generation'])[:8]}.parquet"))
        if data is None:
            raise VenueError(f"the archive has no market index for {hour:%Y-%m-%dT%H}")
        table = pq.read_table(io.BytesIO(data), columns=["market", "category", "sub_tag"])
        wanted = pa.array([market.condition for market in markets], pa.binary())
        found = table.filter(pc.is_in(table["market"].cast(pa.binary()), value_set=wanted))
        return {(row["category"], row["sub_tag"] or None) for row in found.to_pylist()}

    def opening_books(self, hour: datetime, manifest: dict[str, Any], markets: list[TrackedMarket]) -> dict[bytes, list[BookEvent]]:
        """The tracked markets' books as they stood when the hour began, as events at that instant.

        A replay that starts here knows every level from its first minute, instead of waiting for
        the venue to send a snapshot - which in a quiet market can take hours.
        """
        hour = _hour(hour)
        entry = next((entry for entry in manifest.get("files", []) if entry.get("role") == "opening_state"), None)
        if entry is None:
            return {}
        data = self._http.get_bytes(self._url(hour, entry["file"]))
        if data is None:
            return {}
        if entry.get("sha256") and hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise VenueError(f"{entry['file']} does not match the sha256 in its manifest")
        by_condition = {market.condition: market for market in markets}
        table = pq.read_table(io.BytesIO(data), columns=["market", "asset_id", "bids", "asks", "best_bid", "best_ask"])
        table = table.filter(pc.is_in(table["market"].cast(pa.binary()), value_set=pa.array(list(by_condition), pa.binary())))
        books: dict[bytes, list[BookEvent]] = {}
        for row in table.to_pylist():
            condition = bytes(row["market"])
            market = by_condition[condition]
            token = bytes(row["asset_id"]) if row["asset_id"] is not None else b""
            if token not in (market.yes_token, market.no_token):
                continue
            is_yes = token == market.yes_token
            seeded = books.setdefault(condition, [])
            seeded.append(BookEvent(at=hour, order=-2, kind="BOOK", is_yes=is_yes, bids=_levels(row["bids"]), asks=_levels(row["asks"])))
            if row["best_bid"] is not None or row["best_ask"] is not None:
                seeded.append(BookEvent(at=hour, order=-1, kind="QUOTE", is_yes=is_yes, best_bid=row["best_bid"], best_ask=row["best_ask"], states_quote=True))
        return books

    @staticmethod
    def lean_files(manifest: dict[str, Any], units: set[Unit] | frozenset[Unit]) -> list[dict[str, Any]]:
        """The manifest's entries for the event files of ``units``."""
        return [entry for entry in manifest.get("files", []) if entry.get("role") == "lean" and (entry.get("category"), entry.get("sub_tag") or None) in units]

    def events(self, hour: datetime, entry: dict[str, Any], markets: list[TrackedMarket]) -> dict[bytes, list[BookEvent]]:
        """The book events of the tracked markets in one data file, by condition id.

        The file is fetched whole, checked against the manifest's sha256, and filtered in memory;
        nothing is written to disk.
        """
        hour = _hour(hour)
        data = self._http.get_bytes(self._url(hour, entry["file"]))
        if data is None:
            raise VenueError(f"the archive lists {entry['file']} but does not serve it")
        if entry.get("sha256") and hashlib.sha256(data).hexdigest() != entry["sha256"]:
            raise VenueError(f"{entry['file']} does not match the sha256 in its manifest")
        return parse_events(data, markets)


def parse_events(data: bytes, markets: list[TrackedMarket]) -> dict[bytes, list[BookEvent]]:
    """Book events of the tracked markets from the bytes of one lean Parquet file."""
    by_condition = {market.condition: market for market in markets}
    wanted = pa.array(list(by_condition), pa.binary())
    events: dict[bytes, list[BookEvent]] = {condition: [] for condition in by_condition}
    file = pq.ParquetFile(io.BytesIO(data))
    for group in range(file.metadata.num_row_groups):
        table = file.read_row_group(group, columns=_COLUMNS)
        table = table.filter(pc.is_in(table["market"].cast(pa.binary()), value_set=wanted))
        table = table.filter(pc.is_in(table["event_type"].cast(pa.string()), value_set=pa.array(list(_KINDS), pa.string())))
        for row in table.to_pylist():
            condition = bytes(row["market"])
            market = by_condition[condition]
            token = bytes(row["asset_id"]) if row["asset_id"] is not None else b""
            if token not in (market.yes_token, market.no_token):
                continue
            kind = _KINDS[row["event_type"]]
            best_bid, best_ask = row["best_bid"], row["best_ask"]
            events[condition].append(
                BookEvent(
                    at=row["timestamp"],
                    order=row["row_ordinal"],
                    kind=kind,  # type: ignore[arg-type]
                    is_yes=token == market.yes_token,
                    bids=_levels(row["bids"]) if kind == "BOOK" else (),
                    asks=_levels(row["asks"]) if kind == "BOOK" else (),
                    side=row["side"] if kind == "LEVEL" else None,
                    price=row["price"] if kind == "LEVEL" else None,
                    size=row["size"] if kind == "LEVEL" else None,
                    best_bid=best_bid,
                    best_ask=best_ask,
                    states_quote=kind != "BOOK" and (best_bid is not None or best_ask is not None),
                )
            )
    return events


def _levels(levels: list[dict[str, Decimal]] | None) -> tuple[tuple[Decimal, Decimal], ...]:
    return tuple((level["price"], level["size"]) for level in levels or [] if level["price"] is not None and level["size"] is not None)
