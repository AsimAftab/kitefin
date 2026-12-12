from __future__ import annotations

import json
import time
from typing import Any, Iterator

import httpx

from kitefin.exceptions import KitefinError, RateLimitError, RunNotFoundError
from kitefin.models import (
    BatchCancelResponse,
    BatchRunsLookupResponse,
    BrowserSessionProfile,
    CancelRunResponse,
    RunListResponse,
    RunRecord,
    RunRequest,
    RunStatus,
    StreamEvent,
    VaultCredentialSummary,
)


class KitefinClient:
    """HTTP/SSE client for talking to a self-hosted Kitefin REST server."""

    def __init__(
        self,
        base_url: str,
        *,
        api_key: str | None = None,
        timeout_seconds: float = 180.0,
        poll_interval_seconds: float = 3.0,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.timeout_seconds = timeout_seconds
        self.poll_interval_seconds = poll_interval_seconds
        self._transport = transport

    def run(self, request: RunRequest | dict[str, Any]) -> RunRecord:
        payload = request.model_dump(mode="json", exclude_none=True) if isinstance(request, RunRequest) else request
        with self._client() as client:
            response = client.post("/v1/automation/run", json=payload)
            self._raise_for_status(response)
            return RunRecord.model_validate(response.json())

    def start_run(self, request: RunRequest | dict[str, Any]) -> str:
        payload = request.model_dump(mode="json", exclude_none=True) if isinstance(request, RunRequest) else request
        with self._client() as client:
            response = client.post("/v1/automation/run-async", json=payload)
            self._raise_for_status(response)
            data = response.json()
            run_id = data.get("run_id")
            if not run_id:
                raise KitefinError("Kitefin server did not return a run_id")
            return str(run_id)

    def start_batch_runs(
        self,
        runs: list[dict[str, Any]],
        *,
        output_schema: dict[str, Any] | None = None,
        profile_id: str | None = None,
    ) -> list[str]:
        if not runs:
            return []
        if len(runs) > 100:
            raise ValueError("Batch start supports at most 100 runs per request")
        body: dict[str, Any] = {"runs": runs}
        if output_schema is not None:
            body["output_schema"] = output_schema
        if profile_id is not None:
            body["profile_id"] = profile_id

        with self._client() as client:
            response = client.post("/v1/automation/run-batch", json=body)
            self._raise_for_status(response)
            data = response.json()
            run_ids = data.get("run_ids")
            if not isinstance(run_ids, list) or not run_ids:
                raise KitefinError(str(data.get("error") or "Kitefin batch start did not return run_ids"))
            return [str(run_id) for run_id in run_ids]

    def stream_run(self, request: RunRequest | dict[str, Any]) -> Iterator[StreamEvent]:
        payload = request.model_dump(mode="json", exclude_none=True) if isinstance(request, RunRequest) else request
        with self._client() as client:
            with client.stream("POST", "/v1/automation/run-sse", json=payload) as response:
                self._raise_for_status(response)
                for line in response.iter_lines():
                    if not line or not line.startswith("data: "):
                        continue
                    yield StreamEvent.model_validate(json.loads(line[6:]))

    def get_run(self, run_id: str, *, screenshots: str = "url", html: str = "url") -> RunRecord:
        with self._client() as client:
            response = client.get(
                f"/v1/runs/{run_id}",
                params={"screenshots": screenshots, "html": html},
            )
            if response.status_code == 404:
                raise RunNotFoundError(run_id)
            self._raise_for_status(response)
            return RunRecord.model_validate(response.json())

    def get_runs(self, run_ids: list[str]) -> BatchRunsLookupResponse:
        if not run_ids:
            return BatchRunsLookupResponse(data=[], not_found=[])
        if len(run_ids) > 100:
            raise ValueError("Batch run lookup supports at most 100 run_ids per request")
        with self._client() as client:
            response = client.post("/v1/runs/batch", json={"run_ids": run_ids})
            self._raise_for_status(response)
            return BatchRunsLookupResponse.model_validate(response.json())

    def list_runs(
        self,
        *,
        status: str | None = None,
        goal: str | None = None,
        limit: int = 20,
        cursor: str | None = None,
    ) -> RunListResponse:
        params: dict[str, Any] = {"limit": limit}
        if status:
            params["status"] = status
        if goal:
            params["goal"] = goal
        if cursor:
            params["cursor"] = cursor
        with self._client() as client:
            response = client.get("/v1/runs", params=params)
            self._raise_for_status(response)
            return RunListResponse.model_validate(response.json())

    def cancel_run(self, run_id: str) -> CancelRunResponse:
        with self._client() as client:
            response = client.post(f"/v1/runs/{run_id}/cancel")
            if response.status_code == 404:
                raise RunNotFoundError(run_id)
            self._raise_for_status(response)
            return CancelRunResponse.model_validate(response.json())

    def cancel_runs(self, run_ids: list[str]) -> BatchCancelResponse:
        with self._client() as client:
            response = client.post("/v1/runs/batch/cancel", json={"run_ids": run_ids})
            self._raise_for_status(response)
            return BatchCancelResponse.model_validate(response.json())

    def create_profile(self, name: str, description: str | None = None) -> BrowserSessionProfile:
        with self._client() as client:
            response = client.post("/v1/profiles", json={"name": name, "description": description})
            self._raise_for_status(response)
            return BrowserSessionProfile.model_validate(response.json())

    def list_profiles(self) -> list[BrowserSessionProfile]:
        with self._client() as client:
            response = client.get("/v1/profiles")
            self._raise_for_status(response)
            return [BrowserSessionProfile.model_validate(item) for item in response.json()]

    def list_vault_items(self) -> list[VaultCredentialSummary]:
        with self._client() as client:
            response = client.get("/v1/vault/items")
            self._raise_for_status(response)
            return [VaultCredentialSummary.model_validate(item) for item in response.json()]

    def wait_for_runs(
        self,
        run_ids: list[str],
        *,
        timeout_seconds: float | None = None,
        poll_interval_seconds: float | None = None,
        return_on_first_terminal: bool = True,
    ) -> tuple[dict[str, RunRecord], set[str]]:
        timeout = timeout_seconds if timeout_seconds is not None else self.timeout_seconds
        poll_interval = poll_interval_seconds if poll_interval_seconds is not None else self.poll_interval_seconds
        pending = {run_id: None for run_id in run_ids}
        completed: dict[str, RunRecord] = {}
        deadline = time.monotonic() + timeout

        while pending and time.monotonic() < deadline:
            try:
                lookup = self.get_runs(list(pending))
            except httpx.TimeoutException:
                time.sleep(poll_interval)
                continue

            for record in lookup.data:
                if record.status.is_terminal:
                    completed[record.run_id] = record
                    pending.pop(record.run_id, None)
            for missing_id in lookup.not_found:
                completed[missing_id] = RunRecord(
                    run_id=missing_id,
                    status=RunStatus.NOT_FOUND,
                    url="https://unknown.invalid",
                    goal="",
                )
                pending.pop(missing_id, None)

            if completed and return_on_first_terminal:
                break
            if pending:
                time.sleep(poll_interval)

        return completed, set(pending)

    def _client(self) -> httpx.Client:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["X-API-Key"] = self.api_key
        kwargs: dict[str, Any] = {
            "base_url": self.base_url,
            "timeout": self.timeout_seconds,
            "headers": headers,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.Client(**kwargs)

    def _raise_for_status(self, response: httpx.Response) -> None:
        if response.status_code == 429:
            retry_after = self._coerce_retry_after(response.headers.get("Retry-After"))
            raise RateLimitError(retry_after=retry_after)
        response.raise_for_status()

    def _coerce_retry_after(self, value: str | None) -> int | None:
        if not value:
            return None
        try:
            parsed = int(value.strip())
            return parsed if parsed >= 0 else None
        except ValueError:
            return None
