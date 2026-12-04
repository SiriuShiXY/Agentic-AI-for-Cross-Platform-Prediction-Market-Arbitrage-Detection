"""Where each venue states its trading fees, and how the Verifier reads and checks those places.

Three kinds of source:

* API fields - the fee type and multiplier of a Kalshi series, scheduled changes and event-level
  overrides; the fee schedule of a Polymarket market. Compared entry by entry with the stored
  version, so a newly listed series or market is not mistaken for a fee change.
* Documents - the pages that state the formula, the rates and the rounding. Compared as text.
* Files - Kalshi's fee schedule PDF. Its site refuses automated readers, so it is only attempted
  and otherwise listed for a person to open.

A changed page says that something changed, not whether the scanner is still right. For that,
``anchors`` re-computes the worked examples and fee tables the venues publish with the scanner's
own fee code and compares the figures.
"""

from __future__ import annotations

import difflib
import hashlib
import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from arbscan.agents.report import AnchorCheck, FactChange, SourceKind
from arbscan.contracts import FeeSchedule, Venue
from arbscan.pricing import exact_arithmetic
from arbscan.venues.http import JsonHttp, VenueError

DIFF_LINES = 80  # a longer diff is cut; the stored versions have the whole text
CHANGES_KEPT = 40  # entry changes listed in a report; the count is always complete


@dataclass(frozen=True)
class SourceSpec:
    key: str
    venue: Venue
    kind: SourceKind
    title: str
    url: str  # where a person opens it
    why: str  # what the scanner takes from it
    fetch_url: str | None = None  # where the text is read from, when that differs
    section: str | None = None  # documents: keep only what is under this heading
    refuses_robots: bool = False  # the site is known to answer automated readers with a browser check


@dataclass
class Reading:
    """One source as read now."""

    spec: SourceSpec
    content: str | None = None  # documents: the normalised text; API: canonical JSON of the entries
    entries: dict[str, Any] | None = None  # API sources: key -> value
    digest: str | None = None  # files: hash of the bytes
    summary: str | None = None
    error: str | None = None
    anchors: list[AnchorCheck] = field(default_factory=list)

    @property
    def content_hash(self) -> str | None:
        if self.digest is not None:
            return self.digest
        return hashlib.sha256(self.content.encode("utf-8")).hexdigest() if self.content is not None else None


# --------------------------------------------------------------------------------------------
# The sources
# --------------------------------------------------------------------------------------------

KALSHI_SERIES_FEES = SourceSpec(
    key="kalshi.api.series-fees",
    venue=Venue.KALSHI,
    kind=SourceKind.API,
    title="Kalshi API: fee type and multiplier of each series",
    url="https://docs.kalshi.com/api-reference/market/get-series",
    why="The scanner's Kalshi taker rate is 0.07 times the series' fee multiplier, for series whose fee type is quadratic.",
)
KALSHI_SERIES_FEE_CHANGES = SourceSpec(
    key="kalshi.api.series-fee-changes",
    venue=Venue.KALSHI,
    kind=SourceKind.API,
    title="Kalshi API: scheduled fee changes of series",
    url="https://docs.kalshi.com/api-reference/exchange/get-series-fee-changes",
    why="A change scheduled here takes effect on its date without any page changing.",
)
KALSHI_EVENT_FEE_OVERRIDES = SourceSpec(
    key="kalshi.api.event-fee-overrides",
    venue=Venue.KALSHI,
    kind=SourceKind.API,
    title="Kalshi API: fee overrides of single events",
    url="https://docs.kalshi.com/api-reference/events/get-event-fee-changes",
    why="An event can override its series' fees. The scanner prices with the series' fees only, so any override here means its Kalshi fee is wrong for that event.",
)
KALSHI_FEE_ROUNDING = SourceSpec(
    key="kalshi.docs.fee-rounding",
    venue=Venue.KALSHI,
    kind=SourceKind.DOCUMENT,
    title="Kalshi API docs: Fee Rounding",
    url="https://docs.kalshi.com/getting_started/fee_rounding",
    fetch_url="https://docs.kalshi.com/getting_started/fee_rounding.md",
    why="How a fill's fee and an order's total are rounded. Its worked example is where the 0.07 coefficient is checked.",
)
KALSHI_HELP_FEES = SourceSpec(
    key="kalshi.help.fees",
    venue=Venue.KALSHI,
    kind=SourceKind.DOCUMENT,
    title="Kalshi Help Center: Fees",
    url="https://help.kalshi.com/en/articles/13823805-fees",
    fetch_url="https://help.kalshi.com/en/articles/13823805-fees.md",
    why="The general statement of who pays fees and that some markets differ; it points to the fee schedule.",
)
KALSHI_FEE_SCHEDULE = SourceSpec(
    key="kalshi.web.fee-schedule",
    venue=Venue.KALSHI,
    kind=SourceKind.FILE,
    title="Kalshi Fee Schedule (PDF)",
    url="https://kalshi.com/docs/kalshi-fee-schedule.pdf",
    why="The venue's authoritative schedule: the formula and its coefficients for takers and makers.",
    refuses_robots=True,
)
POLYMARKET_MARKET_FEES = SourceSpec(
    key="polymarket.api.market-fees",
    venue=Venue.POLYMARKET,
    kind=SourceKind.API,
    title="Polymarket API: fee schedule of each market",
    url="https://docs.polymarket.com/market-data/market-details#trading-fees",
    why="The scanner's Polymarket taker rate is the market's feeSchedule.rate.",
)
POLYMARKET_FEES = SourceSpec(
    key="polymarket.docs.fees",
    venue=Venue.POLYMARKET,
    kind=SourceKind.DOCUMENT,
    title="Polymarket docs: Fees",
    url="https://docs.polymarket.com/trading/fees",
    fetch_url="https://docs.polymarket.com/trading/fees.md",
    why="The taker formula, the rate of each category, the fee tables and the rounding.",
)
POLYMARKET_MARKET_DETAILS = SourceSpec(
    key="polymarket.docs.market-fees",
    venue=Venue.POLYMARKET,
    kind=SourceKind.DOCUMENT,
    title="Polymarket docs: Market Details, Trading Fees",
    url="https://docs.polymarket.com/market-data/market-details#trading-fees",
    fetch_url="https://docs.polymarket.com/market-data/market-details.md",
    section="Trading Fees",
    why="What the fee fields of a market mean.",
)
POLYMARKET_TAKER_REBATES = SourceSpec(
    key="polymarket.docs.taker-rebates",
    venue=Venue.POLYMARKET,
    kind=SourceKind.DOCUMENT,
    title="Polymarket docs: Taker Rebate Program",
    url="https://docs.polymarket.com/programs/taker-rebates",
    fetch_url="https://docs.polymarket.com/programs/taker-rebates.md",
    why="Rebates paid back to takers. The scanner does not count them, so its Polymarket fee is an upper bound.",
)

DOCUMENTS: tuple[SourceSpec, ...] = (
    KALSHI_FEE_ROUNDING,
    KALSHI_HELP_FEES,
    KALSHI_FEE_SCHEDULE,
    POLYMARKET_FEES,
    POLYMARKET_MARKET_DETAILS,
    POLYMARKET_TAKER_REBATES,
)

# --------------------------------------------------------------------------------------------
# Reading documents
# --------------------------------------------------------------------------------------------

_INDEX_NOTE = re.compile(r"\A(?:>[^\n]*\n)+\s*")  # the "Documentation Index" note both docs sites put first
_HOSTED_BY = re.compile(r"^This documentation is built and hosted on .*$", re.MULTILINE)
_IMAGE = re.compile(r"!\[[^\]]*\]\([^)]*\)")  # image links carry signatures that expire
_BLANK_RUN = re.compile(r"\n{3,}")


def normalise(text: str, section: str | None = None) -> str:
    """A page reduced to what it says, so that only a change of wording changes its hash."""
    text = text.replace("\r\n", "\n")
    if text.startswith("> ## Documentation Index"):
        text = _INDEX_NOTE.sub("", text, count=1)
    text = _HOSTED_BY.sub("", text)
    text = _IMAGE.sub("", text)
    if section is not None:
        text = _section(text, section)
    text = "\n".join(line.rstrip() for line in text.split("\n"))
    return _BLANK_RUN.sub("\n\n", text).strip()


def _section(text: str, heading: str) -> str:
    """The lines under a heading, up to the next heading of the same or a higher level."""
    lines = text.split("\n")
    for index, line in enumerate(lines):
        match = re.match(r"^(#+)\s+(.*?)\s*$", line)
        if match and match.group(2) == heading:
            level = len(match.group(1))
            end = next(
                (other for other in range(index + 1, len(lines)) if (found := re.match(r"^(#+)\s", lines[other])) and len(found.group(1)) <= level),
                len(lines),
            )
            return "\n".join(lines[index:end])
    raise ValueError(f"the page has no section headed {heading!r}")


def read_document(http: JsonHttp, spec: SourceSpec) -> Reading:
    """Fetch one page or file. Whatever goes wrong is said in ``error``; nothing is raised."""
    reading = Reading(spec=spec)
    try:
        status, content_type, body = http.fetch(spec.fetch_url or spec.url)
    except VenueError as error:
        reading.error = str(error)
        return reading
    if status != 200:
        reading.error = f"HTTP {status}"
        if b"Security Checkpoint" in body or b"captcha" in body.lower():
            reading.error += ": the site answers automated readers with a browser check"
        return reading
    if spec.kind is SourceKind.FILE:
        if not body.startswith(b"%PDF"):
            reading.error = f"not a PDF (content type {content_type or 'unknown'})"
            return reading
        reading.digest = hashlib.sha256(body).hexdigest()
        reading.summary = f"{len(body):,} bytes; identified by its hash, its text is not read"
        return reading
    if "html" in content_type:
        reading.error = "the address returned a web page, not the text of the document"
        return reading
    try:
        reading.content = normalise(body.decode("utf-8"), spec.section)
    except (UnicodeDecodeError, ValueError) as error:
        reading.error = str(error)
        return reading
    if not reading.content:
        reading.error, reading.content = "the document is empty", None
        return reading
    reading.summary = f"{len(reading.content):,} characters"
    return reading


def text_diff(before: str, after: str) -> str:
    """A unified diff of two versions of a page, cut to ``DIFF_LINES`` lines."""
    lines = list(difflib.unified_diff(before.splitlines(), after.splitlines(), "stored version", "read now", lineterm="", n=1))
    if len(lines) > DIFF_LINES:
        lines = lines[:DIFF_LINES] + [f"... {len(lines) - DIFF_LINES} more lines"]
    return "\n".join(lines)


# --------------------------------------------------------------------------------------------
# API sources
# --------------------------------------------------------------------------------------------


def _canonical(entries: dict[str, Any]) -> str:
    return json.dumps(entries, sort_keys=True, separators=(",", ":"))


def api_reading(spec: SourceSpec, entries: dict[str, Any], summary: str) -> Reading:
    return Reading(spec=spec, entries=entries, content=_canonical(entries), summary=summary)


def entry_changes(before: dict[str, Any], after: dict[str, Any]) -> list[FactChange]:
    """What differs between two versions of an API source, entry by entry."""
    changes = [FactChange(key=key, change="CHANGED", before=before[key], after=after[key]) for key in sorted(before.keys() & after.keys()) if before[key] != after[key]]
    changes += [FactChange(key=key, change="ADDED", after=after[key]) for key in sorted(after.keys() - before.keys())]
    changes += [FactChange(key=key, change="REMOVED", before=before[key]) for key in sorted(before.keys() - after.keys())]
    return changes


def _counts(values: Iterable[str]) -> str:
    tally: dict[str, int] = {}
    for value in values:
        tally[value] = tally.get(value, 0) + 1
    return ", ".join(f"{count} x {value}" for value, count in sorted(tally.items(), key=lambda item: (-item[1], item[0])))


def kalshi_series_fees(series: Sequence[dict[str, Any]]) -> Reading:
    """Fee type and multiplier of every series of the topic, from the series list."""
    entries = {item["ticker"]: {"fee_type": item.get("fee_type"), "fee_multiplier": item.get("fee_multiplier")} for item in series}
    kinds = _counts(f"{entry['fee_type']} x{entry['fee_multiplier']}" for entry in entries.values())
    return api_reading(KALSHI_SERIES_FEES, entries, f"{len(entries)} series: {kinds}" if entries else "no series")


def kalshi_series_fee_changes(changes: Sequence[dict[str, Any]], topic_series: set[str]) -> Reading:
    """Fee changes scheduled for the topic's series."""
    entries = {
        change["id"]: {key: change.get(key) for key in ("series_ticker", "fee_type", "fee_multiplier", "scheduled_ts")}
        for change in changes
        if change.get("series_ticker") in topic_series
    }
    summary = f"{len(entries)} scheduled for the topic's series" if entries else f"none scheduled for the topic's series ({len(changes)} exchange-wide)"
    return api_reading(KALSHI_SERIES_FEE_CHANGES, entries, summary)


def kalshi_event_fee_overrides(changes: Sequence[dict[str, Any]], topic_series: set[str]) -> Reading:
    """Event-level fee overrides inside the topic's series."""
    entries = {
        change["id"]: {key: change.get(key) for key in ("event_ticker", "series_ticker", "fee_type_override", "fee_multiplier_override", "scheduled_ts")}
        for change in changes
        if change.get("series_ticker") in topic_series
    }
    summary = f"{len(entries)} for the topic's events" if entries else f"none for the topic's events ({len(changes)} exchange-wide)"
    return api_reading(KALSHI_EVENT_FEE_OVERRIDES, entries, summary)


def polymarket_fee_fields(market: dict[str, Any]) -> dict[str, Any]:
    schedule = market.get("feeSchedule") or {}
    return {
        "enabled": market.get("feesEnabled"),
        "fee_type": market.get("feeType"),
        "rate": schedule.get("rate"),
        "exponent": schedule.get("exponent"),
        "taker_only": schedule.get("takerOnly"),
        "rebate_rate": schedule.get("rebateRate"),
    }


def polymarket_market_fees(markets: Sequence[dict[str, Any]]) -> Reading:
    """The fee schedule of every open market of the topic."""
    entries = {market["conditionId"]: polymarket_fee_fields(market) for market in markets}

    def label(entry: dict[str, Any]) -> str:
        if entry["enabled"] is False:
            return "no fees"
        return f"{entry['fee_type'] or 'fees'} rate {entry['rate']}" if entry["enabled"] else "fees not stated"

    return api_reading(POLYMARKET_MARKET_FEES, entries, f"{len(entries)} markets: {_counts(label(entry) for entry in entries.values())}" if entries else "no markets")


# --------------------------------------------------------------------------------------------
# Anchors: the venues' published figures against the scanner's own fee code
# --------------------------------------------------------------------------------------------

_KALSHI_EXAMPLE = re.compile(r"`-\$(?P<revenue>[0-9.]+)` of signed revenue and a model fee of `\$(?P<fee>[0-9.]+)`")
_KALSHI_TRADE_FEE = re.compile(r"trade fee\s*=\s*ceil_6dp\(\$[0-9.]+\)\s*=\s*\$(?P<fee>[0-9.]+)")
_KALSHI_BALANCE = re.compile(r"The balance changes by `-\$(?P<change>[0-9.]+)`; the trade fee plus rounding fee is exactly `\$(?P<fees>[0-9.]+)`")
_KALSHI_DIRECT = re.compile(r"Direct member balances are aligned to `\$(?P<step>[0-9.]+)`")
_KALSHI_INDIRECT = re.compile(r"Non-direct member balances are aligned to `\$(?P<step>[0-9.]+)`")

_POLYMARKET_FORMULA = re.compile(r"fee\s*=\s*C\s*[×x*]\s*feeRate\s*[×x*]\s*p\s*[×x*]\s*\(\s*1\s*-\s*p\s*\)")
_POLYMARKET_PLACES = re.compile(r"Fees are rounded to (?P<places>\d+) decimal places")
_POLYMARKET_MAKERS = re.compile(r"Makers are never charged fees")
_RATE_COLUMN = re.compile(r"Taker Fee \((?P<rate>[0-9.]+), USDC\)")
_MONEY = re.compile(r"^\$(?P<amount>[0-9.]+)$")

MISSING = "The passage this check reads is no longer on the page as it was; read the page."


def _same(a: Decimal, b: Decimal) -> bool:
    return a == b


def _plain(value: Decimal) -> str:
    text = format(value, "f")
    return text.rstrip("0").rstrip(".") if "." in text else text


def kalshi_anchors(text: str, schedule: FeeSchedule | None, *, charge_step: Decimal) -> list[AnchorCheck]:
    """The worked example of Kalshi's Fee Rounding page, recomputed with the scanner's schedule."""
    key, venue = KALSHI_FEE_ROUNDING.key, Venue.KALSHI

    def check(name: str, what: str, state: str, published: str | None = None, scanner: str | None = None, detail: str | None = None) -> AnchorCheck:
        return AnchorCheck(source_key=key, venue=venue, name=name, what=what, state=state, published=published, scanner=scanner, detail=detail)

    checks: list[AnchorCheck] = []
    example, trade_fee, balance = _KALSHI_EXAMPLE.search(text), _KALSHI_TRADE_FEE.search(text), _KALSHI_BALANCE.search(text)
    what_fee = "One contract bought at the example's price: the fee before rounding"
    what_fill = "The same fill: the fee rounded up to $0.000001"
    what_order = "The same order for a member with $0.01 balance precision: what the balance falls by, and the fees in it"
    if schedule is None:
        problem = "The scanner has no fee schedule for this series, so there is nothing to compare."
        checks += [check("kalshi-model-fee", what_fee, "FAIL", detail=problem)]
    elif example is None:
        checks += [check("kalshi-model-fee", what_fee, "MISSING", detail=MISSING)]
    else:
        price, published_fee = Decimal(example.group("revenue")), Decimal(example.group("fee"))
        with exact_arithmetic():
            computed = schedule.unit_fee(price)
        checks.append(
            check(
                "kalshi-model-fee",
                what_fee,
                "PASS" if _same(computed, published_fee) else "FAIL",
                published=f"${_plain(published_fee)}",
                scanner=f"${_plain(computed)}",
                detail=f"The page gives the fill's value (${_plain(price)}), not price and count; it is taken as one contract at ${_plain(price)}. "
                f"The scanner's rate is {_plain(schedule.rate)} x price x (1 - price).",
            )
        )
        if trade_fee is None:
            checks.append(check("kalshi-fill-rounding", what_fill, "MISSING", detail=MISSING))
        else:
            published_fill = Decimal(trade_fee.group("fee"))
            computed_fill = schedule.fee_for_fill(price=price, qty=Decimal(1))
            checks.append(
                check(
                    "kalshi-fill-rounding",
                    what_fill,
                    "PASS" if _same(computed_fill, published_fill) else "FAIL",
                    published=f"${_plain(published_fill)}",
                    scanner=f"${_plain(computed_fill)}",
                )
            )
            if balance is None:
                checks.append(check("kalshi-order-rounding", what_order, "MISSING", detail=MISSING))
            else:
                published_change, published_fees = Decimal(balance.group("change")), Decimal(balance.group("fees"))
                cent = schedule.model_copy(update={"order_charge_step": Decimal("0.01")})
                fees = computed_fill + cent.order_adjustment(cost=price, fees=computed_fill)
                checks.append(
                    check(
                        "kalshi-order-rounding",
                        what_order,
                        "PASS" if _same(price + fees, published_change) and _same(fees, published_fees) else "FAIL",
                        published=f"${_plain(published_change)} in all, ${_plain(published_fees)} of it fees",
                        scanner=f"${_plain(price + fees)} in all, ${_plain(fees)} of it fees",
                    )
                )

    direct, indirect = _KALSHI_DIRECT.search(text), _KALSHI_INDIRECT.search(text)
    what_step = "The balance precision the scanner rounds a Kalshi order to (KALSHI_CHARGE_STEP)"
    if direct is None or indirect is None:
        checks.append(check("kalshi-balance-precision", what_step, "MISSING", detail=MISSING))
    else:
        steps = {Decimal(direct.group("step")): "a direct member", Decimal(indirect.group("step")): "a member trading through an FCM"}
        member = steps.get(charge_step)
        checks.append(
            check(
                "kalshi-balance-precision",
                what_step,
                "PASS" if member else "FAIL",
                published=" / ".join(f"${_plain(step)} for {who}" for step, who in steps.items()),
                scanner=f"${_plain(charge_step)}" + (f", {member}" if member else ", which is neither"),
            )
        )
    return checks


def fee_category(fee_type: str | None) -> str | None:
    """The category name Polymarket's fee page uses for a market's ``feeType`` ("economics_fees" -> "Economics")."""
    if not fee_type or not fee_type.endswith("_fees"):
        return None
    return fee_type[: -len("_fees")].replace("_", " ").title()


def _cells(line: str) -> list[str]:
    return [cell.strip().replace("\\", "") for cell in line.strip().strip("|").split("|")]


def published_fee_tables(text: str) -> dict[Decimal, dict[Decimal, Decimal]]:
    """The page's "100 shares" tables as ``{rate: {price: fee}}``, from the columns that name their rate."""
    tables: dict[Decimal, dict[Decimal, Decimal]] = {}
    columns: dict[int, Decimal] = {}
    for line in text.split("\n"):
        line = line.lstrip("> ").strip()
        if not line.startswith("|"):
            columns = {}
            continue
        cells = _cells(line)
        if cells and cells[0] == "Price":
            columns = {index: Decimal(match.group("rate")) for index, cell in enumerate(cells) if (match := _RATE_COLUMN.search(cell))}
            continue
        price = _MONEY.match(cells[0]) if cells else None
        if price is None or not columns:
            continue
        for index, rate in columns.items():
            fee = _MONEY.match(cells[index]) if index < len(cells) else None
            if fee is not None:
                tables.setdefault(rate, {})[Decimal(price.group("amount"))] = Decimal(fee.group("amount"))
    return tables


def polymarket_anchors(text: str, schedule: FeeSchedule | None, *, fee_type: str | None, taker_only: bool | None) -> list[AnchorCheck]:
    """Polymarket's Fees page against the schedule the scanner uses for one family's markets."""
    key, venue = POLYMARKET_FEES.key, Venue.POLYMARKET

    def check(name: str, what: str, state: str, published: str | None = None, scanner: str | None = None, detail: str | None = None) -> AnchorCheck:
        return AnchorCheck(source_key=key, venue=venue, name=name, what=what, state=state, published=published, scanner=scanner, detail=detail)

    what_formula = "The shape of the taker fee"
    what_rate = "The taker rate of the markets' category"
    what_table = "The fee of 100 shares at each price the page tabulates"
    what_places = "How a fill's fee is rounded"
    what_makers = "Who pays"
    if schedule is None:
        return [check("polymarket-formula", what_formula, "FAIL", detail="The scanner has no fee schedule for these markets, so there is nothing to compare.")]

    checks: list[AnchorCheck] = []
    formula = _POLYMARKET_FORMULA.search(text)
    if formula is None:
        checks.append(check("polymarket-formula", what_formula, "MISSING", detail=MISSING))
    else:
        quadratic = schedule.model == "QUADRATIC"
        checks.append(
            check(
                "polymarket-formula",
                what_formula,
                "PASS" if quadratic else "FAIL",
                published=formula.group(0),
                scanner="rate x shares x price x (1 - price)" if quadratic else "a flat amount per share",
            )
        )

    category = fee_category(fee_type)
    row = re.search(rf"^\|\s*{re.escape(category)}\s*\|\s*(?P<taker>[0-9.]+)\s*\|\s*(?P<maker>[0-9.]+)\s*\|", text, re.MULTILINE) if category else None
    if category is None:
        checks.append(check("polymarket-category-rate", what_rate, "FAIL", detail=f"The markets' fee type {fee_type!r} does not name a category of the page."))
    elif row is None:
        checks.append(check("polymarket-category-rate", what_rate, "MISSING", detail=f"The page's rate table has no row for {category!r}."))
    else:
        published_rate = Decimal(row.group("taker"))
        checks.append(
            check(
                "polymarket-category-rate",
                what_rate,
                "PASS" if _same(published_rate, schedule.rate) else "FAIL",
                published=f"{category}: {_plain(published_rate)}",
                scanner=f"{_plain(schedule.rate)}, the rate the API gives for these markets",
            )
        )

    table = published_fee_tables(text).get(schedule.rate)
    if not table:
        checks.append(check("polymarket-fee-table", what_table, "MISSING", detail=f"The page tabulates no fees for the rate {_plain(schedule.rate)}."))
    else:
        cent = Decimal("0.01")
        wrong = []
        for price, published_fee in sorted(table.items()):
            computed = schedule.fee_for_fill(price=price, qty=Decimal(100)).quantize(cent, rounding=ROUND_HALF_UP)
            if computed != published_fee:
                wrong.append(f"at ${_plain(price)} the page says ${published_fee}, the scanner ${computed}")
        prices = sorted(table)
        checks.append(
            check(
                "polymarket-fee-table",
                what_table,
                "FAIL" if wrong else "PASS",
                published=f"{len(table)} prices from ${_plain(prices[0])} to ${_plain(prices[-1])}, to the cent",
                scanner="; ".join(wrong) if wrong else f"the same {len(table)} figures",
            )
        )

    places = _POLYMARKET_PLACES.search(text)
    if places is None:
        checks.append(check("polymarket-fill-rounding", what_places, "MISSING", detail=MISSING))
    else:
        checks.append(
            check(
                "polymarket-fill-rounding",
                what_places,
                "PASS" if schedule.fill_fee_places == int(places.group("places")) else "FAIL",
                published=f"{places.group('places')} decimal places",
                scanner=f"{schedule.fill_fee_places} decimal places",
            )
        )

    makers = _POLYMARKET_MAKERS.search(text)
    if makers is None:
        checks.append(check("polymarket-takers-only", what_makers, "MISSING", detail=MISSING))
    else:
        checks.append(
            check(
                "polymarket-takers-only",
                what_makers,
                "PASS" if taker_only else "FAIL",
                published="makers are never charged",
                scanner="prices taker fills only; the API marks these markets taker-only" if taker_only else "prices taker fills only, but the API does not mark these markets taker-only",
            )
        )
    return checks


# --------------------------------------------------------------------------------------------
# The scanner's own fee, for one fill
# --------------------------------------------------------------------------------------------


def fee_quote(schedule: FeeSchedule, *, price: Decimal, quantity: Decimal) -> dict[str, str]:
    """What the scanner charges for one fill bought alone, step by step."""
    if not 0 < price < 1 or quantity <= 0:
        raise ValueError("price must be between 0 and 1 and quantity above 0")
    with exact_arithmetic():
        cost = price * quantity
        unrounded = schedule.unit_fee(price) * quantity
    fill_fee = schedule.fee_for_fill(price=price, qty=quantity)
    adjustment = schedule.order_adjustment(cost=cost, fees=fill_fee)
    return {
        "schedule": schedule.version,
        "cost": _plain(cost),
        "fee_before_rounding": _plain(unrounded),
        "fill_fee": _plain(fill_fee),
        "order_rounding": _plain(adjustment),
        "total_fees": _plain(fill_fee + adjustment),
        "total_paid": _plain(cost + fill_fee + adjustment),
    }
