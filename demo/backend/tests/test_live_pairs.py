"""Which pairs the Live page shows (LIVE_PAIRS), decided without a database."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest

from arbscan.api import ticker
from arbscan.contracts import ReviewStatus, Verdict

CLOSE = datetime(2026, 12, 9, 19, 0, tzinfo=timezone.utc)


def _pair(label: str, verdict: Verdict | None, *, kalshi_status: str = "OPEN", close_at: datetime = CLOSE):
    """A stored pair as the Live endpoints read it; ``verdict`` is the newest decision for its current rule texts."""
    kalshi = SimpleNamespace(external_id=f"KXFEDDECISION-26DEC-{label}", title=f"Fed decision in Dec 2026? {label}", event_title="Fed decision in Dec 2026?",
                             outcome_label=label, close_at=close_at, status=kalshi_status, data_origin="LIVE",
                             fee_schedule={"model": "QUADRATIC", "rate": "0.07"}, raw_payload={})  # fmt: skip
    polymarket = SimpleNamespace(external_id=f"0x{label.lower()}", outcome_label=label, status="OPEN", data_origin="LIVE",
                                 outcome_tokens={"YES": f"yes-{label}", "NO": f"no-{label}"}, fee_schedule=None)  # fmt: skip
    return SimpleNamespace(id=uuid4(), kalshi_market=kalshi, polymarket_market=polymarket, verdict=None if verdict is None else SimpleNamespace(verdict=verdict.value))


class _Session:
    def __init__(self, pairs):
        self.pairs = pairs

    def scalars(self, _query):
        return iter(self.pairs)


@pytest.fixture
def stored(monkeypatch):
    """Five stored pairs: one approved, two nobody has decided, one whose approval was taken back, one rejected."""
    monkeypatch.setattr(ticker, "verdict_for_rule_versions", lambda session, pair, now: pair.verdict)
    return _Session(
        [
            _pair("H25", None),
            _pair("H0", Verdict.EQUIVALENT),
            _pair("C25", None),
            _pair("C26", Verdict.NEEDS_REVIEW),
            _pair("H26", Verdict.NON_EQUIVALENT),
        ]
    )


def _tickers(pairs):
    return [pair.kalshi_ticker.rsplit("-", 1)[1] for pair in pairs]


def test_the_switch_is_off_unless_it_says_approved(monkeypatch):
    monkeypatch.delenv("LIVE_PAIRS", raising=False)
    assert ticker.pairs_mode() == ticker.ALL
    for value in ("", "all", "yes", "true", "1", "tracked", "seeker"):
        monkeypatch.setenv("LIVE_PAIRS", value)
        assert ticker.pairs_mode() == ticker.ALL, value
    for value in ("approved", " Approved ", "APPROVED"):
        monkeypatch.setenv("LIVE_PAIRS", value)
        assert ticker.pairs_mode() == ticker.APPROVED, value


def test_by_default_every_open_pair_nobody_rejected_is_on_the_page(monkeypatch, stored):
    monkeypatch.delenv("LIVE_PAIRS", raising=False)
    shown = ticker.live_pairs(stored)
    assert _tickers(shown) == ["C25", "C26", "H0", "H25"]  # the rejected one is not scanned and not shown
    assert [pair.review_status for pair in shown] == [ReviewStatus.PENDING, ReviewStatus.PENDING, ReviewStatus.APPROVED, ReviewStatus.PENDING]
    assert sorted(ticker._live_ticks(stored)) == [f"KXFEDDECISION-26DEC-{label}" for label in ("C25", "C26", "H0", "H25")]
    view = ticker.live_view(stored)
    assert (view.pairs, view.shown, view.held_back) == ("all", 4, 0)


def test_approved_keeps_the_page_to_pairs_a_person_approved(monkeypatch, stored):
    monkeypatch.setenv("LIVE_PAIRS", "approved")
    shown = ticker.live_pairs(stored)
    assert _tickers(shown) == ["H0"] and shown[0].review_status is ReviewStatus.APPROVED
    # Kalshi's books are read for the pairs on the page, so for this one alone.
    assert list(ticker._live_ticks(stored)) == ["KXFEDDECISION-26DEC-H0"]
    # Three more wait for a decision: two never reviewed and one whose approval was taken back. The rejected pair is not one of them.
    view = ticker.live_view(stored)
    assert (view.pairs, view.shown, view.held_back, view.closed) == ("approved", 1, 3, 0)


def test_a_pair_joins_the_page_when_it_is_approved_and_leaves_when_that_is_taken_back(monkeypatch, stored):
    monkeypatch.setenv("LIVE_PAIRS", "approved")
    candidate = stored.pairs[0]  # H25, awaiting review
    assert "H25" not in _tickers(ticker.live_pairs(stored))
    candidate.verdict = SimpleNamespace(verdict=Verdict.EQUIVALENT.value)  # "Approve and track"
    assert _tickers(ticker.live_pairs(stored)) == ["H0", "H25"]
    assert ticker.live_view(stored).held_back == 2
    candidate.verdict = SimpleNamespace(verdict=Verdict.NEEDS_REVIEW.value)  # "Back to awaiting review"
    assert _tickers(ticker.live_pairs(stored)) == ["H0"]
    candidate.verdict = None  # a venue changed its rule text: no decision exists for the new version
    assert _tickers(ticker.live_pairs(stored)) == ["H0"]


def test_an_approved_pair_whose_market_closed_is_on_neither_page(monkeypatch):
    monkeypatch.setattr(ticker, "verdict_for_rule_versions", lambda session, pair, now: pair.verdict)
    session = _Session([_pair("H0", Verdict.EQUIVALENT, kalshi_status="CLOSED"), _pair("H25", Verdict.EQUIVALENT, close_at=CLOSE + timedelta(days=49))])
    for value in ("all", "approved"):
        monkeypatch.setenv("LIVE_PAIRS", value)
        assert _tickers(ticker.live_pairs(session)) == ["H25"], value
        assert ticker.live_view(session).closed == 1, value  # the page can say why an approved pair is missing


def test_only_approved_pairs_of_a_closed_market_are_counted_as_closed(monkeypatch):
    monkeypatch.setenv("LIVE_PAIRS", "approved")
    monkeypatch.setattr(ticker, "verdict_for_rule_versions", lambda session, pair, now: pair.verdict)
    settled = [_pair("H0", Verdict.EQUIVALENT, kalshi_status="SETTLED"), _pair("C25", None, kalshi_status="SETTLED"), _pair("C26", Verdict.NON_EQUIVALENT, kalshi_status="SETTLED")]
    view = ticker.live_view(_Session(settled))
    assert (view.shown, view.held_back, view.closed) == (0, 0, 1)  # approved and settled: tracked, and nothing to stream
    sample = _pair("H25", Verdict.EQUIVALENT, kalshi_status="CLOSED")
    sample.kalshi_market.data_origin = sample.polymarket_market.data_origin = "SYNTHETIC"  # the demo sample is not a live pair
    assert ticker.live_view(_Session([sample])).closed == 0


def test_with_nothing_approved_the_page_is_empty_and_no_book_is_read(monkeypatch):
    monkeypatch.setenv("LIVE_PAIRS", "approved")
    monkeypatch.setattr(ticker, "verdict_for_rule_versions", lambda session, pair, now: pair.verdict)
    session = _Session([_pair("H0", None), _pair("H25", None)])

    class _NoCalls:
        def __init__(self, *_args):
            pass

        def orderbooks(self, tickers, depth):
            raise AssertionError(f"Kalshi was asked for {tickers}")

    monkeypatch.setattr(ticker.kalshi_venue, "KalshiClient", _NoCalls)
    assert ticker.live_pairs(session) == []
    view = ticker.live_view(session)
    assert (view.pairs, view.shown, view.held_back) == ("approved", 0, 2)
    books = ticker._read_kalshi(session)
    assert books.books == {} and books.source == "rest"
