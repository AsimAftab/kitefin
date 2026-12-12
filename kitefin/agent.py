from __future__ import annotations

import asyncio
from collections import deque
import json
import logging
import re
import time
from typing import Any, Awaitable, Callable
from urllib.parse import urldefrag, urlparse
import uuid

import httpx

from kitefin.browser import BrowserRuntime, PageObservation, create_browser_runtime
from kitefin.dom import DOMSnapshot, InteractiveElement
from kitefin.exceptions import BrowserError, KitefinError, LLMBackendError, RunCancelledError
from kitefin.llm import HeuristicFallbackExtractor, LLMBackend, STOPWORDS
from kitefin.models import (
    AgentMode,
    BrowserProfile,
    RunError,
    RunRecord,
    RunRequest,
    RunStatus,
    StepRecord,
    StreamEvent,
    utc_now,
)
from kitefin.politeness import DomainPolitenessManager
from kitefin.profiles import ProfileStore
from kitefin.schema_validator import order_result_properties, validate_result_against_schema
from kitefin.security import SecurityConfig
from kitefin.store import RunStore
from kitefin.vault import CredentialVault

logger = logging.getLogger(__name__)

EventCallback = Callable[[StreamEvent], Awaitable[None]]

AGENT_SYSTEM_PROMPT = """You are Kitefin, an autonomous web browsing and structured data extraction agent.
At each step you receive:
- The user's extraction/automation GOAL
- Optional OUTPUT_SCHEMA that the final JSON result MUST satisfy
- Optional AVAILABLE_VAULT_CREDENTIALS (opaque {{vault:<id>:<field>}} placeholders — never guess credentials)
- The current browser page snapshot (URL, title, headings, interactive elements indexed [0..N], and clean page text)
- History of previous steps and any already collected notes/items

You MUST respond with a single strict JSON object choosing ONE next action:

1. Finish with extracted result (when you have enough information to answer the goal):
   {"action": "finish", "purpose": "short reason", "result": { ... }}

2. Navigate to another URL (for example a directly linked detail page or pagination URL):
   {"action": "navigate", "purpose": "short reason", "url": "https://...", "extracted_notes": "optional facts gathered from current page"}

3. Click an interactive element by index or CSS selector:
   {"action": "click", "purpose": "short reason", "element_index": 3, "selector": null, "extracted_notes": "optional facts"}

4. Type text into an input element (supports {{vault:<id>:<field>}} placeholders when vault is enabled):
   {"action": "type", "purpose": "short reason", "element_index": 2, "selector": null, "text": "value", "submit": false}

5. Select an option in a <select> dropdown:
   {"action": "select_option", "purpose": "short reason", "element_index": 4, "selector": null, "value": "option_value"}

6. Press a keyboard key (e.g. "Enter", "Tab", "Escape"):
   {"action": "press_key", "purpose": "short reason", "key": "Enter"}

7. Scroll the page to reveal more content:
   {"action": "scroll", "purpose": "short reason", "direction": "down", "amount": 900}

8. Hover over an element to reveal tooltips or dropdown menus:
   {"action": "hover", "purpose": "short reason", "element_index": 3, "selector": null}

9. Wait for a CSS selector to appear on dynamic pages:
   {"action": "wait_for_selector", "purpose": "short reason", "selector": ".results-loaded", "timeout_ms": 8000}

10. Go back to the previous page:
   {"action": "go_back", "purpose": "short reason"}

11. Wait briefly for dynamic content:
   {"action": "wait", "purpose": "short reason", "milliseconds": 1000}

12. Bank structured items extracted from the current page into deduplicated run memory (useful across multi-page pagination or directories; you may also include "extracted_items": [...] alongside navigate/click/next_page):
   {"action": "save_items", "purpose": "saved items from page 1", "items": [{ ... }]}

13. Follow the detected PAGINATION_NEXT control to the next page (or click Load More):
   {"action": "next_page", "purpose": "advance to next page", "extracted_items": [{ ... }]}

14. Scroll repeatedly to load an infinite-scroll feed:
   {"action": "load_more_scroll", "purpose": "load remaining infinite scroll items", "max_scrolls": 6}

15. Fail if the goal is impossible or access is permanently blocked:
   {"action": "fail", "purpose": "short reason", "reason": "detailed explanation"}

Rules:
- Be concise, accurate, and grounded ONLY in observed page content. Never invent facts or URLs.
- For multi-page listings, bank items from each page via "extracted_items" or "save_items" before moving on, then call "finish" (you may omit "result" or pass "merge_collected": true to return all banked items).
- If the current page already contains the data needed for the goal, prefer "finish" immediately rather than unnecessary navigation.
- When returning "finish", "result" MUST be a JSON object strictly matching the requested goal and OUTPUT_SCHEMA (if provided).
- Never repeat an identical action that already failed or visited the exact same URL twice.
"""

SYNTHESIS_SYSTEM_PROMPT = """You are a strict JSON data extraction specialist.
Given the user's GOAL, optional OUTPUT_SCHEMA, and all observed web pages from a browsing session,
synthesize the final extracted JSON object.
Rules:
- Return ONLY a valid JSON object matching the GOAL and OUTPUT_SCHEMA (if provided).
- Use null or [] for unknown fields; never fabricate facts or URLs.
- Include no markdown fences or commentary.
"""

REPAIR_SYSTEM_PROMPT = """You repair JSON objects so they strictly conform to a JSON schema.
Return ONLY the corrected JSON object with no markdown or explanation."""


class KitefinExecutor:
    """Runs a single RunRequest through the Observe -> Decide -> Act browser agent loop."""

    def __init__(
        self,
        *,
        store: RunStore,
        profiles: ProfileStore,
        vault: CredentialVault,
        llm: LLMBackend | None = None,
        security_config: SecurityConfig | None = None,
        politeness: DomainPolitenessManager | None = None,
        public_base_url: str | None = None,
        use_browser: bool = True,
        headless: bool = True,
        navigation_timeout_ms: int = 30_000,
        executable_path: str | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.store = store
        self.profiles = profiles
        self.vault = vault
        self.llm = llm
        self.security_config = security_config or SecurityConfig()
        self.politeness = politeness or DomainPolitenessManager(http_transport=http_transport)
        self.public_base_url = public_base_url.rstrip("/") if public_base_url else None
        self.use_browser = use_browser
        self.headless = headless
        self.navigation_timeout_ms = navigation_timeout_ms
        self.executable_path = executable_path
        self.http_transport = http_transport
        self._heuristic = HeuristicFallbackExtractor()

    async def execute(
        self,
        record: RunRecord,
        request: RunRequest,
        *,
        cancel_event: asyncio.Event,
        emit_event: EventCallback | None = None,
    ) -> RunRecord:
        started_monotonic = time.monotonic()
        max_duration = request.agent_config.max_duration_seconds
        storage_state_path: str | None = None
        vault_prompt_block = ""

        if request.use_profile or request.profile_id:
            profile = (
                self.profiles.get_profile(request.profile_id)
                if request.profile_id
                else self.profiles.get_default_profile()
            )
            storage_state_path = profile.storage_state_path
            record.profile_attached = True
            record.profile_id = profile.profile_id

        if request.use_vault:
            vault_prompt_block = self.vault.build_prompt_reference(
                request.credential_item_ids or None
            )

        record.status = RunStatus.RUNNING
        record.started_at = utc_now()
        self.store.save(record)

        if emit_event is not None:
            await emit_event(StreamEvent(type="STARTED", run_id=record.run_id))
            if record.streaming_url:
                await emit_event(
                    StreamEvent(
                        type="STREAMING_URL",
                        run_id=record.run_id,
                        streaming_url=record.streaming_url,
                    )
                )

        runtime: BrowserRuntime | None = None
        observed_snapshots: list[DOMSnapshot] = []
        visited_urls: set[str] = set()
        step_history: list[str] = []
        collected_notes: list[str] = []
        collected_items: list[dict[str, Any]] = []
        collected_item_keys: set[str] = set()
        recent_actions: list[str] = []

        try:
            self._check_cancelled(record.run_id, cancel_event)
            active_profile = request.browser_profile
            runtime = await create_browser_runtime(
                use_browser=self.use_browser,
                browser_profile=active_profile,
                proxy_config=request.proxy_config,
                security_config=self.security_config,
                politeness=self.politeness,
                respect_robots_txt=request.agent_config.respect_robots_txt,
                min_delay_seconds=request.agent_config.min_delay_seconds,
                jitter_seconds=request.agent_config.jitter_seconds,
                headless=self.headless,
                navigation_timeout_ms=self.navigation_timeout_ms,
                storage_state_path=storage_state_path,
                executable_path=self.executable_path,
                auto_dismiss_popups=request.agent_config.auto_dismiss_popups,
                block_heavy_resources=request.agent_config.block_heavy_resources,
                record_video=request.capture_config.recording,
                max_navigation_retries=request.agent_config.max_navigation_retries,
                http_transport=self.http_transport,
            )

            if emit_event is not None:
                await emit_event(
                    StreamEvent(
                        type="PROGRESS",
                        run_id=record.run_id,
                        step=1,
                        url=request.url,
                        purpose=f"Opening {request.url} using {runtime.runtime_name} ({active_profile.value})",
                    )
                )

            observation = await runtime.navigate(request.url)

            # Automatic lite -> stealth escalation if a bot-protection interstitial is detected
            if (
                observation.bot_blocked
                and active_profile == BrowserProfile.LITE
                and request.agent_config.auto_stealth_fallback
            ):
                logger.info("Bot challenge detected on %s in lite mode; escalating to stealth profile", request.url)
                if emit_event is not None:
                    await emit_event(
                        StreamEvent(
                            type="PROGRESS",
                            run_id=record.run_id,
                            step=1,
                            url=request.url,
                            purpose="Bot challenge detected; escalating browser_profile to stealth",
                        )
                    )
                await runtime.close()
                active_profile = BrowserProfile.STEALTH
                record.browser_profile = BrowserProfile.STEALTH
                runtime = await create_browser_runtime(
                    use_browser=self.use_browser,
                    browser_profile=active_profile,
                    proxy_config=request.proxy_config,
                    security_config=self.security_config,
                    politeness=self.politeness,
                    respect_robots_txt=request.agent_config.respect_robots_txt,
                    min_delay_seconds=request.agent_config.min_delay_seconds,
                    jitter_seconds=request.agent_config.jitter_seconds,
                    headless=self.headless,
                    navigation_timeout_ms=self.navigation_timeout_ms,
                    storage_state_path=storage_state_path,
                    executable_path=self.executable_path,
                    auto_dismiss_popups=request.agent_config.auto_dismiss_popups,
                    block_heavy_resources=False,
                    record_video=request.capture_config.recording,
                    max_navigation_retries=request.agent_config.max_navigation_retries,
                    http_transport=self.http_transport,
                )
                observation = await runtime.navigate(request.url)

            if observation.bot_blocked and request.agent_config.mode == AgentMode.STRICT:
                return await self._fail_run(
                    record,
                    RunError(
                        code="BOT_BLOCKED",
                        message=f"Target site returned a bot-protection challenge (HTTP {observation.status_code})",
                        category="AGENT_FAILURE",
                        help_message="Retry with browser_profile='stealth' and a residential/custom proxy_config.",
                    ),
                    emit_event,
                )

            if request.agent_config.infinite_scroll:
                if emit_event is not None:
                    await emit_event(
                        StreamEvent(
                            type="PROGRESS",
                            run_id=record.run_id,
                            step=1,
                            url=observation.url,
                            purpose="Loading infinite-scroll content",
                        )
                    )
                observation = await runtime.scroll_to_load_all(max_scrolls=request.agent_config.max_scrolls)

            visited_urls.add(self._normalize_url(observation.url))
            observed_snapshots.append(observation.snapshot)
            await self._record_step(
                runtime=runtime,
                record=record,
                request=request,
                action="navigate",
                purpose=f"Opened initial page: {observation.snapshot.title or observation.url}",
                observation=observation,
                details={
                    "runtime": runtime.runtime_name,
                    "browser_profile": active_profile.value,
                    "status_code": observation.status_code,
                    "bot_blocked": observation.bot_blocked,
                },
                emit_event=emit_event,
            )

            # Fast path when no LLM is available: auto-pagination + multi-hop BFS crawl + schema-driven heuristic synthesis.
            if self.llm is None or not self.llm.is_available:
                await self._run_multipage_crawl(
                    runtime=runtime,
                    record=record,
                    request=request,
                    initial_observation=observation,
                    observed_snapshots=observed_snapshots,
                    visited_urls=visited_urls,
                    cancel_event=cancel_event,
                    emit_event=emit_event,
                    started_monotonic=started_monotonic,
                )
                result = self._heuristic.extract(
                    observed_snapshots,
                    goal=request.goal,
                    output_schema=request.output_schema,
                )
                result = order_result_properties(result, request.output_schema)
                return await self._complete_run(record, result, emit_event)

            # Autonomous LLM Observe -> Decide -> Act loop.
            max_steps = request.agent_config.max_steps
            while record.num_of_steps < max_steps:
                self._check_cancelled(record.run_id, cancel_event)
                self._check_duration(started_monotonic, max_duration)

                decision_image: bytes | None = None
                if request.agent_config.use_vision and self.llm.supports_vision:
                    if observation.screenshot_bytes is not None:
                        decision_image = observation.screenshot_bytes
                    else:
                        try:
                            refreshed = await runtime.observe(capture_screenshot=True)
                            decision_image = refreshed.screenshot_bytes
                        except Exception:
                            decision_image = None

                decision = await self._decide_next_action(
                    request=request,
                    observation=observation,
                    step_history=step_history,
                    collected_notes=collected_notes,
                    collected_items_count=len(collected_items),
                    visited_urls=visited_urls,
                    vault_prompt_block=vault_prompt_block,
                    step_number=record.num_of_steps + 1,
                    image_bytes=decision_image,
                )

                action = str(decision.get("action") or "").strip().lower()
                purpose = str(decision.get("purpose") or f"Executing {action}").strip()
                note = decision.get("extracted_notes")
                if isinstance(note, str) and note.strip():
                    collected_notes.append(f"[{observation.url}] {note.strip()}")

                self._append_collected_items(
                    decision.get("extracted_items"),
                    collected_items,
                    collected_item_keys,
                )

                if action == "save_items":
                    added = self._append_collected_items(
                        decision.get("items") or decision.get("extracted_items"),
                        collected_items,
                        collected_item_keys,
                    )
                    step_history.append(
                        f"Step {record.num_of_steps + 1}: save_items (+{added}, total={len(collected_items)}) on {observation.url}"
                    )
                    await self._record_step(
                        runtime=runtime,
                        record=record,
                        request=request,
                        action="save_items",
                        purpose=f"{purpose} (+{added} items, total {len(collected_items)})",
                        observation=observation,
                        details={"added_items": added, "total_collected_items": len(collected_items)},
                        emit_event=emit_event,
                    )
                    continue

                if action == "finish":
                    raw_result = decision.get("result")
                    if not isinstance(raw_result, dict):
                        if collected_items:
                            raw_result = self._wrap_collected_items(collected_items, request.output_schema)
                        else:
                            raw_result = await self._synthesize_final_result(
                                request=request,
                                snapshots=observed_snapshots,
                                collected_notes=collected_notes,
                                collected_items=collected_items,
                            )
                    elif collected_items:
                        raw_result = self._merge_collected_items(raw_result, collected_items, request.output_schema)
                    validated = await self._enforce_output_schema(raw_result, request)
                    return await self._complete_run(record, validated, emit_event)

                if action == "fail":
                    reason = str(decision.get("reason") or purpose or "Agent determined goal could not be achieved")
                    return await self._fail_run(
                        record,
                        RunError(code="AGENT_FAILED", message=reason, category="AGENT_FAILURE"),
                        emit_event,
                    )

                action_signature = json.dumps(
                    {
                        "action": action,
                        "url": decision.get("url"),
                        "element_index": decision.get("element_index"),
                        "selector": decision.get("selector"),
                        "text": decision.get("text"),
                        "value": decision.get("value"),
                        "key": decision.get("key"),
                        "current_url": observation.url,
                    },
                    sort_keys=True,
                )
                if action_signature in recent_actions[-2:]:
                    step_history.append(f"Loop detected on {action}; synthesizing final result.")
                    break
                recent_actions.append(action_signature)

                if emit_event is not None:
                    await emit_event(
                        StreamEvent(
                            type="PROGRESS",
                            run_id=record.run_id,
                            step=record.num_of_steps + 1,
                            url=observation.url,
                            purpose=purpose,
                        )
                    )

                try:
                    observation = await self._perform_action(
                        runtime=runtime,
                        request=request,
                        action=action,
                        decision=decision,
                        current_snapshot=observation.snapshot,
                    )
                except (BrowserError, ValueError) as exc:
                    step_history.append(f"Step {record.num_of_steps + 1} ({action}) failed: {exc}")
                    if request.agent_config.mode == AgentMode.STRICT:
                        raise BrowserError(str(exc)) from exc
                    continue

                norm_url = self._normalize_url(observation.url)
                if norm_url not in visited_urls:
                    visited_urls.add(norm_url)
                    observed_snapshots.append(observation.snapshot)
                elif action in {"next_page", "load_more_scroll", "scroll", "click"}:
                    # Update latest snapshot when dynamic content was appended in-place (e.g. Load More / SPA)
                    observed_snapshots.append(observation.snapshot)
                step_history.append(f"Step {record.num_of_steps + 1}: {action} -> {observation.url} ({purpose})")
                sanitized_decision = {
                    k: ("[REDACTED]" if k == "text" and isinstance(v, str) and "{{vault:" in v else v)
                    for k, v in decision.items()
                    if k not in {"result", "items", "extracted_items"}
                }
                await self._record_step(
                    runtime=runtime,
                    record=record,
                    request=request,
                    action=action,
                    purpose=purpose,
                    observation=observation,
                    details={"decision": sanitized_decision},
                    emit_event=emit_event,
                )

            self._check_cancelled(record.run_id, cancel_event)
            if request.agent_config.mode == AgentMode.STRICT:
                return await self._fail_run(
                    record,
                    RunError(
                        code="MAX_STEPS_EXCEEDED",
                        message=f"Strict mode exceeded max_steps ({max_steps}) without completing",
                        category="AGENT_FAILURE",
                    ),
                    emit_event,
                )

            synthesized = await self._synthesize_final_result(
                request=request,
                snapshots=observed_snapshots,
                collected_notes=collected_notes,
                collected_items=collected_items,
            )
            validated = await self._enforce_output_schema(synthesized, request)
            return await self._complete_run(record, validated, emit_event)

        except RunCancelledError:
            record.status = RunStatus.CANCELLED
            record.cancelled_at = utc_now()
            record.finished_at = record.cancelled_at
            self.store.save(record)
            if emit_event is not None:
                await emit_event(
                    StreamEvent(
                        type="COMPLETE",
                        run_id=record.run_id,
                        status=RunStatus.CANCELLED,
                    )
                )
            return record
        except KitefinError as exc:
            return await self._fail_run(
                record,
                RunError(
                    code=exc.code,
                    message=str(exc),
                    category=exc.category
                    if exc.category in {"SYSTEM_FAILURE", "AGENT_FAILURE", "BILLING_FAILURE", "UNKNOWN"}
                    else "UNKNOWN",
                    retry_after=exc.retry_after,
                ),
                emit_event,
            )
        except Exception as exc:
            logger.exception("Unexpected error during kitefin run %s", record.run_id)
            return await self._fail_run(
                record,
                RunError(code="UNEXPECTED_ERROR", message=str(exc), category="SYSTEM_FAILURE"),
                emit_event,
            )
        finally:
            if runtime is not None:
                await runtime.close()
                if request.capture_config.recording and runtime.recorded_video_path:
                    saved_path = self.store.save_run_video(record, runtime.recorded_video_path)
                    if saved_path:
                        if self.public_base_url:
                            record.video_url = f"{self.public_base_url}/v1/runs/{record.run_id}/video"
                        self.store.save(record)
            if record.profile_id:
                self.profiles.touch_profile(record.profile_id)

    async def _run_multipage_crawl(
        self,
        *,
        runtime: BrowserRuntime,
        record: RunRecord,
        request: RunRequest,
        initial_observation: PageObservation,
        observed_snapshots: list[DOMSnapshot],
        visited_urls: set[str],
        cancel_event: asyncio.Event,
        emit_event: EventCallback | None,
        started_monotonic: float,
    ) -> None:
        """Walk pagination chains and/or multi-hop BFS links across a site cleanly."""
        cfg = request.agent_config
        pages_budget = max(1, min(cfg.max_pages, cfg.max_steps))

        # 0. Optional sitemap.xml discovery (clean URLs directly without hammering nav menus)
        if cfg.use_sitemap and len(observed_snapshots) < pages_budget and record.num_of_steps < cfg.max_steps:
            sitemap_urls = await self.politeness.discover_sitemap_urls(
                initial_observation.url,
                limit=max(1, pages_budget - len(observed_snapshots)),
            )
            base_host = urlparse(initial_observation.url).netloc.lower()
            for sm_url in sitemap_urls:
                if len(observed_snapshots) >= pages_budget or record.num_of_steps >= cfg.max_steps:
                    break
                norm = self._normalize_url(sm_url)
                if norm in visited_urls or not self._url_allowed_for_crawl(sm_url, base_host=base_host, cfg=cfg):
                    continue
                self._check_cancelled(record.run_id, cancel_event)
                try:
                    self._check_duration(started_monotonic, cfg.max_duration_seconds)
                except KitefinError:
                    return
                try:
                    obs = await runtime.navigate(sm_url)
                except KitefinError:
                    visited_urls.add(norm)
                    continue
                visited_urls.add(norm)
                visited_urls.add(self._normalize_url(obs.url))
                observed_snapshots.append(obs.snapshot)
                await self._record_step(
                    runtime=runtime,
                    record=record,
                    request=request,
                    action="navigate",
                    purpose=f"Visited sitemap URL: {obs.snapshot.title or obs.url}",
                    observation=obs,
                    details={"via": "sitemap", "status_code": obs.status_code},
                    emit_event=emit_event,
                )

        # 1. Auto-pagination loop (rel="next", "Next" buttons/links, "Load more" controls)
        current_obs = initial_observation
        if cfg.paginate:
            while len(observed_snapshots) < pages_budget and record.num_of_steps < cfg.max_steps:
                self._check_cancelled(record.run_id, cancel_event)
                try:
                    self._check_duration(started_monotonic, cfg.max_duration_seconds)
                except KitefinError:
                    break
                pg = current_obs.snapshot.pagination_next
                if pg is None:
                    break
                if pg.kind == "url" and pg.url:
                    norm = self._normalize_url(pg.url)
                    if norm in visited_urls:
                        break
                    if emit_event is not None:
                        await emit_event(
                            StreamEvent(
                                type="PROGRESS",
                                run_id=record.run_id,
                                step=record.num_of_steps + 1,
                                url=pg.url,
                                purpose=f"Following pagination ({pg.label}): {pg.url}",
                            )
                        )
                    try:
                        next_obs = await runtime.navigate(pg.url)
                    except BrowserError:
                        break
                    if cfg.infinite_scroll:
                        next_obs = await runtime.scroll_to_load_all(max_scrolls=cfg.max_scrolls)
                    visited_urls.add(self._normalize_url(next_obs.url))
                    observed_snapshots.append(next_obs.snapshot)
                    current_obs = next_obs
                    await self._record_step(
                        runtime=runtime,
                        record=record,
                        request=request,
                        action="next_page",
                        purpose=f"Paginated to: {next_obs.snapshot.title or next_obs.url}",
                        observation=next_obs,
                        details={"pagination_label": pg.label, "status_code": next_obs.status_code},
                        emit_event=emit_event,
                    )
                elif pg.kind == "click" and pg.selector:
                    prev_text_len = len(current_obs.snapshot.text_content)
                    prev_url = current_obs.url
                    if emit_event is not None:
                        await emit_event(
                            StreamEvent(
                                type="PROGRESS",
                                run_id=record.run_id,
                                step=record.num_of_steps + 1,
                                url=current_obs.url,
                                purpose=f"Clicking pagination control ({pg.label})",
                            )
                        )
                    try:
                        next_obs = await runtime.click(selector=pg.selector)
                    except BrowserError:
                        break
                    if next_obs.url == prev_url and len(next_obs.snapshot.text_content) <= prev_text_len:
                        break
                    visited_urls.add(self._normalize_url(next_obs.url))
                    observed_snapshots.append(next_obs.snapshot)
                    current_obs = next_obs
                    await self._record_step(
                        runtime=runtime,
                        record=record,
                        request=request,
                        action="next_page",
                        purpose=f"Clicked '{pg.label}' -> {next_obs.url}",
                        observation=next_obs,
                        details={"pagination_label": pg.label, "status_code": next_obs.status_code},
                        emit_event=emit_event,
                    )
                else:
                    break

        # 2. Multi-hop BFS link crawl across discovered pages
        if not cfg.follow_links or cfg.crawl_depth <= 0:
            return

        detail_limit = (
            min(cfg.max_detail_pages, max(0, pages_budget - len(observed_snapshots)))
            if cfg.crawl_depth == 1 and not cfg.paginate
            else max(0, pages_budget - len(observed_snapshots))
        )
        if detail_limit <= 0:
            return

        base_host = urlparse(initial_observation.url).netloc.lower()
        relevance_tokens = {
            tok for tok in re.findall(r"[a-zA-Z]{4,}", request.goal.lower()) if tok not in STOPWORDS
        }
        if isinstance(request.output_schema, dict):
            for prop in (request.output_schema.get("properties") or {}).keys():
                stem = prop.lower().rstrip("s")
                if len(stem) >= 3:
                    relevance_tokens.add(stem)

        queue: deque[tuple[DOMSnapshot, int]] = deque((snap, 0) for snap in list(observed_snapshots))
        crawled_extra = 0

        while queue and crawled_extra < detail_limit and record.num_of_steps < cfg.max_steps:
            snap, depth = queue.popleft()
            if depth >= cfg.crawl_depth:
                continue

            scored_links: list[tuple[int, str, str]] = []
            for link in snap.links:
                href = link["url"]
                norm_href = self._normalize_url(href)
                if norm_href in visited_urls:
                    continue
                if not self._url_allowed_for_crawl(href, base_host=base_host, cfg=cfg):
                    continue
                haystack = f"{link['text']} {href}".lower()
                score = sum(1 for tok in relevance_tokens if tok in haystack)
                # For deeper crawls or explicit include patterns, allow same-host links even with score 0
                if score > 0 or cfg.include_url_patterns or cfg.crawl_depth >= 2:
                    scored_links.append((score, href, link["text"]))

            scored_links.sort(key=lambda item: item[0], reverse=True)
            for _, href, label in scored_links:
                if crawled_extra >= detail_limit or record.num_of_steps >= cfg.max_steps:
                    break
                norm_href = self._normalize_url(href)
                if norm_href in visited_urls:
                    continue
                self._check_cancelled(record.run_id, cancel_event)
                try:
                    self._check_duration(started_monotonic, cfg.max_duration_seconds)
                except KitefinError:
                    return

                if emit_event is not None:
                    await emit_event(
                        StreamEvent(
                            type="PROGRESS",
                            run_id=record.run_id,
                            step=record.num_of_steps + 1,
                            url=href,
                            purpose=f"Crawling depth {depth + 1}: {label[:80]}",
                        )
                    )
                try:
                    obs = await runtime.navigate(href)
                except BrowserError:
                    visited_urls.add(norm_href)
                    continue
                if cfg.infinite_scroll:
                    obs = await runtime.scroll_to_load_all(max_scrolls=cfg.max_scrolls)

                visited_urls.add(norm_href)
                visited_urls.add(self._normalize_url(obs.url))
                observed_snapshots.append(obs.snapshot)
                crawled_extra += 1
                queue.append((obs.snapshot, depth + 1))

                await self._record_step(
                    runtime=runtime,
                    record=record,
                    request=request,
                    action="navigate",
                    purpose=f"Crawled depth {depth + 1}: {obs.snapshot.title or obs.url}",
                    observation=obs,
                    details={"depth": depth + 1, "runtime": runtime.runtime_name, "status_code": obs.status_code},
                    emit_event=emit_event,
                )

    def _url_allowed_for_crawl(self, url: str, *, base_host: str, cfg: Any) -> bool:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"}:
            return False
        link_host = parsed.netloc.lower()
        if not cfg.allow_external_links and base_host and link_host != base_host:
            return False
        for pat in cfg.exclude_url_patterns:
            try:
                if re.search(pat, url, re.IGNORECASE):
                    return False
            except re.error:
                if pat.lower() in url.lower():
                    return False
        if cfg.include_url_patterns:
            matched = False
            for pat in cfg.include_url_patterns:
                try:
                    if re.search(pat, url, re.IGNORECASE):
                        matched = True
                        break
                except re.error:
                    if pat.lower() in url.lower():
                        matched = True
                        break
            if not matched:
                return False
        return True

    def _normalize_url(self, url: str) -> str:
        clean, _ = urldefrag(url.strip())
        return clean.rstrip("/")

    def _append_collected_items(
        self,
        raw_items: Any,
        collected_items: list[dict[str, Any]],
        collected_keys: set[str],
    ) -> int:
        if not isinstance(raw_items, list):
            return 0
        added = 0
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            dedupe_key = json.dumps(item, sort_keys=True, ensure_ascii=False).lower()
            if dedupe_key in collected_keys:
                continue
            collected_keys.add(dedupe_key)
            collected_items.append(item)
            added += 1
        return added

    def _primary_array_key(self, output_schema: dict[str, Any] | None) -> str:
        if isinstance(output_schema, dict):
            props = output_schema.get("properties") or {}
            for key, prop_schema in props.items():
                if isinstance(prop_schema, dict) and prop_schema.get("type") == "array":
                    return key
        return "items"

    def _wrap_collected_items(
        self,
        collected_items: list[dict[str, Any]],
        output_schema: dict[str, Any] | None,
    ) -> dict[str, Any]:
        return {self._primary_array_key(output_schema): list(collected_items)}

    def _merge_collected_items(
        self,
        result: dict[str, Any],
        collected_items: list[dict[str, Any]],
        output_schema: dict[str, Any] | None,
    ) -> dict[str, Any]:
        array_key = self._primary_array_key(output_schema)
        existing = result.get(array_key)
        merged: list[Any] = []
        seen: set[str] = set()
        for source_list in (collected_items, existing if isinstance(existing, list) else []):
            for item in source_list:
                key = json.dumps(item, sort_keys=True, ensure_ascii=False).lower() if isinstance(item, (dict, list)) else str(item)
                if key not in seen:
                    seen.add(key)
                    merged.append(item)
        updated = dict(result)
        updated[array_key] = merged
        return updated

    async def _decide_next_action(
        self,
        *,
        request: RunRequest,
        observation: PageObservation,
        step_history: list[str],
        collected_notes: list[str],
        collected_items_count: int,
        visited_urls: set[str],
        vault_prompt_block: str,
        step_number: int,
        image_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        assert self.llm is not None
        schema_block = (
            f"OUTPUT_SCHEMA (result MUST strictly follow this schema):\n{json.dumps(request.output_schema, indent=2)}"
            if request.output_schema
            else "OUTPUT_SCHEMA: None (return a clean JSON object matching the goal)."
        )
        history_block = "\n".join(step_history[-10:]) if step_history else "(none yet)"
        notes_block = "\n".join(collected_notes[-10:]) if collected_notes else "(none yet)"
        visited_block = ", ".join(sorted(visited_urls)[:25])
        vault_section = f"\n\n{vault_prompt_block}" if vault_prompt_block else ""

        user_prompt = (
            f"STEP: {step_number} / {request.agent_config.max_steps}\n"
            f"MODE: {request.agent_config.mode.value}\n"
            f"BANKED_ITEMS_COUNT: {collected_items_count}\n"
            f"GOAL:\n{request.goal}\n\n"
            f"{schema_block}{vault_section}\n\n"
            f"VISITED_URLS ({len(visited_urls)}): {visited_block}\n"
            f"STEP_HISTORY:\n{history_block}\n\n"
            f"COLLECTED_NOTES:\n{notes_block}\n\n"
            f"CURRENT_PAGE:\n{observation.snapshot.to_prompt_context()}"
        )
        return await self.llm.complete_json(
            AGENT_SYSTEM_PROMPT,
            user_prompt,
            temperature=0.1,
            image_bytes=image_bytes,
        )

    async def _perform_action(
        self,
        *,
        runtime: BrowserRuntime,
        request: RunRequest,
        action: str,
        decision: dict[str, Any],
        current_snapshot: DOMSnapshot,
    ) -> PageObservation:
        if action == "navigate":
            target_url = str(decision.get("url") or "").strip()
            parsed = urlparse(target_url)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise BrowserError(f"Agent requested invalid navigation URL: '{target_url}'")
            return await runtime.navigate(target_url)

        if action == "click":
            elem = self._resolve_element(decision, current_snapshot)
            selector = decision.get("selector") if isinstance(decision.get("selector"), str) else None
            return await runtime.click(element=elem, selector=selector)

        if action == "hover":
            elem = self._resolve_element(decision, current_snapshot)
            selector = decision.get("selector") if isinstance(decision.get("selector"), str) else None
            return await runtime.hover(element=elem, selector=selector)

        if action == "wait_for_selector":
            selector = str(decision.get("selector") or "").strip()
            if not selector:
                raise BrowserError("wait_for_selector requires a non-empty 'selector'")
            timeout_ms = int(decision.get("timeout_ms") or 10_000)
            return await runtime.wait_for_selector(selector, timeout_ms=timeout_ms)

        if action == "type":
            elem = self._resolve_element(decision, current_snapshot)
            selector = decision.get("selector") if isinstance(decision.get("selector"), str) else None
            raw_text = str(decision.get("text") or "")
            if "{{vault:" in raw_text:
                if not request.use_vault:
                    raise BrowserError("Vault placeholder used without use_vault=True")
                raw_text = self.vault.resolve_text(
                    raw_text,
                    current_url=current_snapshot.url,
                    allowed_item_ids=request.credential_item_ids or None,
                )
            submit = bool(decision.get("submit", False))
            return await runtime.type_text(raw_text, element=elem, selector=selector, submit=submit)

        if action == "select_option":
            elem = self._resolve_element(decision, current_snapshot)
            selector = decision.get("selector") if isinstance(decision.get("selector"), str) else None
            value = str(decision.get("value") or "")
            return await runtime.select_option(value, element=elem, selector=selector)

        if action == "press_key":
            key = str(decision.get("key") or "Enter")
            return await runtime.press_key(key)

        if action == "scroll":
            direction = str(decision.get("direction") or "down")
            amount = int(decision.get("amount") or 800)
            return await runtime.scroll(direction=direction, amount=amount)

        if action == "load_more_scroll":
            max_scrolls = int(decision.get("max_scrolls") or request.agent_config.max_scrolls)
            return await runtime.scroll_to_load_all(max_scrolls=max_scrolls)

        if action == "next_page":
            pg = current_snapshot.pagination_next
            if pg is None:
                raise BrowserError("No pagination next control detected on current page")
            if pg.kind == "url" and pg.url:
                return await runtime.navigate(pg.url)
            if pg.selector:
                return await runtime.click(selector=pg.selector)
            raise BrowserError("Pagination control had neither URL nor selector")

        if action == "go_back":
            return await runtime.go_back()

        if action == "wait":
            ms = int(decision.get("milliseconds") or 1000)
            return await runtime.wait(milliseconds=ms)

        raise BrowserError(f"Unsupported agent action: '{action}'")

    def _resolve_element(self, decision: dict[str, Any], snapshot: DOMSnapshot) -> InteractiveElement | None:
        raw_index = decision.get("element_index")
        if isinstance(raw_index, int) and 0 <= raw_index < len(snapshot.elements):
            return snapshot.elements[raw_index]
        return None

    async def _synthesize_final_result(
        self,
        *,
        request: RunRequest,
        snapshots: list[DOMSnapshot],
        collected_notes: list[str],
        collected_items: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        if collected_items:
            return self._wrap_collected_items(collected_items, request.output_schema)
        if self.llm is None or not self.llm.is_available:
            return self._heuristic.extract(snapshots, goal=request.goal, output_schema=request.output_schema)

        schema_block = (
            f"OUTPUT_SCHEMA:\n{json.dumps(request.output_schema, indent=2)}"
            if request.output_schema
            else "OUTPUT_SCHEMA: None"
        )
        notes_block = "\n".join(collected_notes) if collected_notes else "(none)"

        # Process ALL visited pages in chunks of 4 so no pages are dropped on large multi-page crawls
        chunk_size = 4
        if len(snapshots) <= chunk_size:
            pages_block = "\n\n---\n\n".join(
                snap.to_prompt_context(max_text_chars=5000, max_elements=30) for snap in snapshots
            )
            prompt = (
                f"GOAL:\n{request.goal}\n\n"
                f"{schema_block}\n\n"
                f"COLLECTED_NOTES:\n{notes_block}\n\n"
                f"OBSERVED_PAGES:\n{pages_block}"
            )
            return await self.llm.complete_json(SYNTHESIS_SYSTEM_PROMPT, prompt, temperature=0.1)

        merged_result: dict[str, Any] = {}
        seen_by_key: dict[str, set[str]] = {}
        for idx in range(0, len(snapshots), chunk_size):
            batch = snapshots[idx : idx + chunk_size]
            pages_block = "\n\n---\n\n".join(
                snap.to_prompt_context(max_text_chars=4000, max_elements=20) for snap in batch
            )
            prompt = (
                f"GOAL:\n{request.goal}\n\n"
                f"{schema_block}\n\n"
                f"COLLECTED_NOTES:\n{notes_block}\n\n"
                f"OBSERVED_PAGES (batch {idx // chunk_size + 1}):\n{pages_block}"
            )
            partial = await self.llm.complete_json(SYNTHESIS_SYSTEM_PROMPT, prompt, temperature=0.1)
            for key, value in partial.items():
                if isinstance(value, list):
                    bucket = merged_result.setdefault(key, [])
                    seen = seen_by_key.setdefault(key, set())
                    for elem in value:
                        sig = json.dumps(elem, sort_keys=True, ensure_ascii=False).lower() if isinstance(elem, (dict, list)) else str(elem)
                        if sig not in seen:
                            seen.add(sig)
                            bucket.append(elem)
                elif key not in merged_result or merged_result[key] is None:
                    merged_result[key] = value
        return merged_result

    async def _enforce_output_schema(self, result: dict[str, Any], request: RunRequest) -> dict[str, Any]:
        if request.output_schema is None:
            return result

        valid, errors = validate_result_against_schema(result, request.output_schema)
        if valid:
            return order_result_properties(result, request.output_schema)

        if self.llm is not None and self.llm.is_available:
            repair_prompt = (
                "Validation errors:\n- "
                + "\n- ".join(errors)
                + f"\n\nTarget schema:\n{json.dumps(request.output_schema, indent=2)}"
                + f"\n\nCurrent JSON:\n{json.dumps(result, ensure_ascii=False, indent=2)}"
            )
            try:
                repaired = await self.llm.complete_json(REPAIR_SYSTEM_PROMPT, repair_prompt, temperature=0.0)
                valid_repaired, repaired_errors = validate_result_against_schema(repaired, request.output_schema)
                if valid_repaired:
                    return order_result_properties(repaired, request.output_schema)
                errors = repaired_errors
            except LLMBackendError:
                pass

        if request.agent_config.mode == AgentMode.STRICT:
            raise KitefinError(
                f"Extracted result failed output_schema validation: {'; '.join(errors[:5])}",
                code="SCHEMA_MISMATCH",
                category="AGENT_FAILURE",
            )
        return order_result_properties(result, request.output_schema)

    async def _record_step(
        self,
        *,
        runtime: BrowserRuntime,
        record: RunRecord,
        request: RunRequest,
        action: str,
        purpose: str,
        observation: PageObservation,
        details: dict[str, Any],
        emit_event: EventCallback | None = None,
    ) -> StepRecord:
        step_number = record.num_of_steps + 1
        step = StepRecord(
            step_id=f"step_{step_number}_{uuid.uuid4().hex[:8]}",
            step_number=step_number,
            action=action,
            purpose=purpose,
            url=observation.url,
            details=details,
            snapshot=observation.snapshot.to_summary_dict() if request.capture_config.snapshots else None,
            elements=[e.to_dict() for e in observation.snapshot.elements] if request.capture_config.elements else None,
        )
        if request.capture_config.html and observation.html:
            self.store.save_step_html(record.run_id, step, observation.html)
        if request.capture_config.screenshots:
            png = observation.screenshot_bytes
            if png is None:
                try:
                    refreshed = await runtime.observe(capture_screenshot=True)
                    png = refreshed.screenshot_bytes
                except Exception:
                    png = None
            if png:
                self.store.save_step_screenshot(record.run_id, step, png)

        record.steps.append(step)
        record.num_of_steps = step_number
        self.store.save(record)
        if emit_event is not None:
            await emit_event(
                StreamEvent(
                    type="PROGRESS",
                    run_id=record.run_id,
                    step=step_number,
                    step_id=step.step_id,
                    has_screenshot=step.has_screenshot,
                    url=step.url,
                    purpose=purpose,
                )
            )
        return step

    async def _complete_run(
        self,
        record: RunRecord,
        result: dict[str, Any],
        emit_event: EventCallback | None,
    ) -> RunRecord:
        record.status = RunStatus.COMPLETED
        record.result = result
        record.error = None
        record.finished_at = utc_now()
        self.store.save(record)
        if emit_event is not None:
            await emit_event(
                StreamEvent(
                    type="COMPLETE",
                    run_id=record.run_id,
                    status=RunStatus.COMPLETED,
                    result=result,
                )
            )
        return record

    async def _fail_run(
        self,
        record: RunRecord,
        error: RunError,
        emit_event: EventCallback | None,
    ) -> RunRecord:
        record.status = RunStatus.FAILED
        record.error = error
        record.finished_at = utc_now()
        self.store.save(record)
        if emit_event is not None:
            await emit_event(
                StreamEvent(
                    type="COMPLETE",
                    run_id=record.run_id,
                    status=RunStatus.FAILED,
                    error=error,
                )
            )
        return record

    def _check_cancelled(self, run_id: str, cancel_event: asyncio.Event) -> None:
        if cancel_event.is_set():
            raise RunCancelledError(run_id)

    def _check_duration(self, started_monotonic: float, max_duration_seconds: int | None) -> None:
        if max_duration_seconds is not None and (time.monotonic() - started_monotonic) > max_duration_seconds:
            raise KitefinError(
                f"Run exceeded max_duration_seconds ({max_duration_seconds}s)",
                code="TIMEOUT",
                category="AGENT_FAILURE",
            )
