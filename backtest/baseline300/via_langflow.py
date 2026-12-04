"""The experiments' way to ask the Seeker flow in Langflow instead of the model's API directly.

    python backtest/baseline300/agent.py --past-repo ../past --rules out/rules.sqlite --out out/agent-langflow \\
        --langflow http://127.0.0.1:7862 --scanner-api http://127.0.0.1:8000 --runs 1

The flow ``seeker-agent`` (built by ``make agent``) holds the Seeker's prompt and its one tool,
check_sets, which the scanner's API runs. The data source is an input of the flow, so an
experiment gives it the benchmark's items itself:

  1. it opens an experiment run in the scanner (``POST /api/seeker-agent/runs``) once;
  2. for each conversation it adds the item - the benchmark market, its candidates and the rules
     the model is shown - under a fresh key (``POST .../runs/<run>/items``);
  3. it asks the flow (Langflow's ``/api/v2/workflows``), sending the item as the message and, as
     tweaks, the prompt variant of this run (titles or rules, relations mode or not) and the run;
  4. it reads back every check_sets call the tool kept (``GET .../items/<key>``) and builds the
     same row ``agent.converse`` builds, so scoring, caching and replay are unchanged.

What differs from the direct path: Langflow's agent loop is LangChain's. The first request is not
forced to call the tool and is not nudged; the limit of three calls is kept by the tool itself.
Token counts are what Langflow logs, when it logs them. Results through this path are a new run,
not a reproduction of the direct path's numbers. The Langflow key is read from LANGFLOW_API_KEY
(``make agent`` writes it to .env); the model's key stays in Langflow.
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from uuid import uuid4

from arbscan.agents.rules_seeker import prompt
from arbscan.agents.rules_seeker.run import Agent


class Provider:
    """Stands where ``llm.Provider`` stands. ``agent.converse`` hands it the whole conversation."""

    def __init__(self, langflow: str, scanner_api: str, name: str, *, rules: bool, rel: bool, source: dict | None = None) -> None:
        self.base = langflow.rstrip('/')
        self.api = scanner_api.rstrip('/')
        self.name, self.rules, self.rel, self.source = name, rules, rel, source or {}
        self.agent = Agent(self.base, os.environ.get('LANGFLOW_API_KEY', ''))
        self.agent.connect()
        self.model = f'langflow:{self.agent.model}' if self.agent.model else 'langflow'
        self.temperature = None
        self.calls = 0                         # flow runs asked
        self.last: dict = {}
        self._run: str | None = None
        self._lock = threading.Lock()

    def _post(self, path: str, body: dict) -> dict:
        request = urllib.request.Request(self.api + path, data=json.dumps(body).encode(), headers={'content-type': 'application/json'}, method='POST')
        try:
            with urllib.request.urlopen(request, timeout=60) as response:
                return json.loads(response.read())
        except urllib.error.HTTPError as error:
            raise RuntimeError(f'provider: the scanner API answered HTTP {error.code} on {path}: {error.read()[:200]!r}') from error

    def _get(self, path: str) -> dict:
        with urllib.request.urlopen(self.api + path, timeout=60) as response:
            return json.loads(response.read())

    def run_id(self) -> str:
        with self._lock:
            if self._run is None:
                made = self._post('/api/seeker-agent/runs', {'name': self.name, 'source': self.source, 'rules': self.rules, 'rel': self.rel, 'model': self.agent.model})
                self._run = made['run_id']
            return self._run

    def finish(self, headline: str) -> None:
        if self._run is not None:
            self._post(f'/api/seeker-agent/runs/{self._run}/finish', {'headline': headline})

    def converse(self, item: dict, record: dict, texts: dict | None, rel: bool) -> dict:
        """One conversation through the flow. Returns the calls the tool kept, the flow's last words and its status."""
        run = self.run_id()
        key = f"{item['ticker']}#{uuid4().hex[:8]}"
        self._post(f'/api/seeker-agent/runs/{run}/items',
                   {'key': key, 'bench': item, 'texts': None if texts is None else {str(k): v for k, v in texts.items()}, 'rel': rel})
        system, tools = prompt.variant(texts is not None, rel)
        answered = self.agent.ask(json.dumps({'key': key, **record}, ensure_ascii=False), f'{run}:{key}',
                                  run_id=run, system_prompt=prompt.for_langflow(system, tools))
        with self._lock:
            self.calls += 1
        usage = answered.get('usage') or {}
        self.last = {'model': self.model, 'prompt_tokens': usage.get('input_tokens') or usage.get('prompt_tokens'),
                     'completion_tokens': usage.get('output_tokens') or usage.get('completion_tokens')}
        if answered.get('status') != 'completed':
            raise RuntimeError(f"provider: the flow did not complete ({answered.get('status')}: {answered.get('error')})")
        kept = self._get(f'/api/seeker-agent/runs/{run}/items/{key}')
        return {'key': key, 'run': run, 'calls': kept['calls'], 'text': answered.get('text') or ''}
