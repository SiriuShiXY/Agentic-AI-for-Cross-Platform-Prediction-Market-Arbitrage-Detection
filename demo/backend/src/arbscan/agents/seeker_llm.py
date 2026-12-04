"""How the Seeker's questions reach a model, and where the answers are kept.

Every answer is stored under the key of the request that produced it (a hash of the prompt), so a
run can be repeated without asking again, and what the model said can be read next to what the
program made of it.

    Recorded     answers on disk, nothing else. A request without an answer is written to
                 ``requests/`` and left for whoever answers it - a batch job, a person, another
                 model. This is also what a run falls back to when no key is configured.
    OpenAIChat   the Chat Completions API, in JSON mode, with ``OPENAI_API_KEY``. Each answer is
                 stored as it arrives, so it is a ``Recorded`` store that fills itself.
    LangflowFlow the flow ``seeker-reader`` in the project's Langflow (Chat Input -> Language
                 Model -> Chat Output, built by ``demo/langflow/setup.py``). The model and its key are
                 Langflow's: whatever is entered under Model Providers there. This module only
                 holds Langflow's own API key, which ``make agent`` creates.

Which one a run gets (``transport_from_env``): ``OPENAI_API_KEY`` when it is set, else Langflow
when it is set up and running, else the recorded answers alone. ``SEEKER_LLM`` forces one of
``openai``, ``langflow`` or ``off``.

The Verifier's reviewing model (``arbscan.agents.llm``) talks to Anthropic's API instead; the two
are separate on purpose, since the Seeker's reading task is evaluated against a past project that
used OpenAI's models.

Keys are read from the environment, or from the project's ``.env`` when the process was not
started through docker compose. None is written anywhere by this module.
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Protocol

import httpx

from arbscan.agents.seeker_prompt import Request, read_json

OPENAI_URL = "https://api.openai.com/v1/chat/completions"
DEFAULT_MODEL = "gpt-4.1"  # the model the past project reports its best accuracy with
_RETRY = {408, 409, 429, 500, 502, 503, 504}
READER_FLOW, READER_NODE = "seeker-reader", "Model-reader"  # the flow's endpoint name and its model node, as demo/langflow/setup.py builds them
_KEY_WORDS = ("api key", "api_key", "apikey", "authentication", "unauthorized", "401", "credential")


class Transport(Protocol):
    label: str

    def ask(self, request: Request) -> Any | None:
        """The parsed JSON answer, or None when there is none (yet)."""


class Recorded:
    """Answers kept as files: ``responses/<key>.json``. Unanswered requests wait in ``requests/``.

    With ``leave_requests`` off it only reads: a question without an answer stays unanswered and
    no file is written for it - for a run that has nothing to send the questions to.
    """

    def __init__(self, folder: Path, label: str = "recorded", *, leave_requests: bool = True) -> None:
        self.folder, self._label, self.leave_requests = folder, label, leave_requests
        self.models: set[str] = set()  # the models named beside the answers that were read
        (folder / "requests").mkdir(parents=True, exist_ok=True)
        (folder / "responses").mkdir(parents=True, exist_ok=True)

    @property
    def label(self) -> str:
        """Who answered, as far as the store knows: the one model its answers name, when there is exactly one."""
        return f"{self._label}:{next(iter(self.models))}" if len(self.models) == 1 else self._label

    def answer_path(self, request: Request) -> Path:
        return self.folder / "responses" / f"{request.key}.json"

    def stored(self, request: Request) -> Any | None:
        path = self.answer_path(request)
        if not path.exists():
            return None
        try:
            return read_json(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, ValueError):
            return None  # an answer that is not JSON counts as no answer; the file stays for inspection

    def store(self, request: Request, answer: Any, meta: dict[str, Any] | None = None) -> None:
        self.answer_path(request).write_text(json.dumps(answer, ensure_ascii=False, indent=1), encoding="utf-8")
        if meta:
            (self.folder / "responses" / f"{request.key}.meta.json").write_text(json.dumps(meta, indent=1), encoding="utf-8")

    def ask(self, request: Request) -> Any | None:
        answer = self.stored(request)
        if answer is not None:
            try:
                model = json.loads((self.folder / "responses" / f"{request.key}.meta.json").read_text(encoding="utf-8")).get("model")
            except (OSError, ValueError, AttributeError):
                model = None
            if model:
                self.models.add(str(model))
        elif self.leave_requests:
            system = self.folder / f"system_{request.kind}.md"
            if not system.exists():
                system.write_text(request.system, encoding="utf-8")
            (self.folder / "requests" / f"{request.key}.json").write_text(
                json.dumps({"key": request.key, "kind": request.kind, "instructions": system.name, "answer_to": f"responses/{request.key}.json", "task": request.user}, ensure_ascii=False, indent=1),
                encoding="utf-8",
            )
        return answer


class OpenAIChat:
    """Chat Completions in JSON mode. Answers are stored in ``store`` and read back from it first."""

    def __init__(self, *, api_key: str, model: str = DEFAULT_MODEL, store: Recorded, client: httpx.Client | None = None, attempts: int = 5) -> None:
        self.model, self.store, self.attempts = model, store, attempts
        self.label = f"openai:{model}"
        self._client = client or httpx.Client(timeout=180.0, headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"})
        self.usage = {"requests": 0, "prompt_tokens": 0, "completion_tokens": 0, "from_store": 0}
        self.served_as: set[str] = set()

    def ask(self, request: Request) -> Any | None:
        stored = self.store.stored(request)
        if stored is not None:
            self.usage["from_store"] += 1
            return stored
        body: dict[str, Any] = {
            "model": self.model,
            "messages": [{"role": "system", "content": request.system}, {"role": "user", "content": request.user}],
            "response_format": {"type": "json_object"},
        }
        error: Exception | None = None
        for attempt in range(1, self.attempts + 1):
            try:
                response = self._client.post(OPENAI_URL, json=body)
            except httpx.TransportError as exc:
                error = exc
            else:
                if response.status_code == 200:
                    payload = response.json()
                    usage = payload.get("usage") or {}
                    self.usage["requests"] += 1
                    self.usage["prompt_tokens"] += usage.get("prompt_tokens") or 0
                    self.usage["completion_tokens"] += usage.get("completion_tokens") or 0
                    self.served_as.add(str(payload.get("model")))
                    try:
                        answer = read_json(payload["choices"][0]["message"]["content"] or "")
                    except (KeyError, IndexError, ValueError) as exc:
                        error = exc  # not JSON: ask again
                    else:
                        self.store.store(request, answer, {"model": payload.get("model"), "usage": usage, "asked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
                        return answer
                elif response.status_code in _RETRY:
                    error = RuntimeError(f"HTTP {response.status_code}")
                else:
                    # A refusal of the request itself (bad key, unknown model) will not get better by asking again.
                    raise RuntimeError(f"OpenAI answered HTTP {response.status_code}: {response.text[:300]}")
            if attempt < self.attempts:
                time.sleep(min(30.0, 2.0**attempt))
        raise RuntimeError(f"no answer from OpenAI after {self.attempts} attempts: {error}")


class LangflowProblem(RuntimeError):
    """Langflow cannot answer, and asking again will not help: what is wrong, in words a person can act on."""


class LangflowFlow:
    """A flow in Langflow that holds the model. Answers are stored in ``store`` and read back from it first.

    The instructions go in as the model node's system message and the question as the chat
    input, so the model sees the same two messages as over the provider's own API. A question is
    submitted in Langflow's background mode and asked about until it has ended: no request stays
    open for the length of an answer, and an answer has no time limit of its own.
    """

    def __init__(self, *, url: str, api_key: str, store: Recorded, flow: str = READER_FLOW, node: str = READER_NODE, client: httpx.Client | None = None,
                 attempts: int = 3, patience: float = 900.0, pause: float = 1.0) -> None:  # fmt: skip
        self.url, self.flow, self.node, self.store = url.rstrip("/"), flow, node, store
        self.attempts, self.patience, self.pause = attempts, patience, pause
        self.label = f"langflow:{flow}"
        self._client = client or httpx.Client(base_url=self.url, timeout=30.0, headers={"x-api-key": api_key})
        self._flow_id: str | None = None
        self._lock = threading.Lock()
        self.usage = {"requests": 0, "input_tokens": 0, "output_tokens": 0, "total_tokens": 0, "from_store": 0}
        self.served_as: set[str] = set()

    def connect(self) -> None:
        """Find the flow and the model it holds. Raises ``LangflowProblem`` when a run cannot use it."""
        try:
            listed = self._client.get("/api/v1/flows/", params={"get_all": "true", "header_flows": "true"})
        except httpx.HTTPError as error:
            raise LangflowProblem(f"Langflow could not be reached at {self.url} ({type(error).__name__}). Start it with `make agent`.") from error
        if listed.status_code in (401, 403):
            raise LangflowProblem("Langflow refused the API key in LANGFLOW_API_KEY. Run `make agent` again: it makes a new one.")
        if listed.status_code != 200:
            raise LangflowProblem(f"Langflow answered HTTP {listed.status_code} when asked for its flows.")
        found = next((item["id"] for item in listed.json() if item.get("endpoint_name") == self.flow), None)
        if found is None:
            raise LangflowProblem(f"Langflow has no flow named {self.flow!r}. Run `make agent`: it builds the flow.")
        self._flow_id = str(found)
        try:  # which model the flow holds, for the label; the flow answers without this too
            nodes = (self._client.get(f"/api/v1/flows/{found}").json().get("data") or {}).get("nodes") or []
            chosen = next(node["data"]["node"]["template"]["model"]["value"] for node in nodes if node.get("id") == self.node)
            self.label = f"langflow:{chosen[0]['name']}"
        except (httpx.HTTPError, ValueError, KeyError, IndexError, TypeError, StopIteration):
            pass

    def _run(self, request: Request, session: str) -> tuple[str, dict[str, Any]]:
        """One submitted question, waited for: the model's text and what Langflow logged about it."""
        from arbscan.agents.desk import DeskError, read_job  # the reading of a Langflow job is shared with the desk

        if self._flow_id is None:
            with self._lock:
                if self._flow_id is None:
                    self.connect()
        body = {"flow_id": self._flow_id, "input_value": request.user, "session_id": session, "mode": "background", "tweaks": {self.node: {"system_message": request.system}}}
        submitted = self._client.post("/api/v2/workflows", json=body)
        if submitted.status_code == 404:
            self._flow_id = None  # rebuilt under a new id: the next attempt looks it up again
            raise RuntimeError("the flow was rebuilt")
        if submitted.status_code not in (200, 201, 202):
            raise RuntimeError(f"Langflow did not take the question (HTTP {submitted.status_code}): {submitted.text[:200]}")
        job_id = (submitted.json() or {}).get("job_id")
        if not job_id:
            raise RuntimeError("Langflow took the question and named no job")
        deadline = time.monotonic() + self.patience
        while True:
            asked = self._client.get("/api/v2/workflows", params={"job_id": job_id})
            try:
                payload = asked.json()
            except ValueError:
                payload = asked.text
            try:
                job = read_job(asked.status_code, payload)
            except DeskError as error:
                raise RuntimeError(error.message) from error
            if job["status"] == "completed":
                break
            if job["status"] not in ("queued", "in_progress"):
                reason = job["error"] or f"the run ended as {job['status']}"
                if any(word in reason.lower() for word in _KEY_WORDS):
                    raise LangflowProblem(f"Langflow's model refused or has no key: {reason[:300]} Enter the key in Langflow under Settings -> Model Providers.")
                raise RuntimeError(reason[:300])
            if time.monotonic() > deadline:
                raise RuntimeError(f"no answer within {self.patience:.0f}s")
            time.sleep(self.pause)
        logged: dict[str, Any] = {}
        try:  # tokens and the model's name are in Langflow's message log, not in the job
            messages = self._client.get("/api/v1/monitor/messages", params={"session_id": session, "sender": "Machine", "order": "DESC"}).json()
            properties = (messages[0].get("properties") or {}) if isinstance(messages, list) and messages else {}
            logged = {"usage": properties.get("usage") or {}, "model": (properties.get("source") or {}).get("source")}
        except (httpx.HTTPError, ValueError, AttributeError):
            pass
        return job["text"] or "", logged

    def ask(self, request: Request) -> Any | None:
        stored = self.store.stored(request)
        if stored is not None:
            with self._lock:
                self.usage["from_store"] += 1
            return stored
        error: Exception | None = None
        for attempt in range(1, self.attempts + 1):
            try:
                text, logged = self._run(request, f"seeker-{request.key}-{attempt}")
                answer = read_json(text)
            except LangflowProblem:
                raise
            except (httpx.HTTPError, RuntimeError, ValueError) as exc:  # out of reach for a moment, a failed job, or text that is not JSON: ask again
                error = exc
            else:
                usage = logged.get("usage") or {}
                with self._lock:
                    self.usage["requests"] += 1
                    for name in ("input_tokens", "output_tokens", "total_tokens"):
                        self.usage[name] += usage.get(name) or 0
                    if logged.get("model"):
                        self.served_as.add(str(logged["model"]))
                self.store.store(request, answer, {"via": f"langflow flow {self.flow}", "model": logged.get("model"), "usage": usage, "asked_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())})
                return answer
            if attempt < self.attempts:
                time.sleep(min(20.0, 2.0**attempt))
        raise RuntimeError(f"no usable answer from Langflow after {self.attempts} attempts: {error}")


def ask_all(transport: Transport, requests: Sequence[Request], *, workers: int = 6) -> list[Any | None]:
    """Every request's answer, in order. Asked a few at a time; a failed request gives None and the reason is printed."""

    def one(request: Request) -> Any | None:
        try:
            return transport.ask(request)
        except Exception as error:  # noqa: BLE001 - one failed question must not lose the others
            print(f"  request {request.key} ({request.kind}) failed: {error}", flush=True)
            return None

    if workers <= 1 or isinstance(transport, Recorded):
        return [one(request) for request in requests]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(one, requests))


def _from_dotenv(name: str) -> str | None:
    """A value from the project's ``.env``, for runs started outside docker compose."""
    here = Path(__file__).resolve()
    for folder in here.parents:
        candidate = folder / ".env"
        if candidate.exists() and (folder / "docker-compose.yml").exists():
            for line in candidate.read_text(encoding="utf-8").splitlines():
                if line.startswith(f"{name}="):
                    return line.split("=", 1)[1].strip() or None
            return None
    return None


def _langflow_url() -> str:
    """Where Langflow is: named by docker compose inside the stack, on its published port from the host."""
    return (os.environ.get("LANGFLOW_URL") or f"http://127.0.0.1:{os.environ.get('LANGFLOW_PORT') or _from_dotenv('LANGFLOW_PORT') or '7862'}").rstrip("/")


def transport_from_env(store_folder: Path) -> tuple[Transport, str | None]:
    """The configured transport, and a note when it is only the store of recorded answers."""
    store = Recorded(store_folder)
    wanted = os.environ.get("SEEKER_LLM", "auto").strip().lower()
    if wanted == "off":
        return store, "Switched off (SEEKER_LLM=off): only answers already recorded are used."
    key = os.environ.get("OPENAI_API_KEY") or _from_dotenv("OPENAI_API_KEY")
    if key and wanted in ("auto", "openai"):
        return OpenAIChat(api_key=key, model=os.environ.get("SEEKER_MODEL") or _from_dotenv("SEEKER_MODEL") or DEFAULT_MODEL, store=store), None
    langflow_key = os.environ.get("LANGFLOW_API_KEY") or _from_dotenv("LANGFLOW_API_KEY")
    if langflow_key and wanted in ("auto", "langflow"):
        flow = LangflowFlow(url=_langflow_url(), api_key=langflow_key, store=store, flow=os.environ.get("SEEKER_READER_FLOW") or READER_FLOW)
        try:
            flow.connect()
        except LangflowProblem as problem:
            return store, f"{problem} Only answers already recorded are used, and open questions wait in requests/."
        return flow, None
    return store, (
        "No model is configured: neither OPENAI_API_KEY nor the project's Langflow (`make agent`, then the key under Model Providers there). "
        "Only answers already recorded are used, and open questions wait in requests/."
    )
