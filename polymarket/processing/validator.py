import json
from decimal import Decimal, InvalidOperation


REQUIRED_FIELDS = {
    "venue",
    "market_id",
    "outcome",
    "source",
    "round_ts_ms",
    "recv_ts_ms",
    "source_ts_ms",
    "best_bid",
    "best_bid_size",
    "best_ask",
    "best_ask_size",
    "n_bid_levels",
    "n_ask_levels",
    "bids",
    "asks"
}


def validate_ladder(ladder, side):

    errors = []
    prices = []

    if not isinstance(ladder, list):
        return [f"{side}: ladder must be a list"]

    for level in ladder:

        if not isinstance(level, list) or len(level) != 2:

            errors.append(
                f"{side}: invalid price level"
            )

            continue

        try:

            price = Decimal(level[0])
            size = Decimal(level[1])

            if not price.is_finite() or not size.is_finite():

                errors.append(
                    f"{side}: non-finite value"
                )

                continue

            if not Decimal("0") <= price <= Decimal("1"):

                errors.append(
                    f"{side}: invalid price {price}"
                )

            if size <= 0:

                errors.append(
                    f"{side}: invalid size {size}"
                )

            prices.append(price)

        except (InvalidOperation, TypeError, ValueError):

            errors.append(
                f"{side}: invalid decimal value"
            )

    if len(prices) != len(set(prices)):

        errors.append(
            f"{side}: duplicate price levels"
        )

    expected = sorted(
        prices,
        reverse=(side == "bids")
    )

    if prices != expected:

        errors.append(
            f"{side}: incorrect sorting"
        )

    return errors


def validate_orderbook(record):

    errors = []

    # 1. Required fields

    missing_fields = REQUIRED_FIELDS - record.keys()

    if missing_fields:

        return [
            f"Missing fields: {sorted(missing_fields)}"
        ]

    # 2. Metadata validation

    if record["venue"] != "POLYMARKET":
        errors.append("Invalid venue")

    if record["outcome"] not in ("YES", "NO"):
        errors.append("Invalid outcome")

    if record["source"] != "polymarket_ws":
        errors.append("Invalid source")

    if (
        not isinstance(record["market_id"], str)
        or not record["market_id"]
    ):
        errors.append("Invalid market ID")

    if record["round_ts_ms"] is not None:
        errors.append(
            "WebSocket round timestamp must be null"
        )

    # 3. Timestamp validation

    for field in ("recv_ts_ms", "source_ts_ms"):

        value = record[field]

        if type(value) is not int or value <= 0:

            errors.append(
                f"Invalid timestamp: {field}"
            )

    # 4. L2 JSON validation

    try:

        bids = json.loads(record["bids"])
        asks = json.loads(record["asks"])

    except (json.JSONDecodeError, TypeError):

        return errors + ["Invalid L2 JSON"]

    ladder_errors = (
        validate_ladder(bids, "bids")
        + validate_ladder(asks, "asks")
    )

    if ladder_errors:
        return errors + ladder_errors

    # 5. Orderbook depth validation

    if len(bids) != record["n_bid_levels"]:
        errors.append("Bid depth mismatch")

    if len(asks) != record["n_ask_levels"]:
        errors.append("Ask depth mismatch")

    # 6. L1 and L2 consistency validation

    for ladder, price_field, size_field in (

        (bids, "best_bid", "best_bid_size"),
        (asks, "best_ask", "best_ask_size")

    ):

        if ladder:

            try:

                # Compatible with both normalized strings
                # and SQLite NUMERIC values.

                actual_price = Decimal(
                    str(record[price_field])
                )

                actual_size = Decimal(
                    str(record[size_field])
                )

                expected_price = Decimal(
                    ladder[0][0]
                )

                expected_size = Decimal(
                    ladder[0][1]
                )

                if actual_price != expected_price:

                    errors.append(
                        f"{price_field} mismatch"
                    )

                if actual_size != expected_size:

                    errors.append(
                        f"{size_field} mismatch"
                    )

            except (InvalidOperation, TypeError, ValueError):

                errors.append(
                    f"Invalid L1 values: {price_field}"
                )

        else:

            if record[price_field] is not None:

                errors.append(
                    f"{price_field} must be null"
                )

            if record[size_field] is not None:

                errors.append(
                    f"{size_field} must be null"
                )

    # 7. Crossed orderbook validation

    if bids and asks:

        best_bid = Decimal(bids[0][0])
        best_ask = Decimal(asks[0][0])

        if best_bid > best_ask:

            errors.append("Crossed order book")

    return errors