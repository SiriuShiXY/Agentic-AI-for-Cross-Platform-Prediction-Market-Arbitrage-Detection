"""Thin HTTP client: throttling, retry with exponential backoff, cursor pagination."""
import random
import time

import requests

from .config import Config


class KalshiClient:
    def __init__(self, config: Config | None = None):
        self.cfg = config or Config()
        self.session = requests.Session()
        self.stats = {"requests": 0, "retries": 0, "rate_limited": 0, "server_errors": 0, "network_errors": 0}
        self._last = 0.0

    def _throttle(self):
        wait = self.cfg.request_interval_s - (time.monotonic() - self._last)
        if wait > 0:
            time.sleep(wait)
        self._last = time.monotonic()

    @staticmethod
    def _backoff(attempt):
        # Kalshi sends no Retry-After header on 429, so back off exponentially with jitter.
        time.sleep(min(2 ** attempt, 30) + random.random())

    def get(self, path, params=None):
        for attempt in range(self.cfg.max_retries + 1):
            self._throttle()
            try:
                r = self.session.get(self.cfg.base_url + path, params=params, timeout=self.cfg.request_timeout_s)
            except (requests.ConnectionError, requests.Timeout):
                self.stats["network_errors"] += 1
                self.stats["retries"] += 1
                self._backoff(attempt)
                continue
            self.stats["requests"] += 1
            if r.status_code == 429 or r.status_code >= 500:
                self.stats["rate_limited" if r.status_code == 429 else "server_errors"] += 1
                self.stats["retries"] += 1
                self._backoff(attempt)
                continue
            r.raise_for_status()
            return r.json()
        raise RuntimeError(f"giving up after {self.cfg.max_retries} retries: {path}")

    def paginate(self, path, key, params=None):
        """Yield items under `key` from every page until the cursor comes back empty."""
        params = dict(params or {})
        while True:
            data = self.get(path, params)
            yield from data.get(key) or []
            cursor = data.get("cursor")
            if not cursor:
                return
            params["cursor"] = cursor
