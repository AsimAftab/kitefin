from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime
import logging
from pathlib import Path
import threading
import time
from typing import Any, AsyncIterator, Callable
import uuid

import httpx

from kitefin.agent import KitefinExecutor
from kitefin.exceptions import RateLimitError, RunNotFoundError
from kitefin.llm import LLMBackend
from kitefin.models import (
    BatchCancelResponse,
    BatchRunRequest,
    BatchRunsLookupResponse,
    CancelRunResponse,
    RunListResponse,
    RunRecord,
    RunRequest,
    RunStatus,
    StreamEvent,
    utc_now,
)
from kitefin.politeness import DomainPolitenessManager, PolitenessConfig
from kitefin.profiles import ProfileStore
from kitefin.schema_validator import validate_output_schema
from kitefin.security import SecurityConfig
from kitefin.store import RunStore
from kitefin.vault import CredentialVault
from kitefin.webhooks import dispatch_webhook

logger = logging.getLogger(__name__)


class KitefinEngine:
    """Async orchestration engine supporting sync, async, batch, and SSE agent runs."""

    def __init__(
        self,
        *,
        llm: LLMBackend | None = None,
        llm_factory: Callable[[], LLMBackend | None] | None = None,
        storage_dir: str | Path | None = None,
        security_config: SecurityConfig | None = None,
        politeness_config: PolitenessConfig | None = None,
        max_concurrency: int = 4,
        max_runs_per_minute: int = 120,
        use_browser: bool = True,
        headless: bool = True,
        navigation_timeout_ms: int = 30_000,
        executable_path: str | None = None,
        heartbeat_interval_seconds: float = 15.0,
        public_base_url: str | None = None,
        webhook_signing_secret: str | None = None,
        webhook_transport: httpx.AsyncBaseTransport | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._llm = llm
        self._llm_factory = llm_factory
        self.store = RunStore(storage_dir=storage_dir)
        self.profiles = ProfileStore(storage_dir=storage_dir)
        self.vault = CredentialVault()
        self.security_config = security_config or SecurityConfig()
        self.politeness = DomainPolitenessManager(politeness_config, http_transport=http_transport)
        self.max_concurrency = max(1, max_concurrency)
        self.max_runs_per_minute = max(1, max_runs_per_minute)
        self.use_browser = use_browser
        self.headless = headless
        self.navigation_timeout_ms = navigation_timeout_ms
        self.executable_path = executable_path
        self.heartbeat_interval_seconds = heartbeat_interval_seconds
        self.public_base_url = public_base_url.rstrip("/") if public_base_url else None
        self.webhook_signing_secret = webhook_signing_secret
        self.webhook_transport = webhook_transport
        self.http_transport = http_transport

        self._semaphore: asyncio.Semaphore | None = None
        self._semaphore_loop: asyncio.AbstractEventLoop | None = None
        self._tasks: dict[str, asyncio.Task[RunRecord]] = {}
        self._cancel_events: dict[str, asyncio.Event] = {}
        self._subscribers: dict[str, list[asyncio.Queue[StreamEvent | None]]] = {}
        self._submission_timestamps: deque[float] = deque()

    def _get_semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        if self._semaphore is None or self._semaphore_loop is not loop:
            self._semaphore = asyncio.Semaphore(self.max_concurrency)
            self._semaphore_loop = loop
        return self._semaphore

    def _resolve_llm(self) -> LLMBackend | None:
        if self._llm_factory is not None:
            return self._llm_factory()
        return self._llm

    def _enforce_rate_limit(self, count: int) -> None:
        now = time.monotonic()
        cutoff = now - 60.0
        while self._submission_timestamps and self._submission_timestamps[0] < cutoff:
            self._submission_timestamps.popleft()
        if len(self._submission_timestamps) + count > self.max_runs_per_minute:
            oldest = self._submission_timestamps[0] if self._submission_timestamps else now
            retry_after = max(1, int(60.0 - (now - oldest)))
            raise RateLimitError(retry_after=retry_after)
        for _ in range(count):
            self._submission_timestamps.append(now)

    def _prepare_run(self, request: RunRequest) -> tuple[RunRecord, asyncio.Event]:
        self.security_config.validate_url(request.url)
        if request.output_schema is not None:
            validate_output_schema(request.output_schema)
        if request.profile_id:
            self.profiles.get_profile(request.profile_id)
        if request.use_vault and request.credential_item_ids:
            for item_id in request.credential_item_ids:
                self.vault.get_item_summary(item_id)

        run_id = f"run_{uuid.uuid4().hex}"
        browser_config = request.proxy_config.model_dump(mode="json") if request.proxy_config else None
        streaming_url = f"{self.public_base_url}/v1/runs/{run_id}/live" if self.public_base_url else None
        record = RunRecord(
            run_id=run_id,
            status=RunStatus.PENDING,
            url=request.url,
            goal=request.goal,
            browser_profile=request.browser_profile,
            output_schema=request.output_schema,
            profile_attached=bool(request.use_profile or request.profile_id),
            profile_id=request.profile_id,
            streaming_url=streaming_url,
            browser_config=browser_config,
            metadata=dict(request.metadata),
        )
        self.store.save(record)
        cancel_event = asyncio.Event()
        self._cancel_events[run_id] = cancel_event
        return record, cancel_event

    async def run(self, request: RunRequest | dict[str, Any]) -> RunRecord:
        """Execute a single agent run synchronously (blocking until terminal state)."""
        parsed = request if isinstance(request, RunRequest) else RunRequest.model_validate(request)
        self._enforce_rate_limit(1)
        record, cancel_event = self._prepare_run(parsed)
        return await self._execute_managed(record, parsed, cancel_event)

    async def run_async(self, request: RunRequest | dict[str, Any]) -> str:
        """Start an agent run in the background and return its run_id immediately."""
        parsed = request if isinstance(request, RunRequest) else RunRequest.model_validate(request)
        self._enforce_rate_limit(1)
        record, cancel_event = self._prepare_run(parsed)
        task = asyncio.create_task(self._execute_managed(record, parsed, cancel_event))
        self._tasks[record.run_id] = task
        return record.run_id

    async def run_batch(self, batch: BatchRunRequest | list[RunRequest | dict[str, Any]]) -> list[str]:
        """Start 1-100 agent runs asynchronously and return their run_ids immediately."""
        if isinstance(batch, BatchRunRequest):
            requests = batch.to_run_requests()
        else:
            if not batch:
                return []
            if len(batch) > 100:
                raise ValueError("Batch start supports at most 100 runs per request")
            requests = [item if isinstance(item, RunRequest) else RunRequest.model_validate(item) for item in batch]

        for req in requests:
            if req.output_schema is not None:
                validate_output_schema(req.output_schema)
            if req.profile_id:
                self.profiles.get_profile(req.profile_id)
            if req.use_vault and req.credential_item_ids:
                for item_id in req.credential_item_ids:
                    self.vault.get_item_summary(item_id)

        self._enforce_rate_limit(len(requests))
        run_ids: list[str] = []
        for req in requests:
            record, cancel_event = self._prepare_run(req)
            task = asyncio.create_task(self._execute_managed(record, req, cancel_event))
            self._tasks[record.run_id] = task
            run_ids.append(record.run_id)
        return run_ids

    async def stream_run(self, request: RunRequest | dict[str, Any]) -> AsyncIterator[StreamEvent]:
        """Start a run and yield live StreamEvents (STARTED, STREAMING_URL, PROGRESS, HEARTBEAT, COMPLETE)."""
        parsed = request if isinstance(request, RunRequest) else RunRequest.model_validate(request)
        self._enforce_rate_limit(1)
        record, cancel_event = self._prepare_run(parsed)
        queue: asyncio.Queue[StreamEvent | None] = asyncio.Queue()
        self._subscribers.setdefault(record.run_id, []).append(queue)

        task = asyncio.create_task(self._execute_managed(record, parsed, cancel_event))
        self._tasks[record.run_id] = task

        try:
            while True:
                try:
                    event = await asyncio.wait_for(queue.get(), timeout=self.heartbeat_interval_seconds)
                except asyncio.TimeoutError:
                    yield StreamEvent(type="HEARTBEAT")
                    continue
                if event is None:
                    break
                yield event
                if event.type == "COMPLETE":
                    break
        finally:
            subs = self._subscribers.get(record.run_id)
            if subs and queue in subs:
                subs.remove(queue)

    def get_run(self, run_id: str) -> RunRecord:
        record = self.store.get(run_id)
        if record is None:
            raise RunNotFoundError(run_id)
        return record

    def get_runs(self, run_ids: list[str]) -> BatchRunsLookupResponse:
        if len(run_ids) > 100:
            raise ValueError("Batch run lookup supports at most 100 run_ids per request")
        found, not_found = self.store.get_many(run_ids)
        return BatchRunsLookupResponse(data=found, not_found=not_found)

    def list_runs(
        self,
        *,
        status: RunStatus | str | None = None,
        goal: str | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        sort_direction: str = "desc",
        cursor: str | None = None,
        limit: int = 20,
    ) -> RunListResponse:
        return self.store.list_runs(
            status=status,
            goal=goal,
            created_after=created_after,
            created_before=created_before,
            sort_direction=sort_direction,
            cursor=cursor,
            limit=limit,
        )

    async def cancel_run(self, run_id: str) -> CancelRunResponse:
        record = self.store.get(run_id)
        if record is None:
            raise RunNotFoundError(run_id)

        if record.status.is_terminal:
            msg = (
                "Run already cancelled"
                if record.status == RunStatus.CANCELLED
                else f"Run already finished with status {record.status.value}"
            )
            return CancelRunResponse(
                run_id=record.run_id,
                status=record.status,
                cancelled_at=record.cancelled_at,
                message=msg,
            )

        cancel_event = self._cancel_events.get(run_id)
        if cancel_event is not None:
            cancel_event.set()

        if record.status == RunStatus.PENDING:
            now = utc_now()
            record.status = RunStatus.CANCELLED
            record.cancelled_at = now
            record.finished_at = now
            self.store.save(record)
            task = self._tasks.get(run_id)
            if task is not None and not task.done():
                task.cancel()
            await self._publish_event(
                run_id,
                StreamEvent(type="COMPLETE", run_id=run_id, status=RunStatus.CANCELLED),
            )
            await self._close_subscribers(run_id)

        return CancelRunResponse(
            run_id=run_id,
            status=RunStatus.CANCELLED,
            cancelled_at=record.cancelled_at or utc_now(),
            message="Cancellation requested",
        )

    async def cancel_runs(self, run_ids: list[str]) -> BatchCancelResponse:
        results: list[CancelRunResponse] = []
        not_found: list[str] = []
        for run_id in run_ids:
            try:
                results.append(await self.cancel_run(run_id))
            except RunNotFoundError:
                not_found.append(run_id)
        return BatchCancelResponse(results=results, not_found=not_found)

    async def wait_for_runs(
        self,
        run_ids: list[str],
        *,
        timeout_seconds: float = 180.0,
        poll_interval_seconds: float = 1.0,
        return_on_first_terminal: bool = True,
    ) -> tuple[dict[str, RunRecord], set[str]]:
        pending = {run_id: None for run_id in run_ids}
        completed: dict[str, RunRecord] = {}
        deadline = time.monotonic() + timeout_seconds

        while pending and time.monotonic() < deadline:
            lookup = self.get_runs(list(pending))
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
                await asyncio.sleep(min(poll_interval_seconds, max(0.05, deadline - time.monotonic())))

        return completed, set(pending)

    def get_step_html(self, run_id: str, step_id: str) -> str | None:
        return self.store.get_step_html(run_id, step_id)

    def get_step_screenshot(self, run_id: str, step_id: str) -> bytes | None:
        return self.store.get_step_screenshot(run_id, step_id)

    def get_latest_screenshot(self, run_id: str) -> bytes | None:
        return self.store.get_latest_screenshot(run_id)

    def get_run_video(self, run_id: str) -> bytes | None:
        return self.store.get_run_video(run_id)

    def prune_old_runs(self, *, max_age_hours: float = 168.0) -> int:
        return self.store.prune_old_runs(max_age_hours=max_age_hours)

    async def shutdown(self) -> None:
        for run_id in list(self._cancel_events):
            self._cancel_events[run_id].set()
        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _execute_managed(
        self,
        record: RunRecord,
        request: RunRequest,
        cancel_event: asyncio.Event,
    ) -> RunRecord:
        async def emit(event: StreamEvent) -> None:
            await self._publish_event(record.run_id, event)

        try:
            async with self._get_semaphore(), self.politeness.get_host_semaphore(request.url):
                if cancel_event.is_set():
                    now = utc_now()
                    record.status = RunStatus.CANCELLED
                    record.cancelled_at = now
                    record.finished_at = now
                    self.store.save(record)
                    await emit(StreamEvent(type="COMPLETE", run_id=record.run_id, status=RunStatus.CANCELLED))
                    return record

                if request.webhook_url:
                    await dispatch_webhook(
                        request.webhook_url,
                        "run.started",
                        record.model_dump(mode="json"),
                        signing_secret=self.webhook_signing_secret,
                        transport=self.webhook_transport,
                    )

                executor = KitefinExecutor(
                    store=self.store,
                    profiles=self.profiles,
                    vault=self.vault,
                    llm=self._resolve_llm(),
                    security_config=self.security_config,
                    politeness=self.politeness,
                    public_base_url=self.public_base_url,
                    use_browser=self.use_browser,
                    headless=self.headless,
                    navigation_timeout_ms=self.navigation_timeout_ms,
                    executable_path=self.executable_path,
                    http_transport=self.http_transport,
                )
                finished = await executor.execute(
                    record,
                    request,
                    cancel_event=cancel_event,
                    emit_event=emit,
                )

                if request.webhook_url:
                    event_name = f"run.{finished.status.value.lower()}"
                    await dispatch_webhook(
                        request.webhook_url,
                        event_name,
                        finished.model_dump(mode="json"),
                        signing_secret=self.webhook_signing_secret,
                        transport=self.webhook_transport,
                    )
                return finished
        except asyncio.CancelledError:
            now = utc_now()
            record.status = RunStatus.CANCELLED
            record.cancelled_at = now
            record.finished_at = now
            self.store.save(record)
            await emit(StreamEvent(type="COMPLETE", run_id=record.run_id, status=RunStatus.CANCELLED))
            return record
        finally:
            await self._close_subscribers(record.run_id)
            self._tasks.pop(record.run_id, None)
            self._cancel_events.pop(record.run_id, None)

    async def _publish_event(self, run_id: str, event: StreamEvent) -> None:
        for queue in list(self._subscribers.get(run_id, ())):
            await queue.put(event)

    async def _close_subscribers(self, run_id: str) -> None:
        for queue in list(self._subscribers.pop(run_id, ())):
            await queue.put(None)


class SyncKitefinEngine:
    """Thread-safe synchronous facade over KitefinEngine using a dedicated background event loop."""

    def __init__(self, engine: KitefinEngine) -> None:
        self.engine = engine
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._run_loop, name="kitefin-loop", daemon=True)
        self._thread.start()

    def _run_loop(self) -> None:
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def _call(self, coro: Any) -> Any:
        future = asyncio.run_coroutine_threadsafe(coro, self._loop)
        return future.result()

    def run(self, request: RunRequest | dict[str, Any]) -> RunRecord:
        return self._call(self.engine.run(request))

    def start_run(self, request: RunRequest | dict[str, Any]) -> str:
        return self._call(self.engine.run_async(request))

    def start_batch_runs(self, runs: BatchRunRequest | list[RunRequest | dict[str, Any]]) -> list[str]:
        return self._call(self.engine.run_batch(runs))

    def get_run(self, run_id: str) -> RunRecord:
        return self.engine.get_run(run_id)

    def get_runs(self, run_ids: list[str]) -> BatchRunsLookupResponse:
        return self.engine.get_runs(run_ids)

    def list_runs(self, **kwargs: Any) -> RunListResponse:
        return self.engine.list_runs(**kwargs)

    def cancel_run(self, run_id: str) -> CancelRunResponse:
        return self._call(self.engine.cancel_run(run_id))

    def cancel_runs(self, run_ids: list[str]) -> BatchCancelResponse:
        return self._call(self.engine.cancel_runs(run_ids))

    def wait_for_runs(
        self,
        run_ids: list[str],
        *,
        timeout_seconds: float = 180.0,
        poll_interval_seconds: float = 1.0,
        return_on_first_terminal: bool = True,
    ) -> tuple[dict[str, RunRecord], set[str]]:
        return self._call(
            self.engine.wait_for_runs(
                run_ids,
                timeout_seconds=timeout_seconds,
                poll_interval_seconds=poll_interval_seconds,
                return_on_first_terminal=return_on_first_terminal,
            )
        )

    def close(self) -> None:
        if self._loop.is_running():
            try:
                self._call(self.engine.shutdown())
            except Exception:
                pass
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5.0)
