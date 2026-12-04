"""The Seeker's run over a data folder: reading its contract list, the model step through Langflow,
and what the watchlist stores for a contract that has closed since the window.

No database, no venue and no Langflow: the contract lines have the shape of ``Fed/contracts.jsonl``
and the job shapes are the ones Langflow 1.11.4 returned on 2026-12-02, cut down.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from decimal import Decimal

import httpx
import pytest

from arbscan.agents import seeker_folder
from arbscan.agents.propose import DEFAULT_SOURCE, _folder_market, desk_source, source_words
from arbscan.agents.seeker_llm import LangflowFlow, LangflowProblem, Recorded, transport_from_env
from arbscan.agents.seeker_prompt import Request
from arbscan.contracts import MarketStatus, Venue

NOW = datetime(2026, 12, 2, 12, 0, tzinfo=timezone.utc)
FLOW_ID = "279b095e-54ec-4589-bfbb-02e3676ba698"

KALSHI_SETTLED = {
    "venue": "KALSHI", "id": "KXFEDDECISION-26JUN-H0", "title": "Will the Federal Reserve Hike rates by 0bps at their June 2026 meeting?", "outcome_label": "Fed maintains rate",
    "event_ref": "KXFEDDECISION-26JUN", "event_title": "Fed decision in Jun 2026?", "series_ref": "KXFEDDECISION", "listed_at": "2025-06-20T14:00:00Z", "close_at": "2026-06-17T17:59:00Z",
    "status": "finalized", "result": "yes", "settled_at": "2026-06-17T18:07:43.507539Z", "strike": {"strike_type": "custom"},
    "rules": "If the Federal Reserve does not change the upper bound of the federal funds target rate at the June 2026 meeting, then the market resolves to Yes.",
    "settlement_sources": ["Federal Reserve (https://www.federalreserve.gov)"], "tokens": {"YES": "yes", "NO": "no"}, "fee": {"fee_type": "quadratic_with_maker_fees", "fee_multiplier": 1},
    "tick": "0.0100", "url": "https://kalshi.com/markets/kxfeddecision",
}  # fmt: skip
POLYMARKET_OPEN = {
    "venue": "POLYMARKET", "id": "0x3d20", "title": "Will the upper bound of the target federal funds rate be 4.5% or higher at the end of 2026?", "outcome_label": "≥ 4.5%",
    "event_ref": "what-will-the-fed-rate-be-at-the-end-of-2026", "event_title": "What will the Fed rate be at the end of 2026?", "series_ref": None,
    "listed_at": "2025-12-11T01:58:12.164032Z", "close_at": "2026-12-09 00:00:00+00", "status": "active", "result": None, "settled_at": None,
    "rules": "This market will resolve to Yes if the upper bound of the target federal funds range is 4.5% or higher after the December 2026 meeting.",
    "settlement_sources": [], "tokens": {"YES": "111", "NO": "222"}, "fee": {"enabled": True, "fee_type": "economics_fees", "rate": 0.01, "exponent": 1}, "tick": "0.001", "min_order": "5",
    "url": "https://polymarket.com/event/what-will-the-fed-rate-be-at-the-end-of-2026",
}  # fmt: skip


def folder_contracts(tmp_path):
    path = tmp_path / "contracts.jsonl"
    path.write_text("\n".join(json.dumps(line) for line in (POLYMARKET_OPEN, KALSHI_SETTLED)) + "\n\n", encoding="utf-8")
    return seeker_folder.read_contracts(path)


# --------------------------------------------------------------------------------------------
# The folder's contract list
# --------------------------------------------------------------------------------------------


def test_the_contract_list_is_read_with_both_venues_ways_of_writing_a_time(tmp_path):
    kalshi, polymarket = folder_contracts(tmp_path)  # sorted by venue, then id
    assert (kalshi.venue, kalshi.external_id, kalshi.series_ref, kalshi.outcome_label) == ("KALSHI", "KXFEDDECISION-26JUN-H0", "KXFEDDECISION", "Fed maintains rate")
    assert kalshi.close_at == datetime(2026, 6, 17, 17, 59, tzinfo=timezone.utc) and kalshi.line["strike"] == {"strike_type": "custom"}
    assert polymarket.close_at == datetime(2026, 12, 9, tzinfo=timezone.utc) and polymarket.listed_at.year == 2025
    assert polymarket.rules.startswith("This market will resolve to Yes")


def test_the_list_can_be_piped_in_instead_of_read_from_the_folder(tmp_path):
    lines = [json.dumps(KALSHI_SETTLED) + "\n", "\n", json.dumps(POLYMARKET_OPEN)]  # as standard input gives them
    assert seeker_folder.read_lines(lines) == folder_contracts(tmp_path)


def test_a_record_makes_a_closed_or_settled_market_and_never_an_open_one(tmp_path):
    kalshi, polymarket = folder_contracts(tmp_path)
    settled = seeker_folder.market_from_record(seeker_folder.market_record(kalshi), now=NOW, charge_step=Decimal("0.0001"), source="data folder Fed")
    assert settled.venue is Venue.KALSHI and settled.status is MarketStatus.SETTLED and settled.quote_currency == "USD"
    assert settled.fee_schedule is not None and settled.fee_schedule.rate == Decimal("0.07")
    assert settled.rules.raw_rules.startswith("If the Federal Reserve does not change") and settled.rules.resolution_source.startswith("Federal Reserve")
    assert settled.raw_payload["from"] == "data folder Fed" and settled.raw_payload["result"] == "yes"

    record = seeker_folder.market_record(polymarket)
    assert seeker_folder.listed_open(record) and not seeker_folder.listed_open(seeker_folder.market_record(kalshi))
    still_listed = seeker_folder.market_from_record(record, now=NOW, charge_step=Decimal("0.0001"), source="data folder Fed")
    assert still_listed.status is MarketStatus.CLOSED  # the record says nothing about today
    assert still_listed.outcome_tokens == {"YES": "111", "NO": "222"} and still_listed.quote_currency == "USDC" and still_listed.fee_schedule.rate == Decimal("0.01")
    assert json.loads(json.dumps(record)) == record  # kept with the run, so it has to survive JSON


class FakeVenues:
    """Stands in for ``arbscan.agents.propose.Venues``: says what each venue lists today."""

    def __init__(self, listed: dict[str, MarketStatus]) -> None:
        self.listed, self.asked = listed, []

    def _answer(self, record_id: str, base: dict):
        self.asked.append(record_id)
        if record_id not in self.listed:
            return None
        market = seeker_folder.market_from_record(base, now=NOW, charge_step=Decimal("0.0001"), source="venue")
        return market.model_copy(update={"status": self.listed[record_id]})

    def kalshi(self, ticker, series_ref, now):
        return self._answer(ticker, KALSHI_SETTLED)

    def polymarket(self, condition_id, event_slug, now):
        return self._answer(condition_id, POLYMARKET_OPEN)


def test_a_contract_still_open_is_stored_from_its_venue_and_a_closed_one_from_the_record(tmp_path):
    kalshi, polymarket = (seeker_folder.market_record(contract) for contract in folder_contracts(tmp_path))
    venues = FakeVenues({"0x3d20": MarketStatus.OPEN})
    assert _folder_market(venues, polymarket, NOW, charge_step=Decimal("0.0001"), source="data folder Fed").status is MarketStatus.OPEN
    assert _folder_market(venues, kalshi, NOW, charge_step=Decimal("0.0001"), source="data folder Fed").status is MarketStatus.SETTLED
    assert venues.asked == ["0x3d20"]  # a settled record is not asked about

    gone = FakeVenues({})  # open when the folder was written, no longer listed today
    assert _folder_market(gone, polymarket, NOW, charge_step=Decimal("0.0001"), source="data folder Fed").status is MarketStatus.CLOSED
    closed_since = FakeVenues({"0x3d20": MarketStatus.CLOSED})
    made = _folder_market(closed_since, polymarket, NOW, charge_step=Decimal("0.0001"), source="data folder Fed")
    assert made.status is MarketStatus.CLOSED and made.raw_payload["from"] == "data folder Fed"


def test_the_desk_says_where_its_pairs_come_from(monkeypatch):
    folder = {"source": {"kind": "folder", "what": "the data folder Fed/ (2026-05-14 to 2026-05-22)", "as_of": "2026-05-14"}}
    assert source_words(folder) == "the data folder Fed/ (2026-05-14 to 2026-05-22), contracts and the Fed as of 2026-05-14"
    assert "today" in source_words({"source": {"kind": "listing"}}) and "today" in source_words({})  # a run stored before sources were recorded
    monkeypatch.delenv("SEEKER_DESK_SOURCE", raising=False)
    assert desk_source() == DEFAULT_SOURCE == "fed-folder"
    monkeypatch.setenv("SEEKER_DESK_SOURCE", " fed ")
    assert desk_source() == "fed"


# --------------------------------------------------------------------------------------------
# The model step through Langflow
# --------------------------------------------------------------------------------------------

QUESTION = Request(kind="claims", system="Return JSON only.", user="State the claim of each contract.", ids=("KALSHI:A",))


def langflow_that(job_states: list[dict], *, flows=None, log=None, seen=None):
    """A Langflow that answers the job question with each of ``job_states`` in turn (the last one repeats)."""
    states = list(job_states)

    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append((request.method, request.url.path, json.loads(request.content) if request.content else dict(request.url.params)))
        if request.url.path == "/api/v1/flows/":
            return httpx.Response(200, json=flows if flows is not None else [{"id": FLOW_ID, "endpoint_name": "seeker-reader"}])
        if request.url.path == f"/api/v1/flows/{FLOW_ID}":
            return httpx.Response(200, json={"data": {"nodes": [{"id": "ChatInput-reader"}, {"id": "Model-reader", "data": {"node": {"template": {"model": {"value": [{"name": "gpt-5.6-luna"}]}}}}}]}})
        if request.method == "POST" and request.url.path == "/api/v2/workflows":
            return httpx.Response(202, json={"job_id": "job-1", "status": "queued"})
        if request.url.path == "/api/v1/monitor/messages":
            return httpx.Response(200, json=log if log is not None else [{"properties": {"usage": {"input_tokens": 40, "output_tokens": 10, "total_tokens": 50}, "source": {"source": "gpt-5.6-luna"}}}])
        state = states.pop(0) if len(states) > 1 else states[0]
        return httpx.Response(state.pop("http", 200) if "http" in state else 200, json=state)

    return httpx.Client(base_url="http://langflow:7860", transport=httpx.MockTransport(handler), headers={"x-api-key": "k"})


def test_a_question_goes_to_the_reader_flow_and_its_answer_is_kept(tmp_path):
    seen = []
    answer_text = '```json\n{"contracts": [{"id": "KALSHI:A", "claim": {"kind": "unmodelled"}}]}\n```'
    client = langflow_that([{"status": "in_progress"}, {"status": "completed", "output": {"text": answer_text}, "session_id": "s"}], seen=seen)
    flow = LangflowFlow(url="http://langflow:7860", api_key="k", store=Recorded(tmp_path), client=client, pause=0.0)
    flow.connect()
    assert flow.label == "langflow:gpt-5.6-luna"  # the model the flow holds, read from its model node

    assert flow.ask(QUESTION) == {"contracts": [{"id": "KALSHI:A", "claim": {"kind": "unmodelled"}}]}
    submitted = next(body for method, path, body in seen if method == "POST")
    assert submitted["flow_id"] == FLOW_ID and submitted["mode"] == "background" and submitted["input_value"] == QUESTION.user
    assert submitted["tweaks"] == {"Model-reader": {"system_message": QUESTION.system}}  # the instructions travel as the model node's system message
    assert submitted["session_id"] == f"seeker-{QUESTION.key}-1"
    assert flow.usage == {"requests": 1, "input_tokens": 40, "output_tokens": 10, "total_tokens": 50, "from_store": 0} and flow.served_as == {"gpt-5.6-luna"}
    meta = json.loads((tmp_path / "responses" / f"{QUESTION.key}.meta.json").read_text())
    assert meta["model"] == "gpt-5.6-luna" and meta["usage"]["total_tokens"] == 50 and meta["via"] == "langflow flow seeker-reader"

    calls = len(seen)
    assert flow.ask(QUESTION)["contracts"][0]["id"] == "KALSHI:A" and len(seen) == calls and flow.usage["from_store"] == 1  # asked once, read back after that


def test_a_missing_model_key_is_reported_once_and_not_asked_about_again(tmp_path):
    failed = {"http": 500, "detail": {"code": "JOB_FAILED", "error_detail": {"data": {"text": "Incorrect API key provided. Check the provider's settings."}}}}
    seen = []
    flow = LangflowFlow(url="http://langflow:7860", api_key="k", store=Recorded(tmp_path), client=langflow_that([failed], seen=seen), pause=0.0)
    with pytest.raises(LangflowProblem) as caught:
        flow.ask(QUESTION)
    assert "Model Providers" in str(caught.value) and sum(1 for method, _, _ in seen if method == "POST") == 1
    assert not (tmp_path / "responses" / f"{QUESTION.key}.json").exists()


def test_without_the_flow_a_run_is_told_what_to_start(tmp_path, monkeypatch):
    flow = LangflowFlow(url="http://langflow:7860", api_key="k", store=Recorded(tmp_path), client=langflow_that([], flows=[{"id": "x", "endpoint_name": "seeker-desk"}]))
    with pytest.raises(LangflowProblem) as caught:
        flow.connect()
    assert "make agent" in str(caught.value)

    for name in ("OPENAI_API_KEY", "LANGFLOW_API_KEY"):
        monkeypatch.setenv(name, "")
    monkeypatch.setattr("arbscan.agents.seeker_llm._from_dotenv", lambda name: None)
    transport, note = transport_from_env(tmp_path / "answers")
    assert isinstance(transport, Recorded) and "No model is configured" in note
    monkeypatch.setenv("SEEKER_LLM", "off")
    assert "Switched off" in transport_from_env(tmp_path / "answers")[1]


def test_recorded_answers_serve_a_run_that_has_no_model_to_ask(tmp_path):
    store = Recorded(tmp_path)
    store.store(QUESTION, {"contracts": []}, {"model": "gpt-5.6-luna", "usage": {"total_tokens": 50}})
    other = Request(kind="claims", system="Return JSON only.", user="Another event.", ids=("KALSHI:B",))

    reader = Recorded(tmp_path, leave_requests=False)
    assert reader.label == "recorded"
    assert reader.ask(QUESTION) == {"contracts": []} and reader.label == "recorded:gpt-5.6-luna"  # who answered, from the note beside the answer
    assert reader.ask(other) is None and not list((tmp_path / "requests").iterdir())  # nothing is left behind for a question nobody can answer

    assert store.ask(other) is None and [path.name for path in (tmp_path / "requests").iterdir()] == [f"{other.key}.json"]  # the default still leaves the question
