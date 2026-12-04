"""A small JSON-over-HTTP client with bounded retries, shared by the venue adapters."""

from __future__ import annotations

import time
from typing import Any

import httpx

USER_AGENT = "arbscan/0.2 (read-only market data)"
_RETRYABLE_STATUS = {429, 500, 502, 503, 504}


class VenueError(RuntimeError):
    """A venue could not be read, after retries."""


class JsonHttp:
    """GET/POST JSON with a timeout and a bounded number of retries.

    A round has a time budget, so retries are few and short: transient failures (timeouts,
    connection errors, 429 and 5xx) are retried with a growing pause, everything else fails at once.
    """

    def __init__(self, *, timeout: float = 10.0, attempts: int = 3, backoff: float = 0.5, client: httpx.Client | None = None) -> None:
        self._client = client or httpx.Client(timeout=timeout, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
        self._attempts = attempts
        self._backoff = backoff

    def get(self, url: str, params: Any = None) -> Any:
        return self._request("GET", url, params=params)

    def post(self, url: str, body: Any) -> Any:
        return self._request("POST", url, json=body)

    def get_bytes(self, url: str) -> bytes | None:
        """A file as bytes, or None when it does not exist (HTTP 404). Redirects are followed."""
        return self._request("GET", url, raw=True, follow_redirects=True)

    def fetch(self, url: str) -> tuple[int, str, bytes]:
        """A page as the server answers it: ``(status, content type, body)``. Redirects are followed.

        For documents rather than API calls: a refusal (403, 404, 429 ...) is an answer the caller
        wants to see, so it is returned, not raised and not retried. Only network trouble is.
        """
        error: Exception | None = None
        for attempt in range(1, self._attempts + 1):
            try:
                response = self._client.request("GET", url, follow_redirects=True, headers={"Accept": "*/*"})
                return response.status_code, response.headers.get("content-type", ""), response.content
            except httpx.TransportError as exc:
                error = exc
            if attempt < self._attempts:
                time.sleep(self._backoff * attempt)
        raise VenueError(f"GET {url} failed after {self._attempts} attempts: {error}")

    def close(self) -> None:
        self._client.close()

    def _request(self, method: str, url: str, *, raw: bool = False, **kwargs: Any) -> Any:
        error: Exception | None = None
        for attempt in range(1, self._attempts + 1):
            try:
                response = self._client.request(method, url, **kwargs)
                if response.status_code in _RETRYABLE_STATUS:
                    error = VenueError(f"{method} {url} -> HTTP {response.status_code}")
                elif raw and response.status_code == 404:
                    return None
                else:
                    response.raise_for_status()
                    return response.content if raw else response.json()
            except httpx.HTTPStatusError as exc:
                raise VenueError(f"{method} {url} -> HTTP {exc.response.status_code}") from exc
            except (httpx.TransportError, ValueError) as exc:  # network trouble, or a body that is not JSON
                error = exc
            if attempt < self._attempts:
                time.sleep(self._backoff * attempt)
        raise VenueError(f"{method} {url} failed after {self._attempts} attempts: {error}")
