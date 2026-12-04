"""Data integrity checks on normalized records. Everything here is computed, never estimated."""
import re

TEMPLATE_BLANK = re.compile(r"\b(of|in|for|at)\s*$")  # e.g. "official government sources of " (unfilled template)
EPS = 1e-9


def _rate(n, total):
    return round(n / total, 4) if total else None


def _blank(v):
    return v is None or (isinstance(v, str) and not v.strip()) or (isinstance(v, list) and not v)


def integrity_report(records, n_duplicates=0, examples=5):
    total = len(records)
    missing_fields = ["rules_primary", "rules_secondary", "resolution_source", "close_time_utc",
                      "orderbook_yes", "orderbook_no", "yes_bid", "yes_ask", "fee_type"]
    missing = {f: _rate(sum(_blank(r.get(f)) for r in records), total) for f in missing_fields}

    out_of_range, crossed, mismatch, template = [], [], [], []
    two_sided = one_sided = empty = 0
    for r in records:
        prices = [p for side in ("orderbook_yes", "orderbook_no", "asks_yes", "asks_no") for p, _ in r[side]]
        if any(p < 0 or p > 1 for p in prices):
            out_of_range.append(r["market_id"])
        has_bid, has_ask = r["yes_bid"] is not None, r["yes_ask"] is not None
        if has_bid and has_ask:
            two_sided += 1
            if r["yes_bid"] > r["yes_ask"] + EPS:  # same as yes_bid + no_bid > 1
                crossed.append(r["market_id"])
        elif has_bid or has_ask:
            one_sided += 1
        else:
            empty += 1
        if has_ask and r["market_yes_ask"] is not None and abs(r["yes_ask"] - r["market_yes_ask"]) > EPS:
            mismatch.append({"market_id": r["market_id"], "orderbook_yes_ask": r["yes_ask"],
                             "market_object_yes_ask": r["market_yes_ask"]})
        if any(TEMPLATE_BLANK.search(s.get("name") or "") for s in r["resolution_source"]):
            template.append(r["market_id"])

    return {
        "records": total,
        "duplicates_removed": n_duplicates,
        "missing_rate": missing,
        "book_shape": {"two_sided": two_sided, "one_sided": one_sided, "empty": empty},
        "price_out_of_0_1": {"count": len(out_of_range), "examples": out_of_range[:examples]},
        "crossed_book_bid_gt_ask": {"count": len(crossed), "examples": crossed[:examples]},
        "orderbook_vs_market_object_yes_ask_mismatch": {
            "count": len(mismatch),
            "rate_among_quoted": _rate(len(mismatch), sum(r["yes_ask"] is not None and r["market_yes_ask"] is not None for r in records)),
            "examples": mismatch[:examples],
            "note": "market objects come from /events, fetched before /markets/orderbooks; gaps show quotes moving in between",
        },
        "settlement_source_unfilled_template": {"count": len(template), "examples": template[:examples]},
    }
