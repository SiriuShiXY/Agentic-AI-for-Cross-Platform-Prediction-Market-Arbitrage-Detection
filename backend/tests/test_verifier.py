"""The Verifier's parts that need no database: reading sources, the fee checks, listings, findings, the model loop.

The page excerpts below are written for these tests in the venues' layout; they are not copies
of the pages.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal
from types import SimpleNamespace

import anthropic
import httpx2
import pytest

from arbscan.agents import fee_sources as fs
from arbscan.agents import listing, llm, verifier
from arbscan.agents.report import FeeModel, ListingReport, Severity, SourceKind, SourceReport, SourceState
from arbscan.agents.topics import FED
from arbscan.contracts import Venue
from arbscan.venues import kalshi as kalshi_venue
from arbscan.venues import polymarket as polymarket_venue
from arbscan.venues.http import VenueError

KALSHI_PAGE = """> ## Documentation Index
> Fetch the complete documentation index at: https://docs.example/llms.txt

# Fee Rounding

* Direct member balances are aligned to `$0.0001` (`0.01c`)
* Non-direct member balances are aligned to `$0.01` (`1c`)

> For a non-direct member with `$0.01` balance precision, suppose a buy has `-$0.055000` of signed revenue and a model fee of `$0.00363825`:
>
> trade fee      = ceil_6dp($0.00363825)           =  $0.003639
>
> The balance changes by `-$0.06`; the trade fee plus rounding fee is exactly `$0.005`.

![chart](https://images.example/chart.png?expires=123&signature=abc)

This documentation is built and hosted on [Mintlify](https://mintlify.com), a developer documentation platform.
"""

POLYMARKET_PAGE = """# Fees

```text
fee = C × feeRate × p × (1 - p)
```

> **Makers are never charged fees.** Only takers pay fees.

| Category | Taker Fee Rate | Maker Fee Rate |
| - | - | - |
| Finance | 0.05 | 0 |
| Economics | 0.01 | 0 |

> [tab] Economics
>
> | Price | Trade Value | Taker Fee (0.05, USDC) | Taker Fee (0.01, USDC) |
> | - | - | - | - |
> | \\$0.05 | \\$5 | \\$0.24 | \\$0.05 |
> | \\$0.15 | \\$15 | \\$0.64 | \\$0.13 |
> | \\$0.50 | \\$50 | \\$1.25 | \\$0.25 |

## Fee Precision

Fees are rounded to 5 decimal places.
"""

KALSHI_SERIES = {"ticker": "KXFEDDECISION", "fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1}
POLYMARKET_MARKET = {
    "conditionId": "0xabc",
    "question": "Will there be no change in Fed interest rates after the January 2027 meeting?",
    "description": "Resolves to Yes if the upper bound is unchanged.",
    "active": True,
    "closed": False,
    "feesEnabled": True,
    "feeType": "economics_fees",
    "feeSchedule": {"exponent": 1, "rate": 0.01, "takerOnly": True, "rebateRate": 0.25},
    "createdAt": "2026-07-30T00:37:00Z",
    "endDate": "2027-01-28T04:59:00Z",
    "groupItemTitle": "No change",
}


def kalshi_schedule(multiplier: int = 1):
    return kalshi_venue.fee_schedule({**KALSHI_SERIES, "fee_multiplier": multiplier}, charge_step=Decimal("0.0001"))


def polymarket_schedule(rate: float = 0.01):
    return polymarket_venue.fee_schedule({**POLYMARKET_MARKET, "feeSchedule": {**POLYMARKET_MARKET["feeSchedule"], "rate": rate}})


def states(checks) -> dict[str, str]:
    return {check.name: check.state for check in checks}


# --------------------------------------------------------------------------------------------
# Reading sources
# --------------------------------------------------------------------------------------------


def test_normalise_keeps_the_wording_and_drops_what_changes_by_itself():
    text = fs.normalise(KALSHI_PAGE)
    assert text.startswith("# Fee Rounding")
    assert "Documentation Index" not in text and "Mintlify" not in text
    assert "signature=abc" not in text  # image links carry signatures that expire
    assert "model fee of `$0.00363825`" in text
    assert fs.normalise(KALSHI_PAGE.replace("signature=abc", "signature=xyz")) == text


def test_normalise_can_keep_one_section():
    assert fs.normalise(POLYMARKET_PAGE, "Fee Precision") == "## Fee Precision\n\nFees are rounded to 5 decimal places."
    with pytest.raises(ValueError, match="no section"):
        fs.normalise(POLYMARKET_PAGE, "Trading Fees")


def test_entry_changes_separates_a_changed_fee_from_listings_coming_and_going():
    before = {"A": {"fee_multiplier": 1}, "B": {"fee_multiplier": 1}}
    after = {"A": {"fee_multiplier": 0.5}, "C": {"fee_multiplier": 1}}
    assert [(change.change, change.key) for change in fs.entry_changes(before, after)] == [("CHANGED", "A"), ("ADDED", "C"), ("REMOVED", "B")]


def test_api_readings_summarise_and_filter_to_the_topic():
    series = fs.kalshi_series_fees([KALSHI_SERIES, {"ticker": "KXFED", "fee_type": "quadratic", "fee_multiplier": 1}])
    assert series.entries["KXFEDDECISION"] == {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1}
    assert series.content_hash == fs.kalshi_series_fees([{"ticker": "KXFED", "fee_type": "quadratic", "fee_multiplier": 1}, KALSHI_SERIES]).content_hash

    changes = [
        {"id": "1", "series_ticker": "KXFEDDECISION", "fee_type": "quadratic", "fee_multiplier": 0.5, "scheduled_ts": "2027-01-01T00:00:00Z"},
        {"id": "2", "series_ticker": "KXOTHER", "fee_type": "flat", "fee_multiplier": 1, "scheduled_ts": "2027-01-01T00:00:00Z"},
    ]
    scheduled = fs.kalshi_series_fee_changes(changes, {"KXFEDDECISION"})
    assert list(scheduled.entries) == ["1"]
    assert fs.polymarket_market_fees([POLYMARKET_MARKET]).entries["0xabc"]["rate"] == 0.01


def test_read_document_reports_a_refusal_instead_of_raising():
    class Http:
        def __init__(self, answer):
            self.answer = answer

        def fetch(self, url):
            if isinstance(self.answer, Exception):
                raise self.answer
            return self.answer

    page = fs.read_document(Http((200, "text/markdown", KALSHI_PAGE.encode())), fs.KALSHI_FEE_ROUNDING)
    assert page.error is None and page.content.startswith("# Fee Rounding")
    blocked = fs.read_document(Http((429, "text/html", b"<title>Vercel Security Checkpoint</title>")), fs.KALSHI_FEE_SCHEDULE)
    assert blocked.content_hash is None and "browser check" in blocked.error
    assert fs.read_document(Http((200, "text/html", b"<html>")), fs.POLYMARKET_FEES).error.startswith("the address returned a web page")
    assert "failed" in fs.read_document(Http(VenueError("GET x failed after 3 attempts")), fs.POLYMARKET_FEES).error
    pdf = fs.read_document(Http((200, "application/pdf", b"%PDF-1.7 ...")), fs.KALSHI_FEE_SCHEDULE)
    assert pdf.error is None and pdf.content is None and len(pdf.content_hash) == 64


# --------------------------------------------------------------------------------------------
# Published figures against the scanner's fee code
# --------------------------------------------------------------------------------------------


def test_kalshi_example_is_reproduced_by_the_scanners_schedule():
    checks = fs.kalshi_anchors(fs.normalise(KALSHI_PAGE), kalshi_schedule(), charge_step=Decimal("0.0001"))
    assert states(checks) == {"kalshi-model-fee": "PASS", "kalshi-fill-rounding": "PASS", "kalshi-order-rounding": "PASS", "kalshi-balance-precision": "PASS"}
    by_name = {check.name: check for check in checks}
    assert by_name["kalshi-model-fee"].scanner == "$0.00363825"
    assert by_name["kalshi-order-rounding"].scanner == "$0.06 in all, $0.005 of it fees"


def test_kalshi_checks_fail_when_the_rate_differs_and_say_when_the_passage_is_gone():
    doubled = fs.kalshi_anchors(fs.normalise(KALSHI_PAGE), kalshi_schedule(2), charge_step=Decimal("0.0001"))
    assert states(doubled)["kalshi-model-fee"] == "FAIL"
    assert states(fs.kalshi_anchors("A page about something else.", kalshi_schedule(), charge_step=Decimal("0.0001"))) == {
        "kalshi-model-fee": "MISSING",
        "kalshi-balance-precision": "MISSING",
    }
    assert states(fs.kalshi_anchors(fs.normalise(KALSHI_PAGE), kalshi_schedule(), charge_step=Decimal("0.001")))["kalshi-balance-precision"] == "FAIL"
    assert states(fs.kalshi_anchors(fs.normalise(KALSHI_PAGE), None, charge_step=Decimal("0.0001")))["kalshi-model-fee"] == "FAIL"


def test_polymarket_page_is_reproduced_by_the_scanners_schedule():
    checks = fs.polymarket_anchors(POLYMARKET_PAGE, polymarket_schedule(), fee_type="economics_fees", taker_only=True)
    assert set(states(checks).values()) == {"PASS"} and len(checks) == 5
    assert fs.published_fee_tables(POLYMARKET_PAGE)[Decimal("0.01")] == {Decimal("0.05"): Decimal("0.05"), Decimal("0.15"): Decimal("0.13"), Decimal("0.50"): Decimal("0.25")}


def test_polymarket_checks_fail_when_the_rate_or_the_payer_differs():
    wrong_rate = states(fs.polymarket_anchors(POLYMARKET_PAGE, polymarket_schedule(0.05), fee_type="economics_fees", taker_only=True))
    assert wrong_rate["polymarket-category-rate"] == "FAIL"  # the page gives Economics 0.01
    assert wrong_rate["polymarket-fee-table"] == "PASS"  # the 0.05 column is still reproduced
    assert states(fs.polymarket_anchors(POLYMARKET_PAGE, polymarket_schedule(), fee_type="economics_fees", taker_only=False))["polymarket-takers-only"] == "FAIL"
    assert states(fs.polymarket_anchors(POLYMARKET_PAGE, polymarket_schedule(), fee_type="weather_fees", taker_only=True))["polymarket-category-rate"] == "MISSING"
    moved = POLYMARKET_PAGE.replace("\\$0.13", "\\$0.14")
    table = next(check for check in fs.polymarket_anchors(moved, polymarket_schedule(), fee_type="economics_fees", taker_only=True) if check.name == "polymarket-fee-table")
    assert table.state == "FAIL" and "at $0.15 the page says $0.14, the scanner $0.13" in table.scanner


def test_fee_quote_shows_each_step():
    quote = fs.fee_quote(kalshi_schedule(), price=Decimal("0.055"), quantity=Decimal(1))
    assert quote == {
        "schedule": "kalshi-quadratic_with_maker_fees-x1",
        "cost": "0.055",
        "fee_before_rounding": "0.00363825",
        "fill_fee": "0.003639",
        "order_rounding": "0.000061",
        "total_fees": "0.0037",
        "total_paid": "0.0587",
    }
    assert fs.fee_quote(polymarket_schedule(), price=Decimal("0.5"), quantity=Decimal(100))["total_fees"] == "0.25"
    with pytest.raises(ValueError):
        fs.fee_quote(polymarket_schedule(), price=Decimal("1.2"), quantity=Decimal(1))


# --------------------------------------------------------------------------------------------
# Listings
# --------------------------------------------------------------------------------------------


class FakeKalshi:
    def __init__(self, fail: set[str] = frozenset()):
        self.fail = fail

    def series_list(self, *, category, tag):
        assert (category, tag) == ("Economics", "Fed")
        return [{"ticker": "KXFED", "fee_type": "quadratic", "fee_multiplier": 1}, dict(KALSHI_SERIES)]

    def open_events(self, series_ticker):
        if series_ticker in self.fail:
            raise VenueError(f"GET events {series_ticker} -> HTTP 429")
        markets = [
            {"ticker": f"{series_ticker}-27JAN-H0", "title": "Hold in January?", "status": "active", "open_time": "2025-09-29T14:00:00Z", "close_time": "2027-01-27T18:59:00Z", "rules_primary": "Rule A.", "rules_secondary": "Rule B."},
            {"ticker": f"{series_ticker}-26NOV-H0", "title": "Hold in November?", "status": "finalized", "rules_primary": "Old."},
        ]
        return [{"event_ticker": f"{series_ticker}-27JAN", "title": "Fed decision in Jan 2027?", "markets": markets}]


class FakePolymarket:
    def __init__(self, fail: set[str] = frozenset()):
        self.fail = fail

    def open_events(self, *, tag_slug):
        if tag_slug in self.fail:
            raise VenueError(f"GET events tagged {tag_slug} -> HTTP 503")
        closed = {**POLYMARKET_MARKET, "conditionId": "0xdead", "closed": True}
        decision = {"slug": "fed-decision-in-january", "title": "Fed Decision in January?", "series": [{"slug": "fomc"}], "markets": [POLYMARKET_MARKET, closed]}
        cuts = {"slug": "how-many-cuts", "title": "How many Fed rate cuts in 2027?", "series": [], "markets": [{**POLYMARKET_MARKET, "conditionId": "0xcut"}]}
        yields = {"slug": "ten-year-yield", "title": "How high will the 10-year yield go?", "series": [], "markets": [{**POLYMARKET_MARKET, "conditionId": "0xyld"}]}
        return {"fed": [decision, cuts], "fed-rates": [decision, yields]}[tag_slug]


def test_kalshi_listing_keeps_open_contracts_and_names_the_family():
    read = listing.read_kalshi(FakeKalshi(), FED, pause=0)
    assert [(c.external_id, c.family) for c in read.contracts] == [("KXFED-27JAN-H0", None), ("KXFEDDECISION-27JAN-H0", "fed-decision")]
    contract = read.contracts[1]
    assert contract.rules == "Rule A.\n\nRule B." and len(contract.rules_hash) == 64
    assert contract.listed_at == datetime(2025, 9, 29, 14, tzinfo=timezone.utc)
    assert (read.groups, read.events, read.failed) == (2, 2, False)


def test_a_series_that_cannot_be_read_is_not_taken_for_delisted():
    read = listing.read_kalshi(FakeKalshi(fail={"KXFED"}), FED, pause=0)
    assert [c.external_id for c in read.contracts] == ["KXFEDDECISION-27JAN-H0"]
    assert read.unread_series == {"KXFED"} and not read.failed
    assert not read.covers("KXFED") and read.covers("KXFEDDECISION")
    assert listing.read_kalshi(FakeKalshi(fail={"KXFED", "KXFEDDECISION"}), FED, pause=0).failed


def test_polymarket_listing_skips_closed_markets_and_names_the_family():
    read = listing.read_polymarket(FakePolymarket(), FED)
    # An event under two of the topic's tags is listed once.
    assert [(c.external_id, c.family, c.series_ref) for c in read.contracts] == [("0xabc", "fed-decision", "fomc"), ("0xcut", None, None), ("0xyld", None, None)]
    assert read.contracts[0].fee["rate"] == 0.01 and len(read.markets) == 3 and read.events == 3
    # A tag that cannot be read leaves holes, so the whole reading is set aside rather than trusted.
    partial = listing.read_polymarket(FakePolymarket(fail={"fed-rates"}), FED)
    assert partial.failed and partial.contracts == [] and "fed-rates" in partial.errors[0]


def test_fee_models_come_from_the_adapters_and_flag_what_they_cannot_model():
    kalshi_read, polymarket_read = listing.read_kalshi(FakeKalshi(), FED, pause=0), listing.read_polymarket(FakePolymarket(), FED)
    models, facts = verifier._fee_models(FED, kalshi_read, polymarket_read, Decimal("0.0001"))
    assert [(model.venue, model.schedule.rate, model.problem) for model in models] == [(Venue.KALSHI, Decimal("0.07"), None), (Venue.POLYMARKET, Decimal("0.01"), None)]
    assert facts == {"fed-decision": {"fee_types": ["economics_fees"], "taker_only": True}}

    kalshi_read.series[1]["fee_type"] = "flat"
    flat, _ = verifier._fee_models(FED, kalshi_read, polymarket_read, Decimal("0.0001"))
    assert flat[0].schedule is None and "not a structure the scanner models" in flat[0].problem


# --------------------------------------------------------------------------------------------
# Findings
# --------------------------------------------------------------------------------------------


def source(spec: fs.SourceSpec, state: SourceState, **extra) -> SourceReport:
    return SourceReport(key=spec.key, venue=spec.venue, kind=spec.kind, title=spec.title, url=spec.url, why=spec.why, state=state, **extra)


def test_a_changed_page_needs_a_look_unless_a_model_cleared_it_and_the_figures_hold():
    changed = source(fs.POLYMARKET_FEES, SourceState.CHANGED, diff="-old\n+new")
    (finding,) = verifier._source_findings(changed, set(), {Venue.POLYMARKET: True})
    assert finding.severity is Severity.REVIEW
    (cleared,) = verifier._source_findings(changed, {Venue.POLYMARKET}, {Venue.POLYMARKET: True})
    assert cleared.severity is Severity.INFO
    (still,) = verifier._source_findings(changed, {Venue.POLYMARKET}, {Venue.POLYMARKET: False})
    assert still.severity is Severity.REVIEW  # a model's word does not outweigh a figure that no longer matches


def test_a_site_that_always_refuses_programs_is_a_note_but_a_page_that_stops_reading_is_not():
    never = source(fs.KALSHI_FEE_SCHEDULE, SourceState.UNREADABLE, error="HTTP 429", standing=True)
    assert verifier._source_findings(never, set(), {})[0].severity is Severity.INFO
    stopped = source(fs.POLYMARKET_FEES, SourceState.UNREADABLE, error="HTTP 500", version_since=datetime(2026, 12, 1, tzinfo=timezone.utc))
    (finding,) = verifier._source_findings(stopped, set(), {})
    assert finding.severity is Severity.REVIEW and "2026-12-01" in finding.detail


def test_an_api_fee_change_needs_a_look_but_new_listings_do_not():
    changes = fs.entry_changes({"KXFEDDECISION": {"fee_multiplier": 0.5}}, {"KXFEDDECISION": {"fee_multiplier": 1}, "KXNEW": {"fee_multiplier": 1}})
    report = source(fs.KALSHI_SERIES_FEES, SourceState.CHANGED, changes=changes, changes_total=2)
    review, info = verifier._source_findings(report, set(), {})
    assert review.severity is Severity.REVIEW and review.title == "Kalshi changed the fee of KXFEDDECISION"
    assert info.severity is Severity.INFO and "1 entries added, 0 removed" in info.title
    assert verifier._fee_changed(report)
    only_new = source(fs.KALSHI_SERIES_FEES, SourceState.CHANGED, changes=changes[1:], changes_total=1)
    assert not verifier._fee_changed(only_new)


def test_scheduled_changes_and_event_overrides_are_reported_while_they_exist():
    entry = {"series_ticker": "KXFEDDECISION", "fee_type": "quadratic", "fee_multiplier": 0.5, "scheduled_ts": "2027-01-01T00:00:00Z"}
    first = verifier._scheduled_findings(source(fs.KALSHI_SERIES_FEE_CHANGES, SourceState.FIRST_READ), {"1": entry})
    assert first[0].severity is Severity.REVIEW and "2027-01-01" in first[0].title
    later = verifier._scheduled_findings(source(fs.KALSHI_SERIES_FEE_CHANGES, SourceState.UNCHANGED), {"1": entry})
    assert later[0].severity is Severity.INFO
    override = {"event_ticker": "KXFEDDECISION-27JAN", "fee_type_override": "flat", "fee_multiplier_override": 1, "scheduled_ts": "2027-01-01T00:00:00Z"}
    always = verifier._scheduled_findings(source(fs.KALSHI_EVENT_FEE_OVERRIDES, SourceState.UNCHANGED), {"9": override})
    assert always[0].severity is Severity.REVIEW  # the scanner misprices that event for as long as the override stands
    assert verifier._source_findings(source(fs.KALSHI_SERIES_FEE_CHANGES, SourceState.CHANGED), set(), {}) == []


# --------------------------------------------------------------------------------------------
# The reviewing model
# --------------------------------------------------------------------------------------------


def make_case() -> verifier.Case:
    page = fs.normalise(POLYMARKET_PAGE)
    return verifier.Case(
        topic_title="Federal Reserve",
        baseline=False,
        sources=[
            verifier.CaseSource(
                key=fs.POLYMARKET_FEES.key, venue=Venue.POLYMARKET, kind=SourceKind.DOCUMENT, title="Fees", url="https://example/fees", why="rates", state=SourceState.CHANGED, shown=page, diff="-old\n+new"
            ),
            verifier.CaseSource(
                key=fs.KALSHI_FEE_SCHEDULE.key, venue=Venue.KALSHI, kind=SourceKind.FILE, title="Fee schedule", url="https://example/pdf", why="formula", state=SourceState.UNREADABLE, shown="", error="HTTP 429"
            ),
        ],
        fee_models=[
            FeeModel(venue=Venue.KALSHI, family="fed-decision", applies_to="series KXFEDDECISION", schedule=kalshi_schedule(), formula="x"),
            FeeModel(venue=Venue.POLYMARKET, family="fed-decision", applies_to="20 markets", schedule=polymarket_schedule(), formula="y"),
        ],
        anchors=fs.polymarket_anchors(page, polymarket_schedule(), fee_type="economics_fees", taker_only=True),
        listings=[ListingReport(venue=Venue.KALSHI, ok=True, open_contracts=1, events=1, new_total=1)],
        new_contracts=[verifier.CaseContract(venue=Venue.KALSHI, external_id="KXFEDDECISION-27JAN-H0", title="Hold in January?", event_title="Fed decision in Jan 2027?", family="fed-decision", rules="Rule A.")],
        new_contracts_left_out=0,
        schedules={Venue.KALSHI: kalshi_schedule(), Venue.POLYMARKET: polymarket_schedule()},
        charge_step=Decimal("0.0001"),
    )


def answer(**overrides) -> str:
    body = {
        "fee_rules": [
            {
                "venue": "POLYMARKET",
                "verdict": "CONSISTENT",
                "summary": "The rate is unchanged.",
                "quotes": [{"source_key": fs.POLYMARKET_FEES.key, "text": "Fees are rounded to   5 decimal places."}, {"source_key": fs.POLYMARKET_FEES.key, "text": "Fees are waived in December."}],
                "needs_person": False,
                "action": None,
            }
        ],
        "contracts": [{"venue": "KALSHI", "external_id": "KXFEDDECISION-27JAN-H0", "note": "Pairs with the January 'No change' market."}, {"venue": "KALSHI", "external_id": "MADE-UP", "note": "x"}],
        "attention": [],
        "handoff_note": "One new meeting bucket.",
    }
    return json.dumps({**body, **overrides})


def message(stop_reason: str, *blocks) -> SimpleNamespace:
    usage = SimpleNamespace(input_tokens=100, output_tokens=20, cache_read_input_tokens=50, cache_creation_input_tokens=0)
    return SimpleNamespace(stop_reason=stop_reason, content=list(blocks), usage=usage, model="claude-opus-5-5")


class FakeMessages:
    def __init__(self, replies, log):
        self.replies, self.log = replies, log

    def create(self, **request):
        self.log.append(request)
        reply = self.replies.pop(0)
        if isinstance(reply, Exception):
            raise reply
        return reply


class FakeClient:
    def __init__(self, replies):
        self.requests: list[dict] = []
        self.messages = FakeMessages(replies, self.requests)
        self.beta = SimpleNamespace(messages=self.messages)


def test_the_model_can_ask_for_a_fee_and_its_quotes_are_checked():
    tool_use = SimpleNamespace(type="tool_use", id="toolu_1", name="scanner_fee", input={"venue": "KALSHI", "price": "0.055", "quantity": "1", "balance_precision": "0.01"})
    client = FakeClient([message("tool_use", tool_use), message("end_turn", SimpleNamespace(type="text", text=answer()))])
    review = llm.ClaudeReviewer(model="claude-opus-5-5", effort="high", client=client).review(make_case())

    assert review.state == "DONE" and review.model == "claude-opus-5-5"
    assert review.tool_calls == [{"tool": "scanner_fee", "input": tool_use.input, "output": {**fs.fee_quote(kalshi_schedule().model_copy(update={"order_charge_step": Decimal("0.01")}), price=Decimal("0.055"), quantity=Decimal(1))}}]
    assert review.tool_calls[0]["output"]["total_paid"] == "0.06"
    assert [quote.found for quote in review.fee_rules[0].quotes] == [True, False]  # whitespace may differ; invented text is marked
    assert [note.external_id for note in review.contracts] == ["KXFEDDECISION-27JAN-H0"]  # a note on a contract that was not in the case is dropped
    assert review.usage == {"input_tokens": 200, "output_tokens": 40, "cache_read_input_tokens": 100, "cache_creation_input_tokens": 0, "requests": 2}

    first, second = client.requests
    assert first["model"] == "claude-opus-5-5" and first["fallbacks"] == "default" and first["betas"] == [llm.FALLBACK_BETA]
    assert first["output_config"]["effort"] == "high" and first["output_config"]["format"]["type"] == "json_schema"
    assert first["thinking"] == {"type": "adaptive"} and first["tools"][0]["name"] == "scanner_fee"
    result = second["messages"][-1]["content"][0]
    assert result["type"] == "tool_result" and result["tool_use_id"] == "toolu_1" and json.loads(result["content"])["fill_fee"] == "0.003639"


def test_a_bad_tool_call_is_answered_as_an_error_and_the_review_goes_on():
    bad = SimpleNamespace(type="tool_use", id="toolu_2", name="scanner_fee", input={"venue": "KALSHI", "price": "1.5", "quantity": "1", "balance_precision": None})
    client = FakeClient([message("tool_use", bad), message("end_turn", SimpleNamespace(type="text", text=answer()))])
    review = llm.ClaudeReviewer(model="m", effort="high", client=client).review(make_case())
    assert review.state == "DONE" and "price must be between 0 and 1" in review.tool_calls[0]["error"]
    assert client.requests[1]["messages"][-1]["content"][0]["is_error"] is True


def test_the_review_is_resent_without_fallbacks_when_the_api_rejects_them():
    rejected = anthropic.BadRequestError("fallbacks: unknown parameter", response=httpx2.Response(400, request=httpx2.Request("POST", "https://api.example/v1/messages")), body=None)
    client = FakeClient([rejected, message("end_turn", SimpleNamespace(type="text", text=answer()))])
    review = llm.ClaudeReviewer(model="m", effort="high", client=client).review(make_case())
    assert review.state == "DONE" and "without refusal fallbacks" in review.reason
    assert "fallbacks" in client.requests[0] and "fallbacks" not in client.requests[1] and "betas" not in client.requests[1]


def test_a_refusal_an_unfinished_answer_and_an_endless_loop_are_errors():
    reviewer = lambda replies: llm.ClaudeReviewer(model="m", effort="high", client=FakeClient(replies))  # noqa: E731
    with pytest.raises(llm.ReviewError, match="declined"):
        reviewer([message("refusal")]).review(make_case())
    with pytest.raises(llm.ReviewError, match="agreed shape"):
        reviewer([message("end_turn", SimpleNamespace(type="text", text='{"fee_rules": []}'))]).review(make_case())
    tool_use = SimpleNamespace(type="tool_use", id="t", name="scanner_fee", input={"venue": "POLYMARKET", "price": "0.5", "quantity": "100", "balance_precision": None})
    with pytest.raises(llm.ReviewError, match="did not finish"):
        reviewer([message("tool_use", tool_use) for _ in range(llm.MAX_TURNS)]).review(make_case())


def test_a_failing_model_does_not_lose_the_run():
    class Broken:
        def review(self, case):
            raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.example/v1/messages"))

    material = SimpleNamespace(topic=FED, readings=[], fee_models=[], anchors=[], schedules={}, charge_step=Decimal("0.0001"))
    report = SimpleNamespace(sources=[], baseline=False, listings=[])
    review = verifier._review(Broken(), material, report, [])
    assert review.state == "FAILED" and review.reason.startswith("APIConnectionError")


def test_the_case_gives_the_model_the_scanners_model_the_checks_and_the_pages():
    text = llm.render(make_case())
    assert "taker fee = rate x quantity x price x (1 - price) with rate 0.07" in text
    assert "- PASS: [polymarket.docs.fees] The taker rate of the markets' category." in text
    assert '<source key="polymarket.docs.fees" venue="POLYMARKET" kind="DOCUMENT" state="CHANGED"' in text
    assert "<difference_from_stored_version>\n-old\n+new" in text
    assert "Could not be read: HTTP 429" in text
    assert '<contract venue="KALSHI" id="KXFEDDECISION-27JAN-H0">' in text


def test_no_key_means_no_reviewer_and_says_why(monkeypatch):
    from arbscan.settings import Settings

    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.delenv("ANTHROPIC_AUTH_TOKEN", raising=False)
    reviewer, why = llm.reviewer_from(Settings())
    assert reviewer is None and "ANTHROPIC_API_KEY is not set" in why
    monkeypatch.setenv("ANTHROPIC_API_KEY", "test-key-not-real")
    assert llm.reviewer_from(Settings(verifier_llm="off")) == (None, "Switched off (VERIFIER_LLM=off).")
    reviewer, why = llm.reviewer_from(Settings())
    assert reviewer.model == "claude-opus-5-5" and reviewer.effort == "high" and why is None
