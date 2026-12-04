"""The Seeker's other source: the contracts of a recorded window, read from a data folder.

By default the Seeker works on what the Verifier lists: the contracts that are open today. Given
a data folder instead (``python -m arbscan.agents.seeker --contracts .../Fed/contracts.jsonl
--as-of 2026-05-14``, or ``make seeker-fed``) it works on the contracts of that folder as they
stood on that day - the ones whose order books are recorded there - so that the pairs it finds
are pairs the recorded books can be replayed for.

The folder's ``contracts.jsonl`` has one contract a line, in the shape
``backtest/seeker_eval/universe.py`` writes and ``backtest/seeker_eval/fed_folder.py`` copies:
venue, id, title, outcome label, event, series, rule text, fee fields, tokens, listing and closing
times, and how it settled. Nothing here reads a venue.

A contract that goes on the watchlist from such a run may have closed long ago, so the venue no
longer lists it. What the watchlist needs to store it is therefore kept with the run
(``market_record``) and turned into a market from there (``market_from_record``). A market made
that way is never open: a contract its venue still lists as open is stored from the venue's own
answer instead (``arbscan.agents.propose``).
"""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

from arbscan.contracts import DataOrigin, MarketRules, MarketStatus, NormalizedMarket, Outcome, Venue
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue


def when(value: Any) -> datetime | None:
    """A venue's timestamp, whichever of the two ways it was written."""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)


@dataclass(frozen=True)
class FolderContract:
    """One line of ``contracts.jsonl``, with the names the Seeker's readers use."""

    venue: str
    external_id: str
    title: str
    outcome_label: str | None
    event_ref: str | None
    event_title: str | None
    series_ref: str | None
    rules: str
    listed_at: datetime | None
    close_at: datetime | None
    url: str | None
    line: dict[str, Any]


def read_lines(lines: Iterable[str]) -> list[FolderContract]:
    """The contracts of a ``contracts.jsonl`` given as its lines - a file, or standard input."""
    out = []
    for text in lines:
        if not text.strip():
            continue
        line = json.loads(text)
        out.append(
            FolderContract(
                venue=line["venue"],
                external_id=line["id"],
                title=line.get("title") or "",
                outcome_label=(line.get("outcome_label") or "").strip() or None,
                event_ref=line.get("event_ref"),
                event_title=line.get("event_title"),
                series_ref=line.get("series_ref"),
                rules=line.get("rules") or "",
                listed_at=when(line.get("listed_at")),
                close_at=when(line.get("close_at")),
                url=line.get("url"),
                line=line,
            )
        )
    out.sort(key=lambda contract: (contract.venue, contract.external_id))
    return out


def read_contracts(path: Path) -> list[FolderContract]:
    with open(path, encoding="utf-8") as handle:
        return read_lines(handle)


def market_record(contract: FolderContract) -> dict[str, Any]:
    """What is kept with a run so that the contract can be stored as a market later, without the folder."""
    line = contract.line
    return {
        "venue": contract.venue,
        "id": contract.external_id,
        "title": contract.title,
        "outcome_label": contract.outcome_label,
        "event_ref": contract.event_ref,
        "event_title": contract.event_title,
        "series_ref": contract.series_ref,
        "rules": contract.rules,
        "settlement_sources": line.get("settlement_sources") or [],
        "url": contract.url,
        "close_at": line.get("close_at"),
        "status": line.get("status"),
        "result": line.get("result"),
        "settled_at": line.get("settled_at"),
        "tokens": line.get("tokens") or {},
        "fee": line.get("fee") or {},
        "tick": line.get("tick"),
        "min_order": line.get("min_order"),
    }


def listed_open(record: dict[str, Any]) -> bool:
    """Whether the venue still listed the contract as open when the folder was written."""
    return record.get("status") in ("active", "open") and not record.get("result") and not record.get("settled_at")


def market_from_record(record: dict[str, Any], *, now: datetime, charge_step: Decimal, source: str) -> NormalizedMarket:
    """A stored market for a contract of a recorded window, as its venue described it when the folder was written.

    SETTLED when the record carries a result, CLOSED otherwise - also for a contract that was
    still open when the folder was written, since a record says nothing about today.
    """
    venue = Venue(record["venue"])
    status = MarketStatus.SETTLED if record.get("result") in ("yes", "no", "scalar") or record.get("settled_at") else MarketStatus.CLOSED
    tokens = record.get("tokens") or {}
    fee = record.get("fee") or {}
    if venue is Venue.KALSHI:
        schedule = kalshi_venue.fee_schedule(fee, charge_step=charge_step)
        outcome_tokens, currency = {Outcome.YES: "yes", Outcome.NO: "no"}, "USD"
    else:
        schedule = polymarket_venue.fee_schedule({"feesEnabled": fee.get("enabled"), "feeSchedule": {"rate": fee.get("rate"), "exponent": fee.get("exponent")}, "feeType": fee.get("fee_type")})
        outcome_tokens, currency = {Outcome.YES: tokens.get("YES") or "", Outcome.NO: tokens.get("NO") or ""}, "USDC"
    close_at = when(record.get("close_at")) or when(record.get("settled_at")) or now
    links = [record["url"]] if record.get("url") else []
    return NormalizedMarket(
        venue=venue,
        external_id=record["id"],
        title=record.get("title") or record["id"],
        status=status,
        close_at=close_at,
        expected_payout_at=when(record.get("settled_at")),
        outcome_tokens=outcome_tokens,
        event_ref=record.get("event_ref"),
        event_title=record.get("event_title"),
        outcome_label=record.get("outcome_label"),
        quote_currency=currency,
        payout_per_contract="1",
        fee_schedule=schedule,
        data_origin=DataOrigin.LIVE,  # the venue's own description, read through its API when the folder was written
        rules=MarketRules(
            captured_at=now,
            raw_rules=record.get("rules") or "(no rule text in the data folder)",
            resolution_source="; ".join(record.get("settlement_sources") or []) or None,
            source_links=links,
            data_origin=DataOrigin.LIVE,
            raw_payload={"from": source},
        ),
        raw_payload={"from": source, "status_in_folder": record.get("status"), "result": record.get("result"), "settled_at": record.get("settled_at"), "tick": record.get("tick")},
    )
