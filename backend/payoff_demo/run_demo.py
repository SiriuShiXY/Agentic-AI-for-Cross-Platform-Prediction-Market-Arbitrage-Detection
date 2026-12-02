"""
run_demo.py: run the whole pipeline step by step on MADE-UP data.

Usage:
    cd backend && uv run python payoff_demo/run_demo.py      # all 10 scenarios (1 to 8, 9a, 9b)
    cd backend && uv run python payoff_demo/run_demo.py 1 4 9a   # only the scenarios you name

The four demo_*.json files copy the STRUCTURE of Xiaowen's Kalshi record and Michael's
Polymarket responses. All numbers and ids are invented. You can edit the JSON files and
rerun to see how the result changes.

Each scenario prints:
  Step 1  adapters: raw JSON -> unified snapshot
  Step 2  core: both hedge directions, walking the order books
  Step 3  conclusion
"""
import copy
import json
import os
import sys

from arbscan.payoff import adapters as ad
from arbscan.payoff import core

HERE = os.path.dirname(os.path.abspath(__file__))
AS_OF = "2026-12-01T23:00:30Z"  # fixed "now", so the output never changes between runs


def load(name):
    with open(os.path.join(HERE, name)) as fh:
        return json.load(fh)


def base():
    return {
        "kalshi": load("demo_kalshi.json")[0],
        "yes": load("demo_poly_yes_book.json"),
        "no": load("demo_poly_no_book.json"),
        "market": load("demo_poly_market.json"),
    }


def f(x, nd=4):
    return "-" if x is None else f"{float(x):.{nd}f}"


def show_snapshot(tag, s):
    print(f"  [{tag}] {s['platform']} market {s['market_id']}")
    print(f"      asks_yes (first 3): {s['asks_yes'][:3]}  ({len(s['asks_yes'])} levels)")
    print(f"      asks_no  (first 3): {s['asks_no'][:3]}  ({len(s['asks_no'])} levels)")
    print(f"      fee: {s['fee']}")
    print(f"      end_time: {s['end_time_utc']}   fetched_at: {s['fetched_at_utc']}")
    print(f"      min_order_size: {s['min_order_size']}   tick: {s['tick_size']}")
    print(f"      truncated yes/no: {s['book_truncated_yes']}/{s['book_truncated_no']}")
    for w in s["adapter_warnings"]:
        print(f"      adapter warning: {w}")


def show_direction(d):
    print(f"    direction {d['direction']}: status = {d['status']}")
    if d["status"] in ("empty_book",):
        return
    print(f"      edge on the first unit (before fees): {f(d['stage0_edge_per_unit'])} per unit")
    if d["quantity"] and float(d["quantity"]) > 0:
        print(f"      best quantity: {f(d['quantity'], 2)} units "
              f"(avg price A {f(d['avg_price_a'])}, B {f(d['avg_price_b'])})")
        print(f"      cost A {f(d['cost_a'], 2)} + fee A {f(d['fee_a'], 2)}  |  "
              f"cost B {f(d['cost_b'], 2)} + fee B {f(d['fee_b'], 2)}  ->  outlay {f(d['outlay'], 2)}")
        print(f"      payout {f(d['quantity'], 2)}  ->  net profit {f(d['net_profit'], 2)}  "
              f"(return {f(d['net_return'], 4)}, annualized {f(d['annualized_return'], 3)}, "
              f"lock-up {f(d['lockup_days'], 1)} days)")
        print(f"      limited by: {d['limiting_factor']}")
    for w in d["warnings"]:
        print(f"      warning: {w}")


def run(title, what_changed, data, alignment="same", **eval_kw):
    print("=" * 78)
    print(title)
    print(f"What is different here: {what_changed}")
    print("-" * 78)
    print("Step 1: adapters")
    try:
        sa = ad.kalshi_to_snapshot(data["kalshi"])
        sb = ad.polymarket_to_snapshot(data["yes"], data["no"], data["market"])
    except core.DataError as exc:
        print(f"  adapter refused the data: {exc}")
        print("Step 2: skipped")
        print("Step 3: status = insufficient_data (nothing is computed from bad data)")
        return None
    show_snapshot("A", sa)
    show_snapshot("B", sb)
    print(f"Step 2: core, alignment = {alignment!r}, options = {eval_kw or 'none'}")
    res = core.evaluate_pair(sa, sb, alignment, as_of=AS_OF, **eval_kw)
    out = res.to_dict()
    if out["status"] == "insufficient_data":
        print(f"  insufficient data: {out['reason']}")
    for d in out["directions"]:
        show_direction(d)
    print("Step 3: conclusion")
    if out["status"] == "arbitrage":
        b = out["best"]
        print(f"  ARBITRAGE: {out['best_direction']}, buy {f(b['quantity'], 2)} units, "
              f"net profit {f(b['net_profit'], 2)}")
    else:
        print(f"  status = {out['status']}")
    for w in out["warnings"]:
        print(f"  note: {w}")
    # the one-call wrapper must agree with the step-by-step path
    wrapped = ad.evaluate_kalshi_polymarket(data["kalshi"], data["yes"], data["no"],
                                            data["market"], alignment, as_of=AS_OF, **eval_kw)
    assert wrapped.to_dict() == out, "one-call wrapper disagrees with step-by-step result"
    return out


def scenarios():
    d = base()
    yield ("1. Normal case: a real arbitrage",
           "nothing, this is the base data", d, "same", {})

    d = base()
    d["no"]["snapshot"]["asks"] = [{"price": 0.64, "size": 150}, {"price": 0.65, "size": 300}]
    yield ("2. Prices moved: no arbitrage",
           "Polymarket NO asks raised to 0.64 and up", d, "same", {})

    d = base()
    d["no"]["snapshot"]["asks"] = [{"price": 0.59, "size": 150}, {"price": 0.60, "size": 300}]
    yield ("3. Edge exists before fees, fees wipe it out",
           "Polymarket NO ask is 0.59, so 0.40 + 0.59 = 0.99 < 1, but both fees are about 0.034",
           d, "same", {})

    d = base()
    yield ("4. Capital limit",
           "max_capital = 50 dollars", d, "same", {"max_capital": 50})

    d = base()
    yield ("5. Size cap and depth haircut",
           "max_qty = 120 and only 50% of displayed depth is trusted",
           d, "same", {"max_qty": 120, "depth_haircut": 0.5})

    d = base()
    yield ("6. Alignment matters: the same data under 'inverted' gives a fake huge arbitrage",
           "alignment = 'inverted' on the same data. If the two markets are really 'same', "
           "this profit is an illusion, so the semantic-matching step must get alignment right",
           d, "inverted", {})

    d = base()
    d["kalshi"]["asks_yes"] = [[round(0.40 + i * 0.0005, 4), 5.0] for i in range(20)]
    yield ("7. Kalshi book looks truncated (20 levels)",
           "Kalshi YES book has exactly 20 small levels, all of them get used",
           d, "same", {})

    d = base()
    yield ("8. Stale data",
           "data is 10 minutes old and the limit is 60 seconds", d, "same",
           {"max_book_age_seconds": 60})

    d = base()
    d["market"]["markets"][0]["market_id"] = "1005343"
    yield ("9a. Bad data: market record belongs to a different market",
           "market record id changed to 1005343 (books are for 9000001)", d, "same", {})

    d = base()
    raw = json.loads(d["market"]["markets"][0]["raw_json"])
    del raw["feesEnabled"]
    d["market"]["markets"][0]["raw_json"] = json.dumps(raw)
    yield ("9b. Bad data: Polymarket fee flag missing",
           "feesEnabled removed from raw_json (must NOT be treated as zero fee)",
           d, "same", {})


def main(argv):
    wanted = set(argv)
    ran = 0
    for title, change, data, align, kw in scenarios():
        if wanted and title.split(".")[0] not in wanted and title.split(" ")[0].rstrip(".") not in wanted:
            continue
        if title.startswith("8."):
            kw = dict(kw)
            global AS_OF
            saved, AS_OF = AS_OF, "2026-12-01T23:10:00Z"
            try:
                run(title, change, data, align, **kw)
            finally:
                AS_OF = saved
        else:
            run(title, change, data, align, **kw)
        ran += 1
    print("=" * 78)
    print(f"Done: {ran} scenario(s) ran without crashing.")


if __name__ == "__main__":
    main(sys.argv[1:])
