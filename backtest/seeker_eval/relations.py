#!/usr/bin/env python3
"""Derive the relations among the window's contracts from a set of claims.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/relations.py /Volumes/T7/data/seeker_eval/universe \
        --claims reference_claims.jsonl --as-of 2026-05-14 --out relations_reference.json

``--claims`` is any file of lines with ``venue``, ``id``, ``event``, ``label`` and ``claim`` - the
reference claims, or the ones the Seeker's model extracted. The same code derives from either, so
a difference between the two outputs is a difference between the claims.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from datetime import date
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # -I keeps the script's folder off the path

from arbscan.relations.claims import describe, parse_claim  # noqa: E402
from arbscan.relations.derive import Contract, Relation, derive, reduce_subsets  # noqa: E402
from arbscan.relations.world import Frame  # noqa: E402
from reference import load_world  # noqa: E402


def load_contracts(path: Path) -> list[Contract]:
    contracts = []
    for line in open(path, encoding="utf-8"):
        row = json.loads(line)
        contracts.append(Contract(venue=row["venue"], id=row["id"], claim=parse_claim(row["claim"]), event=row.get("event"), title=row.get("title") or "", label=row.get("label")))
    return contracts


def relation_json(relation: Relation) -> dict:
    return {
        "key": relation.key,
        "type": relation.type.value,
        "shape": relation.shape.value,
        "strength": relation.strength.value,
        "cross_venue": relation.cross_venue,
        "statement": relation.statement,
        "must_hold": relation.must_hold,
        "outcome": relation.outcome,
        "needs_move_cap": relation.needs_move_cap,
        "notes": relation.notes,
        "members": [
            {"venue": member.venue, "id": member.id, "event": member.event, "label": member.label, "title": member.title, "claim": describe(member.claim), "decided_by": str(day) if day else None}
            for member, day in zip(relation.members, relation.horizons)
        ],
        "baskets": [
            {"name": basket.name, "floor": basket.floor, "exact": basket.exact, "when": basket.when, "legs": [{"venue": leg.venue, "id": leg.id, "side": leg.side} for leg in basket.legs]}
            for basket in relation.baskets
        ],
    }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("folder", type=Path)
    parser.add_argument("--claims", default="reference_claims.jsonl")
    parser.add_argument("--as-of", default="2026-05-14", help="the day from which the future is open; everything before it is settled")
    parser.add_argument("--out", default="relations_reference.json")
    parser.add_argument("--keep-implied", action="store_true", help="keep the subset relations that follow from two others")
    args = parser.parse_args()

    world = load_world(args.folder, date.fromisoformat(args.as_of))
    contracts = load_contracts(args.folder / args.claims)
    began = time.time()
    result = derive(Frame(world), contracts)
    relations = result.relations if args.keep_implied else reduce_subsets(result.relations)
    seconds = time.time() - began

    summary = Counter(
        (relation.type.value, relation.shape.value, relation.strength.value + (" + move cap" if relation.needs_move_cap else ""), "cross-venue" if relation.cross_venue else "one venue") for relation in relations
    )
    payload = {
        "as_of": args.as_of,
        "claims": args.claims,
        "world": {"level_bps": world.level_bps, "history": [[str(move.on), move.bps] for move in world.history]},
        "contracts": len(contracts),
        "modelled": len(contracts) - len(result.skipped),
        "skipped": [{"venue": item.contract.venue, "id": item.contract.id, "reason": item.reason} for item in result.skipped],
        "comparisons": result.compared,
        "refused": result.refused,
        "relations_before_reduction": len(result.relations),
        "relations": [relation_json(relation) for relation in relations],
    }
    (args.folder / args.out).write_text(json.dumps(payload, indent=1, ensure_ascii=False) + "\n")
    print(f"{len(contracts)} contracts, {payload['modelled']} modelled; {result.compared:,} comparisons ({result.refused} refused) in {seconds:.0f}s")
    print(f"{len(result.relations):,} relations, {len(relations):,} after dropping subsets that follow from others")
    for (kind, shape, strength, where), count in sorted(summary.items()):
        print(f"  {kind:<14} {shape:<12} {strength:<31} {where:<12} {count:>5}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
