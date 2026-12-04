#!/usr/bin/env python3
"""Read a finished backtest: per relation type, what could be bought against what a price chart shows.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/report.py /Volumes/T7/data/seeker_eval/backtest_full

For every relation type, tier (strict / only if no unscheduled move / resting on a cap on the size
of a move) and place (one venue or across both) it prints and writes to ``by_type.json``:

  relations priced, relations with at least one executable episode, the episodes, how long they
  lasted (median, 90th percentile, how many over a minute), the profit per unit at the best moment,
  dollars at the first moment and at the best moment of each episode, and the same count at last
  traded prices.

``examples.json`` holds, per group, the relations that paid most: legs with the prices and sizes
at the best moment, cost per unit, units, dollars, how long the episode lasted, and whether every
Kalshi book in it was rebuilt without a gap.

Dollars are summed over episodes: the same resting orders can be counted again when an episode
closes and reopens, so a sum is an upper bound on what one trader could have taken.
"""

from __future__ import annotations

import argparse
import collections
import csv
import json
import statistics
import sys
from decimal import Decimal
from pathlib import Path


def truthy(value) -> bool:
    return value in (True, "True")


def tier(row: dict) -> str:
    base = "strict" if row["strength"] == "STRICT" else "if no unscheduled move"
    return base + (" + move cap" if truthy(row.get("needs_move_cap")) else "")


def group(row: dict) -> tuple[str, str, str]:
    return row["type"], tier(row), "cross-venue" if truthy(row["cross_venue"]) else "one venue"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("folder", type=Path, help="a backtest output folder")
    parser.add_argument("--top", type=int, default=3, help="examples kept per group")
    args = parser.parse_args()
    summary = json.loads((args.folder / "summary.json").read_text())
    episodes = list(csv.DictReader(open(args.folder / "episodes.csv", newline="")))
    last = list(csv.DictReader(open(args.folder / "last_trade_episodes.csv", newline="")))

    by_episode, by_last = collections.defaultdict(list), collections.defaultdict(list)
    relations, with_arb, with_last, never_priced = (collections.defaultdict(set) for _ in range(4))
    statements = {}
    for row in episodes:
        by_episode[group(row)].append(row)
        with_arb[group(row)].add(row["relation"])
    for row in last:
        by_last[group(row)].append(row)
        with_last[group(row)].add(row["relation"])
    priced_hours: dict[str, float] = collections.defaultdict(float)
    for basket in summary["baskets"]:
        relations[group(basket)].add(basket["relation"])
        statements[basket["relation"]] = basket["statement"]
        priced_hours[basket["relation"]] = max(priced_hours[basket["relation"]], basket["priced_hours"])
    for basket in summary["baskets"]:
        if priced_hours[basket["relation"]] == 0:
            never_priced[group(basket)].add(basket["relation"])

    table, examples = [], []
    header = f"{'type':<14}{'tier':<34}{'where':<12}{'rel':>4}{'0h':>4}{'arb':>4}{'eps':>7}{'med s':>9}{'p90 s':>10}{'>60s':>6}{'c/unit':>8}{'$ first':>10}{'$ best':>10}{'$ max':>9} |{'LT rel':>7}{'LT eps':>7}{'LT med s':>10}{'LT c/u':>8}"
    print(header)
    for key in sorted(relations):
        rows, prints = by_episode.get(key, []), by_last.get(key, [])
        seconds = sorted(float(row["seconds"]) for row in rows)
        cents = [float(row["peak_net_per_unit"]) * 100 for row in rows]
        last_seconds = [float(row["seconds"]) for row in prints]
        last_cents = [float(row["peak_net_per_unit"]) * 100 for row in prints]
        entry = {
            "type": key[0], "tier": key[1], "where": key[2], "relations": len(relations[key]), "relations_never_priced": len(never_priced[key]), "relations_with_arb": len(with_arb[key]),
            "episodes": len(rows), "median_s": statistics.median(seconds) if seconds else None, "p90_s": seconds[int(0.9 * (len(seconds) - 1))] if seconds else None,
            "over_60s": sum(value > 60 for value in seconds), "cents_per_unit_median": statistics.median(cents) if cents else None,
            "usd_first": float(sum((Decimal(row["open_net"]) for row in rows), Decimal(0))), "usd_best": float(sum((Decimal(row["peak_net"]) for row in rows), Decimal(0))),
            "usd_max": float(max((Decimal(row["peak_net"]) for row in rows), default=Decimal(0))),
            "lt_relations": len(with_last[key]), "lt_episodes": len(prints), "lt_median_s": statistics.median(last_seconds) if last_seconds else None,
            "lt_cents_per_unit_median": statistics.median(last_cents) if last_cents else None,
        }  # fmt: skip
        table.append(entry)

        def show(value, width: int, digits: int = 1) -> str:
            return f"{value:>{width}.{digits}f}" if value is not None else f"{'-':>{width}}"

        print(
            f"{key[0]:<14}{key[1]:<34}{key[2]:<12}{entry['relations']:>4}{entry['relations_never_priced']:>4}{entry['relations_with_arb']:>4}{entry['episodes']:>7}{show(entry['median_s'], 9)}{show(entry['p90_s'], 10)}{entry['over_60s']:>6}"
            f"{show(entry['cents_per_unit_median'], 8, 2)}{entry['usd_first']:>10.2f}{entry['usd_best']:>10.2f}{entry['usd_max']:>9.2f} |{entry['lt_relations']:>7}{entry['lt_episodes']:>7}{show(entry['lt_median_s'], 10)}{show(entry['lt_cents_per_unit_median'], 8, 2)}"
        )
        seen: set[str] = set()
        for row in sorted(rows, key=lambda item: -Decimal(item["peak_net"])):
            if row["relation"] in seen:
                continue
            seen.add(row["relation"])
            mine = [item for item in rows if item["relation"] == row["relation"]]
            examples.append({
                "type": key[0], "tier": key[1], "where": key[2], "relation": row["relation"], "statement": statements.get(row["relation"]), "basket": row["basket"], "pays_at_least": int(row["floor"]),
                "legs_at_best": row["peak_legs"], "cost_per_unit": row["peak_cost_per_unit"], "units": row["peak_qty"], "usd": row["peak_net"], "cents_per_unit": round(float(row["peak_net_per_unit"]) * 100, 3),
                "start": row["start"], "seconds": float(row["seconds"]), "ended": row["reason"], "kalshi_verified": truthy(row["kalshi_verified"]), "usd_one_second_later": row["net_after_1s"],
                "episodes_of_this_relation": len(mine), "seconds_open_of_this_relation": round(sum(float(item["seconds"]) for item in mine), 1),
                "last_trade_episodes_of_this_relation": sum(1 for item in prints if item["relation"] == row["relation"]),
            })  # fmt: skip
            if len(seen) >= args.top:
                break
    (args.folder / "by_type.json").write_text(json.dumps(table, indent=1) + "\n")
    (args.folder / "examples.json").write_text(json.dumps(examples, indent=1) + "\n")

    executable, charted = {row["relation"] for row in episodes}, {row["relation"] for row in last}
    never = {relation for members in never_priced.values() for relation in members}
    print(f"\nrelations in the file {summary.get('relations', '?')}; with a book for every leg {summary.get('relations_with_books', summary['relations_priced'])}; of those never priced (a book missing all window) {len(never)}")
    print(f"executable: {len(episodes):,} episodes in {len(executable)} relations; at last traded prices: {len(last):,} 'opportunities' in {len(charted)} relations ({len(charted - executable)} of them never executable)")
    print(f"time open, summed over baskets: executable {sum(float(row['seconds']) for row in episodes) / 3600:.0f} h, last-trade {sum(float(row['seconds']) for row in last) / 3600:.0f} h")
    print(f"dollars, summed over episodes: at the first moment {sum((Decimal(row['open_net']) for row in episodes), Decimal(0)):.2f}, at the best moment {sum((Decimal(row['peak_net']) for row in episodes), Decimal(0)):.2f}")
    lengths = [float(row["seconds"]) for row in episodes]
    worth = [Decimal(row["peak_net"]) for row in episodes]
    cents = [float(row["peak_net_per_unit"]) * 100 for row in episodes]
    last_lengths = [float(row["seconds"]) for row in last]
    last_cents = [float(row["peak_net_per_unit"]) * 100 for row in last]
    if lengths:
        print(f"executable episodes: median {statistics.median(lengths):.1f}s, {sum(value < 1 for value in lengths):,} under a second, {sum(value < 60 for value in lengths):,} under a minute, {sum(value > 3600 for value in lengths):,} over an hour; "
              f"median {statistics.median(cents):.2f}c a unit; {sum(value < Decimal('0.10') for value in worth):,} worth under ten cents, {sum(value > 100 for value in worth):,} over $100")  # fmt: skip
        print(f"episodes with every Kalshi book rebuilt without a gap at both ends: {sum(truthy(row['kalshi_verified']) for row in episodes):,} of {len(episodes):,}")
    if last_lengths:
        print(f"last-trade 'opportunities': median {statistics.median(last_lengths):.1f}s, median {statistics.median(last_cents):.2f}c a unit")
    print("\nBest relations per group:")
    for item in examples:
        print(f"## {item['type']} | {item['tier']} | {item['where']}: ${float(item['usd']):.2f} on {float(item['units']):.2f} units ({item['cents_per_unit']:.2f}c/unit, cost {item['cost_per_unit']} for a payout of {item['pays_at_least']}), {item['start'][:19]} for {item['seconds']:.1f}s ({item['ended']}), verified={item['kalshi_verified']}, {item['episodes_of_this_relation']} episodes / {item['seconds_open_of_this_relation']:.0f}s open in all")
        print(f"     {item['statement']}")
        print(f"     [{item['basket']}] {item['legs_at_best'][:300]}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
