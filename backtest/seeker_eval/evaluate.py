#!/usr/bin/env python3
"""How the derived relations held up once the contracts resolved.

    settlement   every relation whose contracts have all resolved: do the outcomes satisfy it, and
                 would each of its baskets have paid what it promises? Also, for the baskets the
                 backtest flagged as arbitrages: what they actually paid.
    leaders      Track B. Of two related contracts the one that resolves first is the leader. When
                 its outcome decides the other (the follower), buy the decided side of the follower
                 at its first price after the leader resolved and hold it: the share of such calls
                 that settlement confirms, and the return after fees.

    demo/backend/.venv/bin/python -I backtest/seeker_eval/evaluate.py settlement --eval /Volumes/T7/data/seeker_eval
    demo/backend/.venv/bin/python -I backtest/seeker_eval/evaluate.py leaders    --eval /Volumes/T7/data/seeker_eval

Outcomes are the venues' own: Kalshi's ``result``, Polymarket's final outcome prices. A relation
that settlement contradicts is not hidden or explained away here; it is listed.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
import time
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path

from arbscan.relations.claims import parse_claim
from arbscan.relations.world import Frame, TooLarge, Unknowable
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import JsonHttp, VenueError


def when(value: str | None) -> datetime | None:
    if not value:
        return None
    text = value.replace("Z", "+00:00").replace(" ", "T")
    if text.endswith("+00"):
        text += ":00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def load(folder: Path, relations: str) -> tuple[dict, list[dict]]:
    contracts = {(row["venue"], row["id"]): row for row in map(json.loads, open(folder / "universe" / "contracts.jsonl", encoding="utf-8"))}
    return contracts, json.loads((folder / relations).read_text())["relations"]


def tier(relation: dict) -> str:
    return relation["strength"] + (" + move cap" if relation.get("needs_move_cap") else "")


def holds(shape: str, outcomes: list[bool]) -> bool:
    """Whether resolved outcomes satisfy a relation. ``outcomes`` follow the relation's member order."""
    if shape == "SAME":
        return outcomes[0] == outcomes[1]
    if shape == "OPPOSITE":
        return outcomes[0] != outcomes[1]
    if shape == "IMPLIES":
        return not (outcomes[0] and not outcomes[1])
    if shape == "ONE_OF":
        return sum(outcomes) == 1
    if shape == "AT_MOST_ONE":
        return sum(outcomes) <= 1
    if shape == "SAME_AS_SET":
        return sum(outcomes[1:]) <= 1 and outcomes[0] == (sum(outcomes[1:]) == 1)
    if shape == "LOCKED":
        return True
    raise ValueError(shape)


def informative(shape: str, outcomes: list[bool]) -> bool:
    """Whether the outcomes could have contradicted the relation - "A implies B" says nothing when A did not happen."""
    if shape == "IMPLIES":
        return outcomes[0] or not outcomes[1]
    if shape == "AT_MOST_ONE":
        return sum(outcomes) >= 1
    return True


def run_settlement(args: argparse.Namespace) -> int:
    contracts, relations = load(args.eval, args.relations)
    result = {key: (row["result"] == "yes") if row.get("result") in ("yes", "no") else None for key, row in contracts.items()}
    groups: dict[tuple[str, str, str], dict] = defaultdict(lambda: {"relations": 0, "resolved": 0, "hold": 0, "informative": 0, "informative_hold": 0, "baskets": 0, "baskets_paid": 0})
    violations, rows = [], []
    for relation in relations:
        key = (relation["type"], tier(relation), "cross-venue" if relation["cross_venue"] else "one venue")
        group = groups[key]
        group["relations"] += 1
        outcomes = [result[(member["venue"], member["id"])] for member in relation["members"]]
        if any(outcome is None for outcome in outcomes):
            continue
        ok, tells = holds(relation["shape"], outcomes), informative(relation["shape"], outcomes)
        group["resolved"] += 1
        group["hold"] += ok
        group["informative"] += tells
        group["informative_hold"] += tells and ok
        paid = []
        for basket in relation["baskets"]:
            payout = sum((leg["side"] == "YES") == result[(leg["venue"], leg["id"])] for leg in basket["legs"])
            group["baskets"] += 1
            group["baskets_paid"] += payout >= basket["floor"]
            paid.append({"basket": basket["name"], "floor": basket["floor"], "paid": payout})
        rows.append({"relation": relation["key"], "type": relation["type"], "shape": relation["shape"], "strength": tier(relation), "cross_venue": relation["cross_venue"], "holds": ok, "informative": tells, "baskets": paid})
        if not ok:
            violations.append({
                "relation": relation["key"], "type": relation["type"], "shape": relation["shape"], "strength": tier(relation), "statement": relation["statement"],
                "members": [{"venue": m["venue"], "id": m["id"], "label": m["label"], "event": m["event"], "resolved": "yes" if outcome else "no", "settled_at": contracts[(m["venue"], m["id"])].get("settled_at")} for m, outcome in zip(relation["members"], outcomes)],
                "baskets": paid,
            })  # fmt: skip

    # The baskets the backtest flagged, at settlement.
    flagged = []
    episodes_file = args.eval / args.backtest / "episodes.csv"
    if episodes_file.exists():
        by_key = {relation["key"]: relation for relation in relations}
        per_basket: dict[tuple[str, str], dict] = {}
        for row in csv.DictReader(open(episodes_file)):
            item = per_basket.setdefault((row["relation"], row["basket"]), {"relation": row["relation"], "basket": row["basket"], "type": row["type"], "strength": row["strength"], "floor": int(row["floor"]), "episodes": 0, "best_net": Decimal(0), "best_qty": Decimal(0)})
            item["episodes"] += 1
            if Decimal(row["peak_net"]) > item["best_net"]:
                item["best_net"], item["best_qty"] = Decimal(row["peak_net"]), Decimal(row["peak_qty"])
        for (relation_key, name), item in per_basket.items():
            relation = by_key.get(relation_key)
            if relation is None:  # a mixed partition: its legs are chosen per moment, so it has no fixed payout
                continue
            basket = next(basket for basket in relation["baskets"] if basket["name"] == name)
            outcomes = [result[(leg["venue"], leg["id"])] for leg in basket["legs"]]
            item["tier"] = tier(relation)
            if any(outcome is None for outcome in outcomes):
                item["status"] = "not resolved yet"
            else:
                payout = sum((leg["side"] == "YES") == outcome for leg, outcome in zip(basket["legs"], outcomes))
                item.update(status="paid in full" if payout >= item["floor"] else "PAID LESS", paid=payout, realised_best=str(item["best_net"] + (payout - item["floor"]) * item["best_qty"]))
            item["best_net"], item["best_qty"] = str(item["best_net"]), str(item["best_qty"])
            flagged.append(item)

    out = args.eval / "evaluation"
    out.mkdir(exist_ok=True)
    (out / "settlement.json").write_text(json.dumps({"relations_file": args.relations, "groups": {" | ".join(key): value for key, value in sorted(groups.items())}, "violations": violations, "flagged_baskets": flagged, "relations": rows}, indent=1) + "\n")
    print(f"{'type':<14}{'strength':<32}{'where':<12}{'relations':>10}{'resolved':>9}{'hold':>6}{'could fail':>11}{'held':>6}{'baskets':>8}{'paid':>6}")
    for key, value in sorted(groups.items()):
        print(f"{key[0]:<14}{key[1]:<32}{key[2]:<12}{value['relations']:>10}{value['resolved']:>9}{value['hold']:>6}{value['informative']:>11}{value['informative_hold']:>6}{value['baskets']:>8}{value['baskets_paid']:>6}")
    total = {name: sum(value[name] for value in groups.values()) for name in ("relations", "resolved", "hold", "informative", "informative_hold", "baskets", "baskets_paid")}
    print(f"{'ALL':<58}{total['relations']:>10}{total['resolved']:>9}{total['hold']:>6}{total['informative']:>11}{total['informative_hold']:>6}{total['baskets']:>8}{total['baskets_paid']:>6}")
    print(f"\n{len(violations)} relations contradicted by settlement:")
    for item in violations[: args.show]:
        print(f"  {item['type']} {item['shape']} {item['strength']}: " + " | ".join(f"{m['venue'][:1]}:{(m['id'] if m['venue'] == 'KALSHI' else m['event'])[:34]}[{(m['label'] or '').strip()[:18]}]={m['resolved']}" for m in item["members"]))
    if flagged:
        status = defaultdict(int)
        for item in flagged:
            status[item["status"]] += 1
        print(f"\nBaskets the backtest flagged: {dict(status)}")
        for item in flagged:
            if item["status"] == "PAID LESS":
                print(f"  PAID LESS: {item['relation'][:110]} [{item['basket']}] promised {item['floor']}, paid {item['paid']}; best episode ${item['best_net']} would have ended at ${item['realised_best']}")
    return 0


# --------------------------------------------------------------------------------------------
# Leaders and followers
# --------------------------------------------------------------------------------------------


def decided_side(shape: str, leader_first: bool, leader_outcome: bool) -> bool | None:
    """The follower's outcome that the leader's outcome forces, or None when it forces nothing."""
    if shape == "SAME":
        return leader_outcome
    if shape == "OPPOSITE":
        return not leader_outcome
    if shape == "IMPLIES":  # members are (narrower, wider)
        if leader_first:
            return True if leader_outcome else None  # the narrower happened, so the wider must
        return None if leader_outcome else False  # the wider failed, so the narrower must
    return None


def kalshi_first_quote(http: JsonHttp, cache: Path, contract: dict, after: datetime, pause: float) -> dict | None:
    """The first minute bar after a moment: the real best bid and ask of the follower."""
    ticker = contract["id"]
    start = int(after.timestamp())
    path = cache / f"kalshi_{ticker}_{start}.json"
    if not path.exists():
        bars: list[dict] = []
        for template in (f"{kalshi_venue.DEFAULT_BASE}/historical/markets/{ticker}/candlesticks", f"{kalshi_venue.DEFAULT_BASE}/series/{contract['series_ref']}/markets/{ticker}/candlesticks"):
            try:
                bars = http.get(template, {"start_ts": start, "end_ts": start + 3 * 86400, "period_interval": 1}).get("candlesticks") or []
            except VenueError:
                bars = []
            time.sleep(pause)
            if bars:
                break
        path.write_text(json.dumps(bars))
    for bar in json.loads(path.read_text()):
        if int(bar["end_period_ts"]) > start and (bar.get("yes_ask") or {}).get("close") is not None:
            return {"at": datetime.fromtimestamp(int(bar["end_period_ts"]), tz=timezone.utc), "yes_bid": Decimal(str(bar["yes_bid"]["close"])), "yes_ask": Decimal(str(bar["yes_ask"]["close"]))}
    return None


def polymarket_first_trade(client: polymarket_venue.PolymarketClient, cache: Path, contract: dict, after: datetime) -> dict | None:
    path = cache / f"polymarket_{contract['id'][:18]}_{int(after.timestamp())}.json"
    if not path.exists():
        try:
            trades = client.trades(contract["id"], after)
        except VenueError:
            trades = []
        path.write_text(json.dumps(trades))
    trades = sorted(json.loads(path.read_text()), key=lambda trade: int(trade["timestamp"]))
    yes_token = contract["tokens"]["YES"]
    for trade in trades:
        if int(trade["timestamp"]) > after.timestamp():
            price = Decimal(str(trade["price"]))
            token = str(trade.get("token_id") or trade.get("asset") or "")
            return {"at": datetime.fromtimestamp(int(trade["timestamp"]), tz=timezone.utc), "yes_price": price if token == yes_token else 1 - price, "size": str(trade.get("size"))}
    return None


def knowable(folder: Path, claims: dict, key: tuple[str, str], settled: datetime, cache: dict) -> bool | None:
    """Whether a contract's outcome could be known, by its own rules, on the day it was resolved.

    The rate path is rebuilt as it stood the day after the resolution; if the contract's claim can
    still come out either way from there, the venue resolved it before the facts existed. None when
    the claim is not one the model can evaluate.
    """
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from reference import load_world

    day = (settled + timedelta(days=1)).date()
    claim = claims.get(key)
    if claim is None:
        return None
    try:
        frame = cache.setdefault(day, Frame(load_world(folder / "universe", day)))
        frame.register(claim)
        item = frame.compile(claim)
        table = frame.table([item])
    except (Unknowable, TooLarge, SystemExit):
        return None
    return frame.mask(item, table) in (0, table.full)


def run_leaders(args: argparse.Namespace) -> int:
    contracts, relations = load(args.eval, args.relations)
    claims = {}
    for row in map(json.loads, open(args.eval / args.claims, encoding="utf-8")):
        try:
            claims[(row["venue"], row["id"])] = parse_claim(row["claim"])
        except ValueError:
            pass
    worlds: dict = {}
    cache = args.eval / "evaluation" / "leader_prices"
    cache.mkdir(parents=True, exist_ok=True)
    http = JsonHttp(timeout=30.0, attempts=4, backoff=2.0)
    client = polymarket_venue.PolymarketClient(http)
    calls, skipped = [], defaultdict(int)
    try:
        for relation in relations:
            if relation["shape"] not in ("SAME", "OPPOSITE", "IMPLIES"):
                continue
            rows = [contracts[(member["venue"], member["id"])] for member in relation["members"]]
            times = [when(row.get("settled_at")) for row in rows]
            outcomes = [(row["result"] == "yes") if row.get("result") in ("yes", "no") else None for row in rows]
            if any(value is None for value in times + outcomes):
                skipped["not both resolved"] += 1
                continue
            if abs((times[0] - times[1]).total_seconds()) < args.min_gap:
                skipped["resolved together"] += 1
                continue
            lead = 0 if times[0] < times[1] else 1
            follow = 1 - lead
            side = decided_side(relation["shape"], lead == 0, outcomes[lead])
            if side is None:
                skipped["the leader's outcome decided nothing"] += 1
                continue
            leader_ref = (rows[lead]["venue"], rows[lead]["id"])
            premature = knowable(args.eval, claims, leader_ref, times[lead], worlds) is False
            follower = rows[follow]
            if follower["venue"] == "KALSHI":
                quote = kalshi_first_quote(http, cache, follower, times[lead], args.pause)
                price = None if quote is None else (quote["yes_ask"] if side else 1 - quote["yes_bid"])
                basis = "first minute's ask"
            else:
                quote = polymarket_first_trade(client, cache, follower, times[lead])
                price = None if quote is None else (quote["yes_price"] if side else 1 - quote["yes_price"])
                basis = "first trade"
            if quote is None or price is None or not Decimal(0) < price < Decimal(1):
                skipped["no price for the follower after the leader resolved"] += 1
                continue
            fee_fields = follower["fee"]
            rate = Decimal("0.07") * Decimal(str(fee_fields.get("fee_multiplier") or 1)) if follower["venue"] == "KALSHI" else (Decimal(str(fee_fields.get("rate") or 0)) if fee_fields.get("enabled") else Decimal(0))
            fee = rate * price * (1 - price)
            right = outcomes[follow] == side
            calls.append({
                "relation": relation["key"], "type": relation["type"], "shape": relation["shape"], "strength": tier(relation), "cross_venue": relation["cross_venue"],
                "leader": f"{rows[lead]['venue']}:{rows[lead]['id']}", "leader_resolved": "yes" if outcomes[lead] else "no", "leader_at": times[lead].isoformat(),
                "follower": f"{follower['venue']}:{follower['id']}", "follower_label": (follower.get("outcome_label") or "").strip(), "follower_event": follower.get("event_ref"),
                "bought": "YES" if side else "NO", "price": str(price), "price_basis": basis, "price_at": quote["at"].isoformat(), "fee": str(fee),
                "follower_resolved": "yes" if outcomes[follow] else "no", "follower_at": times[follow].isoformat(), "confirmed": right, "leader_premature": premature,
                "return": float(((1 if right else 0) - price - fee) / (price + fee)), "hours_held": round((times[follow] - quote["at"]).total_seconds() / 3600, 2),
            })  # fmt: skip
    finally:
        http.close()

    # One follower can be decided by several leaders at once; the trade is made once, at the earliest leader.
    trades: dict[tuple[str, str], dict] = {}
    for call in sorted(calls, key=lambda item: item["leader_at"]):
        trades.setdefault((call["follower"], call["bought"]), call)
    cutoff = when(args.cutoff)
    out = args.eval / "evaluation"
    (out / "leaders.json").write_text(json.dumps({"relations_file": args.relations, "skipped": dict(skipped), "calls": calls, "trades": list(trades.values())}, indent=1) + "\n")

    def report(name: str, items: list[dict]) -> None:
        if not items:
            print(f"{name}: none")
            return
        right = sum(item["confirmed"] for item in items)
        returns = [item["return"] for item in items]
        tradable = [item for item in items if Decimal(item["price"]) < Decimal("0.999")]
        print(f"{name}: {len(items)} calls, {right} confirmed by settlement ({right / len(items):.1%}); mean return {sum(returns) / len(returns):+.3%}, total on $1 each {sum(returns):+.3f}; {len(tradable)} priced below 0.999, mean return {(sum(i['return'] for i in tradable) / len(tradable)) if tradable else 0:+.3%}")

    print(f"skipped: {dict(skipped)}")
    report("every relation-level call", calls)
    report("one trade per follower", list(trades.values()))
    sound = [call for call in calls if not call["leader_premature"]]
    sound_trades: dict[tuple[str, str], dict] = {}
    for call in sorted(sound, key=lambda item: item["leader_at"]):
        sound_trades.setdefault((call["follower"], call["bought"]), call)
    print(f"{len(calls) - len(sound)} calls rest on a leader that was resolved before its outcome could be known by its own rules; without them:")
    report("  every relation-level call", sound)
    report("  one trade per follower", list(sound_trades.values()))
    report(f"  one trade per follower, follower resolving after {args.cutoff}", [item for item in sound_trades.values() if when(item["follower_at"]) > cutoff])
    report(f"  of those, follower resolving after {args.cutoff}", [item for item in trades.values() if when(item["follower_at"]) > cutoff])
    for shape in ("SAME", "OPPOSITE", "IMPLIES"):
        report(f"  calls from {shape}", [item for item in calls if item["shape"] == shape])
    worst = sorted(trades.values(), key=lambda item: item["return"])
    for item in worst[:3] + sorted(trades.values(), key=lambda item: -item["return"])[: args.show]:
        print(f"  {item['return']:+.3%} bought {item['bought']} of {item['follower'][:48]} [{item['follower_label'][:20]}] at {item['price']} ({item['price_basis']}, {item['price_at'][:16]}) after {item['leader'][:44]} resolved {item['leader_resolved']}; held {item['hours_held']} h; confirmed {item['confirmed']}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    commands = parser.add_subparsers(dest="command", required=True)
    for name, handler in (("settlement", run_settlement), ("leaders", run_leaders)):
        sub = commands.add_parser(name)
        sub.add_argument("--eval", type=Path, required=True)
        sub.add_argument("--relations", default="universe/relations_reference.json")
        sub.add_argument("--backtest", default="backtest_full", help="the backtest output folder under --eval")
        sub.add_argument("--claims", default="universe/reference_claims.jsonl")
        sub.add_argument("--show", type=int, default=12)
        sub.add_argument("--min-gap", type=float, default=300.0, help="leaders: seconds between the two resolutions below which they count as resolving together")
        sub.add_argument("--cutoff", default="2026-06-30T00:00:00+00:00", help="leaders: report separately the followers that resolve after this moment (the model's training cutoff)")
        sub.add_argument("--pause", type=float, default=0.4)
        sub.set_defaults(handler=handler)
    args = parser.parse_args()
    return args.handler(args)


if __name__ == "__main__":
    sys.exit(main())
