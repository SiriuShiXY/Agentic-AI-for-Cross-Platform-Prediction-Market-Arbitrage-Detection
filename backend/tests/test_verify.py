"""The consistency check has to notice a disagreement, or a green run means nothing."""

from __future__ import annotations

from decimal import Decimal
from types import SimpleNamespace

from arbscan.contracts import EvaluationStatus
from arbscan.fixtures import ExpectedEvaluation
from arbscan.verify import EMPTY, _check_evaluation, page_fields

EVALUATION_ID = "56eb4218-9d02-570b-a4d0-8b4a2a43fba4"
KALSHI_BOOK = "4ee4324b-5285-5eaf-8aac-12dfcfdd0cef"
POLYMARKET_BOOK = "4d23967c-44e1-54a7-8847-7f9c11792988"


def stored_row(**overrides) -> SimpleNamespace:
    """Stands in for an EvaluationRow: the design document's example as PostgreSQL returns it."""
    values = dict(
        id=EVALUATION_ID,
        direction="KALSHI_YES_POLYMARKET_NO",
        status="PASS",
        gross_spread=Decimal("0.06"),
        position_qty=Decimal("100"),
        kalshi_cost=Decimal("45.20"),
        polymarket_cost=Decimal("50.00"),
        total_fees=Decimal("2.600"),
        net_profit=Decimal("2.200"),
        kalshi_book_snapshot_id=KALSHI_BOOK,
        polymarket_book_snapshot_id=POLYMARKET_BOOK,
    )
    return SimpleNamespace(**{**values, **overrides})


def api_summary(**overrides) -> dict:
    values = dict(
        direction="KALSHI_YES_POLYMARKET_NO",
        status="PASS",
        gross_spread="0.06",
        position_qty="100",
        kalshi_cost="45.20",
        polymarket_cost="50.00",
        total_fees="2.600",
        net_profit="2.200",
        kalshi_book={"id": KALSHI_BOOK},
        polymarket_book={"id": POLYMARKET_BOOK},
    )
    return {**values, **overrides}


def api_result(**overrides) -> dict:
    values = api_summary(kalshi_book_snapshot_id=KALSHI_BOOK, polymarket_book_snapshot_id=POLYMARKET_BOOK)
    return {**values, **overrides}


def scanner_page(**overrides) -> dict[str, list[str]]:
    values = dict(
        direction=["KALSHI_YES_POLYMARKET_NO"],
        status=["PASS"],
        gross_spread=["0.06"],
        position_qty=["100"],
        total_fees=["2.60"],
        net_profit=["2.20"],
    )
    return {**values, **overrides}


def detail_page(**overrides) -> dict[str, list[str]]:
    values = scanner_page(
        kalshi_cost=["45.20"],
        polymarket_cost=["50.00"],
        net_profit=["2.20", "2.20"],  # shown in the summary tile and in the equation
        kalshi_book_snapshot_id=[KALSHI_BOOK],
        polymarket_book_snapshot_id=[POLYMARKET_BOOK],
    )
    return {**values, **overrides}


EXPECTED = ExpectedEvaluation(
    status=EvaluationStatus.PASS,
    gross_spread="0.06",
    position_qty="100",
    kalshi_cost="45.20",
    polymarket_cost="50.00",
    total_fees="2.60",
    net_profit="2.20",
)


def check(**parts):
    arguments = dict(row=stored_row(), api_list=api_summary(), api_detail=api_result(), scanner_page=scanner_page(), detail_page=detail_page(), expected=EXPECTED)
    return _check_evaluation(**{**arguments, **parts})


# ---- reading pages -----------------------------------------------------------------------------


def test_page_fields_reads_marked_values_per_evaluation():
    html = """
    <html><head><meta charset="utf-8"><link rel="stylesheet" href="x.css"></head><body>
      <span data-field="net_profit">9.99</span>
      <table><tbody>
        <tr data-evaluation-id="a">
          <td><span class="badge" data-field="status" data-value="PASS">Pass</span></td>
          <td><span data-field="net_profit">2.<!-- -->20</span><br><img src="x.png"></td>
          <td><span data-field="position_qty">100</span><span> / </span><span>100</span></td>
        </tr>
        <tr data-evaluation-id="b">
          <td><span data-field="status" data-value="NO_POSITIVE_GROSS_SPREAD">No positive gross spread</span></td>
          <td><span data-field="net_profit">—</span></td>
        </tr>
      </tbody></table>
      <script>self.__next_f.push(["<span data-field=\\"net_profit\\">7</span>"])</script>
    </body></html>
    """

    assert page_fields(html) == {
        "a": {"status": ["PASS"], "net_profit": ["2.20"], "position_qty": ["100"]},
        "b": {"status": ["NO_POSITIVE_GROSS_SPREAD"], "net_profit": [EMPTY]},
    }


def test_page_fields_collects_every_occurrence():
    html = '<main data-evaluation-id="a"><b data-field="net_profit">2.20</b><p>= <i data-field="net_profit">2.20</i></p></main>'

    assert page_fields(html) == {"a": {"net_profit": ["2.20", "2.20"]}}


# ---- comparing ---------------------------------------------------------------------------------


def test_agreeing_sources_pass_even_when_formatted_differently():
    result = check()

    assert result.problems == []
    assert all(ok for *_, ok in result.rows)


def test_a_page_showing_a_different_amount_is_caught():
    result = check(scanner_page=scanner_page(net_profit=["2.21"]))

    assert result.problems == ["net_profit: page list disagree(s) with the database value 2.200"]


def test_one_wrong_occurrence_among_several_is_caught():
    result = check(detail_page=detail_page(net_profit=["2.20", "2.02"]))

    assert result.problems == ["net_profit: page detail disagree(s) with the database value 2.200"]


def test_an_api_value_that_differs_is_caught():
    result = check(api_detail=api_result(kalshi_cost="45.21"))

    assert result.problems == ["kalshi_cost: api detail disagree(s) with the database value 45.20"]


def test_a_page_pointing_at_another_book_is_caught():
    result = check(detail_page=detail_page(kalshi_book_snapshot_id=[POLYMARKET_BOOK]))

    assert result.problems == [f"kalshi_book_snapshot_id: page detail disagree(s) with the database value {KALSHI_BOOK}"]


def test_a_page_that_omits_a_required_field_is_caught():
    page = scanner_page()
    del page["net_profit"]

    assert check(scanner_page=page).problems == ["page list: does not display net_profit"]


def test_an_evaluation_missing_from_a_page_is_caught():
    assert check(detail_page=None).problems == ["page detail: evaluation is not on the page"]


def test_an_amount_shown_where_none_is_stored_is_caught():
    row = stored_row(status="NO_POSITIVE_GROSS_SPREAD", net_profit=None)
    result = check(row=row, api_list=api_summary(status="NO_POSITIVE_GROSS_SPREAD", net_profit=None), api_detail=api_result(status="NO_POSITIVE_GROSS_SPREAD", net_profit=None), scanner_page=scanner_page(status=["NO_POSITIVE_GROSS_SPREAD"], net_profit=[EMPTY]), detail_page=detail_page(status=["NO_POSITIVE_GROSS_SPREAD"], net_profit=["0.00"]), expected=None)

    assert result.problems == ["net_profit: page detail disagree(s) with the database value —"]


def test_consistent_sources_with_an_unexpected_value_still_fail():
    # Everything agrees on 2.21 - but the design document's example says 2.20.
    result = check(
        row=stored_row(net_profit=Decimal("2.21")),
        api_list=api_summary(net_profit="2.21"),
        api_detail=api_result(net_profit="2.21"),
        scanner_page=scanner_page(net_profit=["2.21"]),
        detail_page=detail_page(net_profit=["2.21", "2.21"]),
    )

    assert result.problems == ["expected value - net_profit: expected 2.20, got 2.21"]
    assert [name for name, *_, ok in result.rows if not ok] == ["net_profit"]
