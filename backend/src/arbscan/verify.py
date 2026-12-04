"""End-to-end consistency check.

For one stored run, every evaluation is read three ways - straight from PostgreSQL, through the
API, and out of the HTML the web app renders for it - and all of them have to agree field by
field. When a fixture file is given, the stored results must also equal the fixture's expected
values, and the run must have been produced from exactly that file.

The page marks each value it displays with ``data-field`` (and ``data-value`` when the visible
text is a translated label), inside an element carrying ``data-evaluation-id``. Amounts are
compared as decimals, so "2.200" in the database and "2.20" on the page are equal; anything that
differs in value is a failure.

When a run of the simulated executor is stored, the newest one is checked too: the totals stored
with the run against its own trades added up in SQL, and against the API.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from collections.abc import Callable
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
from html.parser import HTMLParser
from pathlib import Path
from uuid import UUID

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from arbscan.contracts import RunStatus
from arbscan.db.models import EvaluationRow, ExecutorRunRow, ExecutorTradeRow, ScanRunRow
from arbscan.fixtures import expectation_mismatches, load_fixture

AMOUNTS = ("gross_spread", "position_qty", "kalshi_cost", "polymarket_cost", "total_fees", "net_profit")
LABELS = ("direction", "status", "kalshi_book_snapshot_id", "polymarket_book_snapshot_id")
FIELDS = ("direction", "status", *AMOUNTS, "kalshi_book_snapshot_id", "polymarket_book_snapshot_id")

# What the page of an evaluation has to display for the check to mean anything.
REQUIRED_ON_DETAIL = FIELDS

EMPTY = "—"  # how the pages render a value that does not exist
SOURCES = ("database", "api list", "api detail", "page detail")


class CheckFailed(Exception):
    pass


# --------------------------------------------------------------------------------------------
# Reading the three sources
# --------------------------------------------------------------------------------------------


def _fetch(url: str, attempts: int = 15) -> bytes:
    last_error: Exception | None = None
    for _ in range(attempts):
        try:
            with urllib.request.urlopen(url, timeout=10) as response:
                return response.read()
        except urllib.error.HTTPError as error:
            raise CheckFailed(f"GET {url} -> HTTP {error.code}") from error
        except (urllib.error.URLError, OSError) as error:  # not up yet
            last_error = error
            time.sleep(1)
    raise CheckFailed(f"GET {url} failed: {last_error}")


_VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "source", "track", "wbr"}


class _PageFields(HTMLParser):
    """Collect (evaluation id, field, value) for every element marked with ``data-field``."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._open: list[dict] = []
        self.found: list[tuple[str | None, str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in _VOID:
            return
        attributes = dict(attrs)
        self._open.append(
            {
                "tag": tag,
                "evaluation": attributes.get("data-evaluation-id"),
                "field": attributes.get("data-field"),
                "value": attributes.get("data-value"),
                "text": [],
            }
        )

    def handle_endtag(self, tag: str) -> None:
        if tag in _VOID or not any(element["tag"] == tag for element in self._open):
            return
        while self._open:
            element = self._open[-1]
            if element["field"] is not None:
                evaluation = next((e["evaluation"] for e in reversed(self._open) if e["evaluation"]), None)
                value = element["value"] if element["value"] is not None else "".join(element["text"]).strip()
                self.found.append((evaluation, element["field"], value))
            self._open.pop()
            if element["tag"] == tag:
                break

    def handle_data(self, data: str) -> None:
        for element in self._open:
            if element["field"] is not None:
                element["text"].append(data)


def page_fields(html: str) -> dict[str, dict[str, list[str]]]:
    """``{evaluation id: {field: [every value shown for it]}}`` for one rendered page."""
    parser = _PageFields()
    parser.feed(html)
    parser.close()
    fields: dict[str, dict[str, list[str]]] = {}
    for evaluation, name, value in parser.found:
        if evaluation is not None:
            fields.setdefault(evaluation, {}).setdefault(name, []).append(value)
    return fields


def _as_text(value: object) -> str:
    return EMPTY if value is None else str(value)


# --------------------------------------------------------------------------------------------
# Comparing
# --------------------------------------------------------------------------------------------


def _same(name: str, left: str, right: str) -> bool:
    if name not in AMOUNTS or EMPTY in (left, right):
        return left == right
    try:
        return Decimal(left) == Decimal(right)
    except InvalidOperation:
        return False


def _from_summary(summary: dict, name: str) -> object:
    """A field of an API Scanner row; the row nests each book, so its id is one level down."""
    if name.endswith("_book_snapshot_id"):
        book = summary.get(name.removesuffix("_snapshot_id"))
        return book["id"] if book is not None else None
    return summary.get(name)


@dataclass
class EvaluationCheck:
    evaluation_id: str
    direction: str
    rows: list[tuple[str, dict[str, str], str | None, bool]] = field(default_factory=list)  # field, shown per source, expected, ok
    problems: list[str] = field(default_factory=list)


def _check_evaluation(
    row: EvaluationRow,
    api_list: dict | None,
    api_detail: dict,
    detail_page: dict[str, list[str]] | None,
    expected: object | None,
) -> EvaluationCheck:
    check = EvaluationCheck(evaluation_id=str(row.id), direction=row.direction)
    if api_list is None:
        check.problems.append("missing from the API evaluation list")
    if detail_page is None:
        check.problems.append("page detail: evaluation is not on the page")
    else:
        for missing in (f for f in REQUIRED_ON_DETAIL if f not in detail_page):
            check.problems.append(f"page detail: does not display {missing}")

    for name in FIELDS:
        database = _as_text(getattr(row, name))
        shown: dict[str, list[str]] = {
            "database": [database],
            "api list": [_as_text(_from_summary(api_list, name))] if api_list is not None else [],
            "api detail": [_as_text(api_detail.get(name))],
            "page detail": (detail_page or {}).get(name, []),
        }
        differing = [source for source, values in shown.items() if not all(_same(name, database, value) for value in values)]
        if differing:
            check.problems.append(f"{name}: {', '.join(differing)} disagree(s) with the database value {database}")

        expected_text = None
        as_expected = True
        if expected is not None and (name in AMOUNTS or name == "status"):
            expected_text = _as_text(getattr(expected, name))
            as_expected = _same(name, database, expected_text)

        shown_text = {source: " / ".join(dict.fromkeys(values)) for source, values in shown.items()}
        check.rows.append((name, shown_text, expected_text, not differing and as_expected))

    # Reported from the stored row, so an unexpected value fails even when every source agrees on it.
    if expected is not None:
        check.problems.extend(f"expected value - {problem}" for problem in expectation_mismatches(expected, row))
    return check


# --------------------------------------------------------------------------------------------
# Entry point
# --------------------------------------------------------------------------------------------


def run_checks(
    session: Session,
    *,
    api_url: str,
    web_url: str,
    fixture_path: Path | None = None,
    run_id: UUID | None = None,
    out: Callable[[str], None] = print,
) -> bool:
    """Run the whole check, print a report, and return whether everything agreed."""
    api_url, web_url = api_url.rstrip("/"), web_url.rstrip("/")
    try:
        problems = _run(session, api_url=api_url, web_url=web_url, fixture_path=fixture_path, run_id=run_id, out=out)
    except CheckFailed as error:
        problems = [str(error)]
    out("")
    if problems:
        out(f"FAILED - {len(problems)} problem(s):")
        for problem in problems:
            out(f"  - {problem}")
        return False
    out("OK - database, API and pages agree" + (", and match the fixture's expected values." if fixture_path else "."))
    return True


def _run(session: Session, *, api_url: str, web_url: str, fixture_path: Path | None, run_id: UUID | None, out: Callable[[str], None]) -> list[str]:
    problems: list[str] = []

    # --- database -------------------------------------------------------------------------
    loaded = load_fixture(fixture_path) if fixture_path is not None else None
    if run_id is None and loaded is not None:
        run_id = loaded.fixture.run.run_id  # a fixture is checked against the run it was imported as
    if run_id is not None:
        run = session.get(ScanRunRow, run_id)
    else:
        run = session.scalars(
            select(ScanRunRow).where(ScanRunRow.status == RunStatus.COMPLETED.value).order_by(ScanRunRow.finished_at.desc()).limit(1)
        ).first()
    if run is None:
        raise CheckFailed("the scan run to check is not in the database - run `make demo` (or `make seed evaluate`) first")
    rows = session.scalars(select(EvaluationRow).where(EvaluationRow.run_id == run.id).order_by(EvaluationRow.direction.desc())).all()
    if not rows:
        raise CheckFailed(f"run {run.id} has no evaluations")

    out(f"Run {run.id}  [{run.mode} · {run.data_origin} · {run.status}]")
    out(f"  input revision  {run.input_revision}")

    # --- fixture expectations -------------------------------------------------------------
    expected: dict[str, object] = {}
    if loaded is not None:
        if loaded.input_revision != run.input_revision:
            raise CheckFailed(f"run was produced from {run.input_revision}, but {fixture_path} is {loaded.input_revision}")
        expected = {direction.value: value for direction, value in loaded.fixture.expected.items()}
        out(f"  expected values {fixture_path} ({len(expected)} direction(s))")
        for missing in sorted(set(expected) - {row.direction for row in rows}):
            problems.append(f"fixture expects a result for {missing}, but the run has none")

    # --- API ------------------------------------------------------------------------------
    # By id, not from the run list: the list is capped, and a live worker adds a run every round.
    api_run = json.loads(_fetch(f"{api_url}/api/runs/{run.id}"))
    for name, stored in (("status", run.status), ("mode", run.mode), ("data_origin", run.data_origin), ("input_revision", run.input_revision), ("evaluation_count", len(rows))):
        if api_run[name] != stored:
            problems.append(f"run {name}: database {stored!r}, API {api_run[name]!r}")
    api_list = {item["id"]: item for item in json.loads(_fetch(f"{api_url}/api/runs/{run.id}/evaluations"))}
    for extra in sorted(set(api_list) - {str(row.id) for row in rows}):
        problems.append(f"API lists evaluation {extra}, which is not in the database")

    # --- the page of each evaluation ------------------------------------------------------
    for row in rows:
        evaluation_id = str(row.id)
        detail = json.loads(_fetch(f"{api_url}/api/runs/{run.id}/evaluations/{evaluation_id}"))
        detail_page = page_fields(_fetch(f"{web_url}/runs/{run.id}/evaluations/{evaluation_id}").decode("utf-8"))
        check = _check_evaluation(
            row,
            api_list.get(evaluation_id),
            detail["evaluation"]["result"],
            detail_page.get(evaluation_id),
            expected.get(row.direction),
        )
        _print_check(check, out, with_expected=bool(expected))
        problems.extend(f"{check.direction}: {problem}" for problem in check.problems)

    problems.extend(_check_executor(session, api_url=api_url, out=out))
    return problems


# --------------------------------------------------------------------------------------------
# The simulated executor
# --------------------------------------------------------------------------------------------

# Field -> its name in the summary stored with the run.
EXECUTOR_FIELDS = {
    "decisions": "decisions",
    "paired_qty": "paired_qty",
    "capital": "capital",
    "expected_net": "expected_net_at_decisions",
    "locked_profit": "locked_profit",
    "residual_pnl": "residual_pnl",
    "net_profit": "net_profit",
    "return_a_year": "return_a_year",
}
_SIX_PLACES = Decimal("0.000001")


def _same_number(left: object, right: object) -> bool:
    if left is None or right is None:
        return left is None and right is None
    try:
        return Decimal(str(left)) == Decimal(str(right))
    except InvalidOperation:
        return False


def _check_executor(session: Session, *, api_url: str, out: Callable[[str], None]) -> list[str]:
    """The newest completed executor run: its stored totals against its trades added up, and against the API."""
    run = session.scalars(
        select(ExecutorRunRow).where(ExecutorRunRow.status == RunStatus.COMPLETED.value).order_by(ExecutorRunRow.started_at.desc(), ExecutorRunRow.id).limit(1)
    ).first()
    out("")
    if run is None:
        out("Executor: no run is stored, so there is nothing to compare.")
        return []
    summary = run.summary or {}
    trade = ExecutorTradeRow
    count, paired, capital, expected, locked, residual, net = session.execute(
        select(
            func.count(),
            func.coalesce(func.sum(trade.paired_qty), 0),
            func.coalesce(func.sum(trade.capital), 0),
            func.coalesce(func.sum(trade.expected_net), 0),
            func.coalesce(func.sum(trade.locked_profit), 0),
            func.coalesce(func.sum(trade.residual_pnl), 0),
            func.coalesce(func.sum(trade.net_profit), 0),
        ).where(trade.run_id == run.id)
    ).one()
    from_trades = {
        "decisions": count,
        "paired_qty": paired,
        "capital": capital,
        "expected_net": Decimal(expected).quantize(_SIX_PLACES),  # the run rounds this total to six places
        "locked_profit": locked,
        "residual_pnl": residual,
        "net_profit": net,
    }
    api = json.loads(_fetch(f"{api_url}/api/executor?run_id={run.id}"))["detail"]["run"]

    out(f"Executor run {run.id}  [{run.name}]")
    table = [["field", "stored with the run", "its trades added up", "api", ""]]
    problems: list[str] = []
    for name, stored_name in EXECUTOR_FIELDS.items():
        stored = summary.get(stored_name)
        cells = {"its trades added up": from_trades.get(name), "api": api.get(name)}
        ok = True
        for source, value in cells.items():
            if source == "its trades added up" and name not in from_trades:
                continue  # a ratio is stored with the run only
            if not _same_number(stored, value):
                problems.append(f"executor {name}: stored with the run {_as_text(stored)}, {source} {_as_text(value)}")
                ok = False
        table.append([name, _as_text(stored), _as_text(cells["its trades added up"]) if name in from_trades else "·", _as_text(cells["api"]), "ok" if ok else "MISMATCH"])
    widths = [max(len(line[i]) for line in table) for i in range(len(table[0]))]
    for line in table:
        out("  " + "  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip())
    return problems


def _print_check(check: EvaluationCheck, out: Callable[[str], None], *, with_expected: bool) -> None:
    columns = [*SOURCES, *(["expected"] if with_expected else [])]
    table = [["field", *columns, ""]]
    for name, shown, expected_text, ok in check.rows:
        cells = [shown[source] or "·" for source in SOURCES]
        if with_expected:
            cells.append(expected_text if expected_text is not None else "·")
        table.append([name, *(_shorten(cell) for cell in cells), "ok" if ok else "MISMATCH"])
    widths = [max(len(line[i]) for line in table) for i in range(len(table[0]))]
    out("")
    out(f"{check.direction}  (evaluation {check.evaluation_id})")
    for line in table:
        out("  " + "  ".join(cell.ljust(width) for cell, width in zip(line, widths)).rstrip())


def _shorten(text: str) -> str:
    """Abbreviate UUIDs so the table stays readable; the comparison used the full values."""
    return f"{text[:8]}…" if len(text) == 36 and text.count("-") == 4 else text
