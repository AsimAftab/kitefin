from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from typing import Any

import httpx

logger = logging.getLogger(__name__)


async def dispatch_webhook(
    url: str,
    event_type: str,
    payload: dict[str, Any],
    *,
    signing_secret: str | None = None,
    max_attempts: int = 3,
    timeout_seconds: float = 10.0,
    transport: httpx.AsyncBaseTransport | None = None,
) -> bool:
    """Deliver a run lifecycle webhook with exponential backoff and optional HMAC-SHA256 signature."""
    body = json.dumps({"event": event_type, "data": payload}, ensure_ascii=False).encode("utf-8")
    headers = {
        "Content-Type": "application/json",
        "X-Kitefin-Event": event_type,
    }
    if signing_secret:
        digest = hmac.new(signing_secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        headers["X-Kitefin-Signature"] = f"sha256={digest}"

    client_kwargs: dict[str, Any] = {"timeout": timeout_seconds}
    if transport is not None:
        client_kwargs["transport"] = transport

    async with httpx.AsyncClient(**client_kwargs) as client:
        for attempt in range(1, max_attempts + 1):
            try:
                response = await client.post(url, content=body, headers=headers)
                if 200 <= response.status_code < 300:
                    return True
                logger.warning(
                    "Webhook %s returned HTTP %s on attempt %s/%s",
                    url,
                    response.status_code,
                    attempt,
                    max_attempts,
                )
            except httpx.HTTPError as exc:
                logger.warning("Webhook %s failed on attempt %s/%s: %s", url, attempt, max_attempts, exc)
            if attempt < max_attempts:
                await asyncio.sleep(0.5 * (2 ** (attempt - 1)))
    return False
