"""What the rules-reading Seeker is asked about: one Kalshi contract and its Polymarket candidates.

On the benchmark an item was given: one Kalshi market and the Polymarket markets of the event the
past project had matched it to. On the Fed folder nobody has matched anything, so candidates are
found the way ``arbscan.semantic_matching.discovery`` finds them (TF-IDF over title, event, label
and rules), and every hit brings the rest of its Polymarket event along, because a Kalshi bucket
can equal a group of Polymarket markets only when the whole group is in front of the model.

The model sees what the benchmark agent saw with ``--rules``: titles plus each side's rule text,
cut to ``FIELD_CAP`` characters. Polymarket markets are numbered 1..n inside an item, as the
benchmark's integer ids were; ``polymarket_ids`` maps them back to condition ids.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any

from arbscan.agents.seeker_folder import FolderContract
from arbscan.semantic_matching.discovery import candidates

TOP_K = 5  # Polymarket markets found per Kalshi contract, before their events are filled in
MOST = 30  # candidates in one item at most; the best-scoring events are kept whole first
FIELD_CAP = 4000  # characters of one rules text that the model is shown (the benchmark's cap)


@dataclass
class Item:
    key: str  # the Kalshi ticker: one item per Kalshi contract
    kalshi: FolderContract
    candidates: list[FolderContract]
    scores: dict[str, float] = field(default_factory=dict)  # by Polymarket condition id

    @property
    def polymarket_ids(self) -> dict[int, str]:
        return {number: contract.external_id for number, contract in enumerate(self.candidates, 1)}

    def bench_item(self) -> dict[str, Any]:
        """The item in the shape ``check.check_sets`` validates a call against."""
        return {
            "ticker": self.kalshi.external_id,
            "series": self.kalshi.series_ref or "",
            "title": self.kalshi.title,
            "sub": self.kalshi.outcome_label or "",
            "candidates": [
                {"id": number, "question": contract.title, "event": contract.event_ref or contract.external_id, "event_title": contract.event_title}
                for number, contract in enumerate(self.candidates, 1)
            ],
        }

    def texts(self) -> dict[Any, dict[str, str]]:
        """The rules the model is shown, in the shape ``check.check_sets`` takes: {"kalshi": {...}, 1: {...}, ...}."""
        out: dict[Any, dict[str, str]] = {}
        if self.kalshi.rules.strip():
            out["kalshi"] = {"rules": _cap(self.kalshi.rules)}
        for number, contract in enumerate(self.candidates, 1):
            if contract.rules.strip():
                out[number] = {"rules": _cap(contract.rules)}
        return out

    def message(self, rel: bool = True) -> dict[str, Any]:
        """The user message: the benchmark agent's record with rules, plus the key the tool call carries back.
        In relations mode every Polymarket market also names its event ("event.polym"), as on the benchmark."""
        texts = self.texts()
        return {
            "key": self.key,
            "series_ticker.kalshi": self.kalshi.series_ref,
            "ticker.kalshi": self.kalshi.external_id,
            "title.kalshi": self.kalshi.title,
            "yes_sub_title.kalshi": self.kalshi.outcome_label,
            "rules.kalshi": texts.get("kalshi"),
            "markets.polym": [
                {
                    "id.polym": number,
                    "question.polym": contract.title,
                    **({"event.polym": contract.event_title or None} if rel else {}),
                    "rules.polym": texts.get(number),
                }
                for number, contract in enumerate(self.candidates, 1)
            ],
        }


def _cap(text: str) -> str:
    text = text.strip()
    return text if len(text) <= FIELD_CAP else text[:FIELD_CAP] + " [cut]"


def _doc(contract: FolderContract) -> dict[str, str]:
    return {"title": contract.title, "event_title": contract.event_title or "", "outcome_label": contract.outcome_label or "", "rules": contract.rules}


def build(contracts: Sequence[FolderContract], *, top_k: int = TOP_K, most: int = MOST, only: Sequence[str] = ()) -> list[Item]:
    """One item per Kalshi contract (or per ticker in ``only``) that has at least one Polymarket candidate."""
    kalshi = [contract for contract in contracts if contract.venue == "KALSHI" and (not only or contract.external_id in only)]
    polymarket = [contract for contract in contracts if contract.venue == "POLYMARKET"]
    by_event: dict[str, list[FolderContract]] = {}
    for contract in polymarket:
        by_event.setdefault(contract.event_ref or contract.external_id, []).append(contract)
    docs = [_doc(contract) for contract in polymarket]
    found: dict[str, list[tuple[float, int]]] = {}
    for left, right, score in candidates([{**_doc(contract), "_key": contract.external_id} for contract in kalshi], docs, top_k=top_k):
        found.setdefault(left["_key"], []).append((score, docs.index(right)))

    items = []
    for contract in kalshi:
        hits = sorted(found.get(contract.external_id, []), reverse=True)
        if not hits:
            continue
        chosen: list[FolderContract] = []
        scores: dict[str, float] = {}
        for score, index in hits:
            hit = polymarket[index]
            scores[hit.external_id] = round(score, 4)
            for member in by_event[hit.event_ref or hit.external_id]:
                if member not in chosen and len(chosen) < most:
                    chosen.append(member)
        items.append(Item(key=contract.external_id, kalshi=contract, candidates=chosen, scores=scores))
    return items


def live_contracts(session: Any) -> list[FolderContract]:
    """The scanner's own open markets, read from its venues by discovery, as the contracts a folder would list.

    This is the live data source: the Fed-decision markets the scanner collects now, each with the
    newest rule text stored for it.
    """
    from datetime import datetime, timezone

    from sqlalchemy import select

    from arbscan.contracts import DataOrigin, MarketStatus
    from arbscan.db.models import MarketRow
    from arbscan.db.queries import rule_version_as_of

    now = datetime.now(timezone.utc)
    out = []
    rows = session.scalars(select(MarketRow).where(MarketRow.data_origin == DataOrigin.LIVE.value, MarketRow.status == MarketStatus.OPEN.value))
    for row in rows:
        rules = rule_version_as_of(session, row.id, now)
        series = (row.event_ref or row.external_id).split("-")[0] if row.venue == "KALSHI" else None
        line = {"venue": row.venue, "id": row.external_id, "title": row.title, "outcome_label": row.outcome_label, "event_ref": row.event_ref,
                "event_title": row.event_title, "series_ref": series, "rules": rules.raw_rules if rules else "", "close_at": row.close_at.isoformat()}  # fmt: skip
        out.append(FolderContract(venue=row.venue, external_id=row.external_id, title=row.title, outcome_label=row.outcome_label, event_ref=row.event_ref,
                                  event_title=row.event_title, series_ref=series, rules=line["rules"], listed_at=None, close_at=row.close_at, url=None, line=line))  # fmt: skip
    out.sort(key=lambda contract: (contract.venue, contract.external_id))
    return out
