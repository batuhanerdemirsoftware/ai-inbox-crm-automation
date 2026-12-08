"""Calls from the ops API into n8n: resume a waiting execution, or trigger a webhook.

Only URLs under the configured internal n8n address are ever called, so a forged
`resume_url` cannot turn this service into a request proxy (SSRF).
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import Any

import httpx

from inboxcrm.logging import get_logger

log = get_logger(__name__)
TOKEN_HEADER = "X-Webhook-Token"  # noqa: S105 - a header name, not a secret


class N8nError(Exception):
    """n8n could not be reached or refused the call."""


class AlreadyResumedError(N8nError):
    """The waiting execution is gone: an earlier attempt of this call already resumed it."""


class N8nClient:
    """Small client with retries for the two kinds of calls the ops API makes."""

    def __init__(
        self,
        base_url: str,
        token: str,
        client: httpx.Client | None = None,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._token = token
        self._client = client or httpx.Client(timeout=5.0)
        self._sleep = sleep

    def is_resume_url(self, url: str) -> bool:
        """Accept only n8n's own wait-resume endpoint on the internal address."""
        prefix = f"{self.base_url}/webhook-waiting/"
        return url.startswith(prefix) and ".." not in url and "@" not in url

    def _post(self, url: str, payload: dict[str, Any], attempts: int = 3) -> None:
        sent = False  # an attempt may have reached n8n even though we saw no response
        for attempt in range(1, attempts + 1):
            try:
                response = self._client.post(url, json=payload, headers={TOKEN_HEADER: self._token})
            except httpx.HTTPError as exc:
                log.warning("n8n.transport_error", attempt=attempt, error=type(exc).__name__)
                sent = sent or not isinstance(exc, httpx.ConnectError)
            else:
                if response.status_code < 300:
                    return
                log.warning("n8n.http_error", attempt=attempt, status=response.status_code)
                if sent and response.status_code in (404, 409) and "/webhook-waiting/" in url:
                    raise AlreadyResumedError(f"n8n call failed: {url.split('?')[0]}")
                if response.status_code < 500 and response.status_code != 429:
                    break
            if attempt < attempts:
                self._sleep(0.3 * 2 ** (attempt - 1))
        raise N8nError(f"n8n call failed: {url.split('?')[0]}")

    def resume(self, resume_url: str, payload: dict[str, Any]) -> None:
        """Resume an execution parked in a Wait node."""
        if not self.is_resume_url(resume_url):
            raise N8nError("refusing to call a resume URL outside n8n")
        self._post(resume_url, payload)

    def webhook(self, path: str, payload: dict[str, Any]) -> None:
        """Trigger a production webhook of a published workflow."""
        if not path.replace("-", "").isalnum():
            raise N8nError("invalid webhook path")
        self._post(f"{self.base_url}/webhook/{path}", payload)
