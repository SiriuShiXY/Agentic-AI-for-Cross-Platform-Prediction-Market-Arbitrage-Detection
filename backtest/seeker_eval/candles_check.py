#!/usr/bin/env python3
"""Price the Kalshi-only relations whose order books are not on disk, from Kalshi's minute quotes.

For contracts outside the pmxt extract (the yearly cut counts, "next hike by", the emergency-cut
buckets ...) Kalshi still serves the best bid and ask of every minute. That is enough to say
whether a basket could be bought below what it pays, and for how long - not how much of it: the
candlesticks carry no sizes.

Each minute a leg is priced at the worst quote Kalshi showed during that minute (highest ask to
buy YES, lowest bid to buy NO at one minus it), so a basket only counts when it held against the
whole minute. A minute without a bar means the last quote still stood. Fees: 0.07 x p x (1 - p)
per leg, unrounded, since no size is known to round on.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/candles_check.py /Volumes/T7/data/seeker_eval
"""

from __future__ import annotations

import argparse
import glob
import json
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path

FEE = 0.07


def series(folder: Path, ticker: str, start: int, end: int) -> list[tuple[float | None, float | None]] | None:
    """Per minute from start to end: (worst ask of YES, worst bid of YES); None where nothing is quoted yet."""
    found = sorted(glob.glob(str(folder / f"{ticker}_*.json")))
    if not found:
        return None
    bars = {int(bar["end_period_ts"]): bar for bar in json.loads(Path(found[-1]).read_text())}
    out: list[tuple[float | None, float | None]] = []
    ask = bid = None  # the quote standing since the last bar: its closing values

    def number(side: dict | None, name: str) -> float | None:
        side = side or {}
        value = side.get(name) if side.get(name) is not None else side.get(f"{name}_dollars")  # archived bars say "close", live ones "close_dollars"
        if value is None:
            return None
        price = float(value)
        return price if 0 < price < 1 else None

    for minute in range(start + 60, end + 60, 60):
        bar = bars.get(minute)
        if bar is None:
            out.append((ask, bid))
            continue
        high_ask, low_bid = number(bar.get("yes_ask"), "high"), number(bar.get("yes_bid"), "low")
        out.append((high_ask, low_bid))
        ask, bid = number(bar.get("yes_ask"), "close"), number(bar.get("yes_bid"), "close")
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("root", type=Path)
    parser.add_argument("--relations", default="universe/relations_reference.json")
    parser.add_argument("--start", default="2026-05-14T14:00:00")
    parser.add_argument("--end", default="2026-05-23T00:00:00")
    args = parser.parse_args()
    start = int(datetime.fromisoformat(args.start).replace(tzinfo=timezone.utc).timestamp())
    end = int(datetime.fromisoformat(args.end).replace(tzinfo=timezone.utc).timestamp())
    folder = args.root / "kalshi_official" / "candles"
    relations = json.loads((args.root / args.relations).read_text())["relations"]
    quotes: dict[str, list | None] = {}

    def quote(ticker: str) -> list | None:
        if ticker not in quotes:
            quotes[ticker] = series(folder, ticker, start, end)
        return quotes[ticker]

    rows, groups = [], defaultdict(lambda: {"relations": 0, "with_arbitrage": 0, "episodes": 0, "minutes": 0, "best": 0.0})
    for relation in relations:
        if any(member["venue"] != "KALSHI" or quote(member["id"]) is None for member in relation["members"]):
            continue
        tier = relation["strength"] + (" + move cap" if relation.get("needs_move_cap") else "")
        group = groups[(relation["type"], tier)]
        group["relations"] += 1
        hit = False
        for basket in relation["baskets"]:
            legs = [(quote(leg["id"]), leg["side"]) for leg in basket["legs"]]
            episodes, open_since, best, best_at, minutes = [], None, 0.0, None, 0
            for index in range(len(legs[0][0])):
                cost = fee = 0.0
                for data, side in legs:
                    ask, bid = data[index]
                    price = ask if side == "YES" else (1 - bid if bid is not None else None)
                    if price is None:
                        cost = None
                        break
                    cost += price
                    fee += FEE * price * (1 - price)
                net = None if cost is None else basket["floor"] - cost - fee
                if net is not None and net > 1e-9:
                    minutes += 1
                    if open_since is None:
                        open_since = index
                    if net > best:
                        best, best_at = net, index
                elif open_since is not None:
                    episodes.append(index - open_since)
                    open_since = None
            if open_since is not None:
                episodes.append(len(legs[0][0]) - open_since)
            if episodes:
                hit = True
                group["episodes"] += len(episodes)
                group["minutes"] += minutes
                group["best"] = max(group["best"], best)
                at = datetime.fromtimestamp(start + 60 * (best_at + 1), tz=timezone.utc).strftime("%Y-%m-%dT%H:%MZ")
                rows.append({
                    "relation": relation["key"], "type": relation["type"], "tier": tier, "statement": relation["statement"], "basket": basket["name"], "floor": basket["floor"],
                    "episodes": len(episodes), "minutes": minutes, "longest_minutes": max(episodes), "best_net_per_unit": round(best, 4), "best_at": at,
                    "legs_at_best": [f"{leg['id']} {leg['side']} @ {(data[best_at][0] if leg['side'] == 'YES' else 1 - data[best_at][1]):.3f}" for leg, (data, _) in zip(basket["legs"], legs)],
                })  # fmt: skip
        group["with_arbitrage"] += hit
    out = args.root / "evaluation"
    out.mkdir(exist_ok=True)
    (out / "candles_check.json").write_text(json.dumps({"window": [args.start, args.end], "groups": {f"{kind} | {tier}": value for (kind, tier), value in sorted(groups.items())}, "baskets": sorted(rows, key=lambda row: -row["best_net_per_unit"])}, indent=1) + "\n")
    print(f"{'type':<14}{'tier':<32}{'relations':>10}{'with arb':>9}{'episodes':>9}{'minutes':>9}{'best c/unit':>12}")
    for (kind, tier), value in sorted(groups.items()):
        print(f"{kind:<14}{tier:<32}{value['relations']:>10}{value['with_arbitrage']:>9}{value['episodes']:>9}{value['minutes']:>9}{value['best'] * 100:>12.2f}")
    for row in sorted(rows, key=lambda row: -row["best_net_per_unit"])[:12]:
        print(f"  {row['best_net_per_unit'] * 100:>6.2f}c/unit  {row['type']} {row['tier']}: {row['minutes']} min in {row['episodes']} stretches (longest {row['longest_minutes']} min), best at {row['best_at']}: {' + '.join(row['legs_at_best'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
