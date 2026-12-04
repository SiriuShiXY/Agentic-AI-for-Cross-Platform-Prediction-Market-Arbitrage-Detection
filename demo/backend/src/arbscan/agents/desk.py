"""The desk: one fixed question, sent to the agent that runs in Langflow.

A person fills one blank on the Watchlist page:

    Give me some pairs of the contracts that are <relation> [a few more words] and add them to my watchlist for approval

and the sentence goes to the flow ``seeker-desk`` in the project's Langflow, where an agent calls
the Seeker Pairs tool (``demo/langflow/components/arbscan/seeker_pairs.py``): once to find the
relations, once to put the ones that can be tracked on the watchlist as candidates. The scanner's
API carries the question there and the answer back. What the agent may add, and that a person
still has to approve it, is settled in ``arbscan.agents.propose``, not by the agent.

A run is submitted in Langflow's background mode, which returns a job at once, and the page asks
for the job until it has ended. That way no request stays open for the length of a run, and a
run has no time limit of its own.

Three settings, from the environment (docker-compose.yml fills them): ``LANGFLOW_URL``,
``LANGFLOW_API_KEY`` (made by ``demo/langflow/setup.py``) and ``SEEKER_DESK_FLOW``, the flow's
endpoint name.
"""

from __future__ import annotations

import os
import re
import threading
import time
from dataclasses import dataclass
from typing import Any

import httpx

TEMPLATE = "Give me some pairs of the contracts that are {what} and add them to my watchlist for approval"
# What the blank can be: the word sent to the agent, and how the choice reads on the page.
RELATIONS: dict[str, tuple[str, str]] = {
    "equivalent": ("equivalent", "pay in exactly the same cases"),
    "complement": ("complements", "exactly one of the two pays"),
    "subset": ("subsets", "whenever one pays, the other pays"),
    "partition": ("a partition", "exactly one contract of a set pays"),
    "cross_horizon": ("cross-horizon", "tied, but decided on different days"),
}
EXTRA_LIMIT = 120
_EXTRA = re.compile(r"[A-Za-z0-9 ,.'%:/()&+\-]*")
WAITING = ("queued", "in_progress")
ENDED = ("completed", "failed", "cancelled", "timed_out", "suspended")


class DeskError(Exception):
    """Something a person can act on: what went wrong, and the HTTP status the API answers with."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


@dataclass(frozen=True)
class DeskSettings:
    url: str
    api_key: str
    flow: str

    @classmethod
    def from_env(cls) -> DeskSettings:
        return cls(
            url=os.environ.get("LANGFLOW_URL", "http://langflow:7860").rstrip("/"),
            api_key=os.environ.get("LANGFLOW_API_KEY", "").strip(),
            flow=os.environ.get("SEEKER_DESK_FLOW", "seeker-desk").strip() or "seeker-desk",
        )


def build_prompt(relation: str, extra: str = "") -> str:
    """The sentence sent to the agent. Only the blank varies, and only within what the page offers."""
    if relation not in RELATIONS:
        raise DeskError(422, f"relation has to be one of: {', '.join(RELATIONS)}")
    extra = " ".join((extra or "").split())
    if len(extra) > EXTRA_LIMIT:
        raise DeskError(422, f"the words after the relation are limited to {EXTRA_LIMIT} characters")
    if not _EXTRA.fullmatch(extra):
        raise DeskError(422, "the words after the relation can hold letters, digits, spaces and , . ' % : / ( ) & + -")
    return TEMPLATE.format(what=RELATIONS[relation][0] + (f" {extra}" if extra else ""))


def _first_text(value: Any) -> str | None:
    """The text Langflow put in an error message, wherever it nested it."""
    if isinstance(value, str):
        return value.strip() or None
    if isinstance(value, dict):
        for name in ("text", "message", "error", "detail"):
            found = _first_text(value.get(name))
            if found:
                return found
        for item in value.values():
            found = _first_text(item) if isinstance(item, (dict, list)) else None
            if found:
                return found
    if isinstance(value, list):
        for item in value:
            found = _first_text(item)
            if found:
                return found
    return None


def _tool_steps(value: Any, found: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Every tool call recorded anywhere in a finished job: name, what was sent, how long it took."""
    found = [] if found is None else found
    if isinstance(value, dict):
        if value.get("type") == "tool_use" and value.get("name"):
            sent = value.get("tool_input")
            if isinstance(sent, dict):  # one argument list serves every action; the empty ones say nothing
                sent = {name: item for name, item in sent.items() if item not in ("", None)}
            found.append({"tool": value["name"], "sent": sent if isinstance(sent, (dict, str)) else None, "seconds": round((value.get("duration") or 0) / 1000, 1)})
        for item in value.values():
            _tool_steps(item, found)
    elif isinstance(value, list):
        for item in value:
            _tool_steps(item, found)
    return found


def read_job(status_code: int, body: Any) -> dict[str, Any]:
    """Langflow's answer about a job, as the page needs it.

    Langflow answers 200 with the job while it waits, runs or has completed, and 500 with a
    ``JOB_FAILED`` detail once it has failed; the reason is the message the failing component
    produced (a missing model key, for example).
    """
    if status_code == 200 and isinstance(body, dict):
        status = str(body.get("status") or "").lower()
        out: dict[str, Any] = {"status": status if status in WAITING + ENDED else "in_progress", "text": None, "error": None, "steps": [], "tokens": None, "model": None}
        if status == "completed":
            output = body.get("output") or {}
            out["text"] = output.get("text") if isinstance(output, dict) else None
            out["steps"] = _tool_steps(body)
            if not out["text"]:
                out["status"], out["error"] = "failed", "The flow ended without an answer."
        elif status in ENDED:
            out["error"] = _first_text(body.get("errors")) or f"The run ended as {status.replace('_', ' ')}."
        return out
    detail = body.get("detail") if isinstance(body, dict) else body
    if isinstance(detail, dict) and detail.get("code") == "JOB_FAILED":
        return {"status": "failed", "text": None, "error": _first_text(detail.get("error_detail")) or _first_text(detail) or "The run failed.", "steps": [], "tokens": None, "model": None}
    if status_code == 404:
        raise DeskError(404, "Langflow knows no such job (it may have been started before Langflow was restarted).")
    raise DeskError(502, f"Langflow answered HTTP {status_code}: {_first_text(detail) or 'no detail'}"[:400])


class Desk:
    """Carries a question to Langflow and reads the job that answers it."""

    def __init__(self, settings: DeskSettings | None = None, transport: httpx.BaseTransport | None = None) -> None:
        self.settings = settings or DeskSettings.from_env()
        self._transport = transport
        self._flow_id: str | None = None
        self._health: tuple[float, str | None] = (0.0, None)
        self._lock = threading.Lock()

    def _client(self, timeout: float) -> httpx.Client:
        return httpx.Client(base_url=self.settings.url, timeout=timeout, headers={"x-api-key": self.settings.api_key}, transport=self._transport)

    def problem(self) -> str | None:
        """Why a question could not be sent right now, or None. Asked again at most every 15 seconds."""
        if not self.settings.api_key:
            return "The desk is not set up: run `make agent` once. It starts Langflow, builds the flow and makes the key."
        with self._lock:
            checked, found = self._health
            if time.monotonic() - checked < 15:
                return found
        try:
            with self._client(2.0) as client:
                client.get("/health").raise_for_status()
            found = None
        except httpx.HTTPError:
            found = "Langflow is not running. Start it with `make agent`."
        with self._lock:
            self._health = (time.monotonic(), found)
        return found

    def flow_id(self) -> str:
        """Langflow's background mode takes a flow's id, not its endpoint name: look it up once."""
        if self._flow_id is None:
            try:
                with self._client(10.0) as client:
                    response = client.get("/api/v1/flows/", params={"get_all": "true", "header_flows": "true"})
            except httpx.HTTPError as error:
                raise DeskError(503, f"Langflow could not be reached at {self.settings.url} ({type(error).__name__}). Start it with `make agent`.") from error
            if response.status_code in (401, 403):
                raise DeskError(503, "Langflow refused the API key. Run `make agent` again: it makes a new key.")
            if response.status_code != 200:
                raise DeskError(502, f"Langflow answered HTTP {response.status_code} when asked for its flows.")
            found = next((item["id"] for item in response.json() if item.get("endpoint_name") == self.settings.flow), None)
            if found is None:
                raise DeskError(503, f"Langflow has no flow named {self.settings.flow!r}. Run `make agent`: it builds the flow.")
            self._flow_id = found
        return self._flow_id

    def ask(self, prompt: str, session_id: str) -> str:
        """Submit one question; the id of the job that will answer it."""
        if not self.settings.api_key:
            raise DeskError(503, self.problem() or "The desk is not set up.")
        body = {"flow_id": self.flow_id(), "input_value": prompt, "session_id": session_id, "mode": "background"}
        try:
            with self._client(20.0) as client:
                response = client.post("/api/v2/workflows", json=body)
        except httpx.HTTPError as error:
            raise DeskError(503, f"Langflow could not be reached at {self.settings.url} ({type(error).__name__}).") from error
        if response.status_code == 404:  # the flow was rebuilt under a new id
            self._flow_id = None
            raise DeskError(503, "The flow was rebuilt. Send the question again.")
        if response.status_code not in (200, 201, 202):
            raise DeskError(502, f"Langflow did not take the question (HTTP {response.status_code}): {_first_text(_json(response)) or response.text[:200]}")
        job_id = (response.json() or {}).get("job_id")
        if not job_id:
            raise DeskError(502, "Langflow took the question and named no job.")
        return str(job_id)

    def job(self, job_id: str) -> dict[str, Any]:
        try:
            with self._client(15.0) as client:
                response = client.get("/api/v2/workflows", params={"job_id": job_id})
        except httpx.HTTPError as error:
            raise DeskError(503, f"Langflow could not be reached at {self.settings.url} ({type(error).__name__}).") from error
        body = _json(response)
        job = read_job(response.status_code, body)
        if job["status"] == "completed" and isinstance(body, dict) and body.get("session_id"):
            job.update(self._trace(str(body["session_id"])))
        return job

    def _trace(self, session_id: str) -> dict[str, Any]:
        """Which tools the agent called for its newest answer in a session, and the tokens it used.

        The job itself carries only the answer; the calls are in Langflow's message log. A log
        that cannot be read leaves the answer as it is.
        """
        try:
            with self._client(10.0) as client:
                response = client.get("/api/v1/monitor/messages", params={"session_id": session_id, "sender": "Machine", "order": "DESC"})
            messages = response.json() if response.status_code == 200 else []
        except (httpx.HTTPError, ValueError):
            return {}
        if not isinstance(messages, list) or not messages or not isinstance(messages[0], dict):
            return {}
        properties = messages[0].get("properties") or {}
        usage, source = properties.get("usage") or {}, properties.get("source") or {}
        return {"steps": _tool_steps(messages[0].get("content_blocks")), "tokens": usage.get("total_tokens"), "model": source.get("source")}


def _json(response: httpx.Response) -> Any:
    try:
        return response.json()
    except ValueError:
        return response.text
