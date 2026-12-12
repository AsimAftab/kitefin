from __future__ import annotations

from abc import ABC, abstractmethod
import asyncio
import base64
from datetime import datetime
import inspect
import json
import logging
import re
from typing import Any, Callable
from urllib.parse import urlparse

import httpx

from kitefin.dom import DOMSnapshot
from kitefin.exceptions import LLMBackendError

logger = logging.getLogger(__name__)

THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.IGNORECASE | re.DOTALL)
CODE_FENCE_RE = re.compile(r"```(?:json)?\s*(.*?)```", re.IGNORECASE | re.DOTALL)
STOPWORDS = frozenset(
    {
        "extract",
        "every",
        "from",
        "this",
        "that",
        "with",
        "return",
        "strict",
        "json",
        "only",
        "page",
        "pages",
        "source",
        "find",
        "list",
        "data",
        "details",
        "info",
        "information",
        "each",
        "item",
        "must",
        "include",
        "keys",
        "using",
        "null",
        "when",
        "unknown",
        "currently",
        "described",
        "directly",
        "linked",
        "markdown",
        "shape",
    }
)


def extract_json_object(raw: str) -> dict[str, Any]:
    """Extract a JSON object from an LLM text response, handling markdown fences and reasoning tags."""
    cleaned = THINK_BLOCK_RE.sub("", raw or "").strip()
    if not cleaned:
        raise LLMBackendError("LLM returned an empty response")

    fenced = CODE_FENCE_RE.search(cleaned)
    candidate = fenced.group(1).strip() if fenced else cleaned

    try:
        parsed = json.loads(candidate)
        if isinstance(parsed, dict):
            return parsed
        if isinstance(parsed, list):
            return {"items": parsed}
    except json.JSONDecodeError:
        pass

    start = candidate.find("{")
    end = candidate.rfind("}")
    if start != -1 and end > start:
        snippet = candidate[start : end + 1]
        try:
            parsed = json.loads(snippet)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError as exc:
            raise LLMBackendError(f"Failed to parse JSON from LLM output: {exc}") from exc

    raise LLMBackendError("LLM response did not contain a valid JSON object")


class LLMBackend(ABC):
    @property
    @abstractmethod
    def is_available(self) -> bool:
        raise NotImplementedError

    @property
    @abstractmethod
    def name(self) -> str:
        raise NotImplementedError

    @property
    def supports_vision(self) -> bool:
        return False

    @abstractmethod
    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.1,
        image_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        raise NotImplementedError


class OpenAICompatibleLLM(LLMBackend):
    """Works with OpenAI, GLM, Cerebras, OpenRouter, Groq, vLLM, and any OpenAI-compatible chat API."""

    def __init__(
        self,
        *,
        api_key: str | None,
        model: str = "gpt-4o-mini",
        base_url: str = "https://api.openai.com/v1",
        timeout_seconds: float = 90.0,
        provider_name: str = "openai-compatible",
        vision_enabled: bool = False,
        max_retries: int = 2,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._api_key = (api_key or "").strip()
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._provider_name = provider_name
        self._vision_enabled = vision_enabled
        self._max_retries = max(0, max_retries)
        self._transport = transport

    @property
    def is_available(self) -> bool:
        return bool(self._api_key)

    @property
    def name(self) -> str:
        return self._provider_name

    @property
    def supports_vision(self) -> bool:
        return self._vision_enabled

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.1,
        image_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        if not self.is_available:
            raise LLMBackendError(f"API key not configured for {self._provider_name}")
        url = f"{self._base_url}/chat/completions"

        if image_bytes and self._vision_enabled:
            b64 = base64.b64encode(image_bytes).decode("ascii")
            user_content: Any = [
                {"type": "text", "text": user_prompt},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{b64}"}},
            ]
        else:
            user_content = user_prompt

        payload: dict[str, Any] = {
            "model": self._model,
            "temperature": temperature,
            "response_format": {"type": "json_object"},
            "messages": [
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_content},
            ],
        }
        headers = {
            "Authorization": f"Bearer {self._api_key}",
            "Content-Type": "application/json",
        }
        client_kwargs: dict[str, Any] = {"timeout": self._timeout_seconds}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            last_error: Exception | None = None
            for attempt in range(self._max_retries + 1):
                try:
                    response = await client.post(url, json=payload, headers=headers)
                    if response.status_code == 400 and "response_format" in response.text:
                        payload.pop("response_format", None)
                        response = await client.post(url, json=payload, headers=headers)
                    if response.status_code in {429, 500, 502, 503, 504} and attempt < self._max_retries:
                        await asyncio.sleep(0.4 * (2**attempt))
                        continue
                    response.raise_for_status()
                    data = response.json()
                    choices = data.get("choices") or []
                    if not choices or not isinstance(choices[0], dict):
                        raise LLMBackendError(f"{self._provider_name} returned no choices")
                    content = (choices[0].get("message") or {}).get("content")
                    if not isinstance(content, str) or not content.strip():
                        raise LLMBackendError(f"{self._provider_name} returned empty content")
                    return extract_json_object(content)
                except httpx.HTTPError as exc:
                    last_error = exc
                    if attempt < self._max_retries:
                        await asyncio.sleep(0.4 * (2**attempt))
                        continue
                    raise LLMBackendError(f"{self._provider_name} request failed: {exc}") from exc

        raise LLMBackendError(f"{self._provider_name} request failed: {last_error}")


class OllamaLLM(LLMBackend):
    """Local Ollama chat backend via /api/chat with optional multimodal vision support."""

    def __init__(
        self,
        *,
        model: str = "qwen3:8b",
        base_url: str = "http://localhost:11434",
        timeout_seconds: float = 180.0,
        keep_alive: str = "30m",
        vision_enabled: bool = False,
        max_retries: int = 1,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._model = model
        self._base_url = base_url.rstrip("/")
        self._timeout_seconds = timeout_seconds
        self._keep_alive = keep_alive
        self._vision_enabled = vision_enabled
        self._max_retries = max(0, max_retries)
        self._transport = transport

    @property
    def is_available(self) -> bool:
        return bool(self._model and self._base_url)

    @property
    def name(self) -> str:
        return "ollama"

    @property
    def supports_vision(self) -> bool:
        return self._vision_enabled

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.1,
        image_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        user_msg: dict[str, Any] = {"role": "user", "content": user_prompt}
        if image_bytes and self._vision_enabled:
            user_msg["images"] = [base64.b64encode(image_bytes).decode("ascii")]

        payload = {
            "model": self._model,
            "stream": False,
            "format": "json",
            "keep_alive": self._keep_alive,
            "options": {"temperature": temperature},
            "messages": [
                {"role": "system", "content": system_prompt},
                user_msg,
            ],
        }
        client_kwargs: dict[str, Any] = {"timeout": self._timeout_seconds}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            for attempt in range(self._max_retries + 1):
                try:
                    response = await client.post(f"{self._base_url}/api/chat", json=payload)
                    if response.status_code in {500, 502, 503, 504} and attempt < self._max_retries:
                        await asyncio.sleep(0.4 * (2**attempt))
                        continue
                    response.raise_for_status()
                    data = response.json()
                    content = (data.get("message") or {}).get("content")
                    if not isinstance(content, str) or not content.strip():
                        raise LLMBackendError("Ollama returned empty content")
                    return extract_json_object(content)
                except httpx.HTTPError as exc:
                    if attempt < self._max_retries:
                        await asyncio.sleep(0.4 * (2**attempt))
                        continue
                    raise LLMBackendError(f"Ollama request failed: {exc}") from exc

        raise LLMBackendError("Ollama request failed")


class CallableLLM(LLMBackend):
    """Adapter wrapping any sync or async text-generation callable."""

    def __init__(
        self,
        fn: Callable[[str, str, float, bool], Any],
        *,
        provider_name: str = "custom",
        available: bool = True,
    ) -> None:
        self._fn = fn
        self._provider_name = provider_name
        self._available = available

    @property
    def is_available(self) -> bool:
        return self._available

    @property
    def name(self) -> str:
        return self._provider_name

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.1,
        image_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        if not self._available:
            raise LLMBackendError(f"CallableLLM '{self._provider_name}' is unavailable")
        try:
            if inspect.iscoroutinefunction(self._fn):
                raw = await self._fn(system_prompt, user_prompt, temperature, True)
            else:
                raw = await asyncio.to_thread(self._fn, system_prompt, user_prompt, temperature, True)
        except Exception as exc:
            raise LLMBackendError(f"LLM callable '{self._provider_name}' failed: {exc}") from exc

        if isinstance(raw, dict):
            return raw
        if not isinstance(raw, str):
            raise LLMBackendError(f"LLM callable '{self._provider_name}' returned non-text payload")
        return extract_json_object(raw)


class MultiLLMBackend(LLMBackend):
    """Chains multiple LLM backends with automatic failover."""

    def __init__(self, backends: list[LLMBackend]) -> None:
        self._backends = list(backends)

    @property
    def is_available(self) -> bool:
        return any(backend.is_available for backend in self._backends)

    @property
    def name(self) -> str:
        return "multi(" + ",".join(b.name for b in self._backends) + ")"

    @property
    def supports_vision(self) -> bool:
        return any(b.is_available and b.supports_vision for b in self._backends)

    async def complete_json(
        self,
        system_prompt: str,
        user_prompt: str,
        *,
        temperature: float = 0.1,
        image_bytes: bytes | None = None,
    ) -> dict[str, Any]:
        errors: list[str] = []
        for backend in self._backends:
            if not backend.is_available:
                continue
            try:
                return await backend.complete_json(
                    system_prompt,
                    user_prompt,
                    temperature=temperature,
                    image_bytes=image_bytes if backend.supports_vision else None,
                )
            except Exception as exc:
                logger.warning("LLM backend '%s' failed; trying next fallback: %s", backend.name, exc)
                errors.append(f"{backend.name}: {exc}")

        if not errors:
            raise LLMBackendError("No available LLM backends configured")
        raise LLMBackendError("All LLM backends failed: " + " | ".join(errors))


class HeuristicFallbackExtractor:
    """Domain-agnostic, schema-driven deterministic extractor used when no LLM backend is available."""

    _ISO_DATE_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2})\b")
    _LONG_DATE_RE = re.compile(
        r"\b(\d{1,2}\s+(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+20\d{2}|"
        r"(?:January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2},?\s+20\d{2})\b",
        re.IGNORECASE,
    )
    _PRICE_RE = re.compile(r"(?:\$|USD|EUR|GBP|€|£)\s*(\d+(?:,\d{3})*(?:\.\d{1,2})?)", re.IGNORECASE)
    _EMAIL_RE = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")

    def extract(
        self,
        snapshots: list[DOMSnapshot],
        *,
        goal: str,
        output_schema: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        if not snapshots:
            return {}

        if isinstance(output_schema, dict) and isinstance(output_schema.get("properties"), dict):
            return self._populate_object_schema(snapshots, goal=goal, schema=output_schema)

        primary = snapshots[0]
        all_tables = [row for snap in snapshots for table in snap.tables for row in table]
        all_cards = [card for snap in snapshots for card in snap.cards]
        all_kv: dict[str, str] = {}
        for snap in snapshots:
            all_kv.update(snap.key_values)
        combined_text = "\n\n".join(snap.text_content[:1200] for snap in snapshots[:10])
        return {
            "url": primary.url,
            "pages_visited": [snap.url for snap in snapshots],
            "title": primary.title,
            "description": primary.meta_description,
            "headings": primary.headings[:25],
            "summary": combined_text[:2500],
            "items": all_cards[:200],
            "tables": all_tables[:200],
            "key_values": all_kv,
            "links": primary.links[:25],
        }

    def _populate_object_schema(
        self,
        snapshots: list[DOMSnapshot],
        *,
        goal: str,
        schema: dict[str, Any],
    ) -> dict[str, Any]:
        primary = snapshots[0]
        props = schema.get("properties") or {}
        goal_terms = self._extract_goal_terms(goal)
        result: dict[str, Any] = {}

        for key, prop_schema in props.items():
            if not isinstance(prop_schema, dict):
                continue
            prop_type = prop_schema.get("type")
            if prop_type == "array" and isinstance(prop_schema.get("items"), dict) and prop_schema["items"].get("type") == "object":
                result[key] = self._extract_object_list(
                    snapshots,
                    list_key=key,
                    item_schema=prop_schema["items"],
                    goal_terms=goal_terms,
                )
            else:
                result[key] = self._infer_scalar_or_simple_field(
                    key=key,
                    prop_schema=prop_schema,
                    snap=primary,
                    item_title=primary.title,
                    item_url=primary.url,
                )
        return result

    def _extract_object_list(
        self,
        snapshots: list[DOMSnapshot],
        *,
        list_key: str,
        item_schema: dict[str, Any],
        goal_terms: set[str],
    ) -> list[dict[str, Any]]:
        item_props = item_schema.get("properties") or {}
        list_stem = list_key.lower().rstrip("s")
        relevance_terms = set(goal_terms)
        if len(list_stem) >= 3:
            relevance_terms.add(list_stem)

        items: list[dict[str, Any]] = []
        seen_keys: set[str] = set()

        for snap in snapshots:
            # 1. If the page has structured HTML tables, map table rows directly into item_schema
            if snap.tables:
                table_mapped = self._map_table_rows(
                    snap,
                    item_props,
                    required_fields=set(item_schema.get("required") or []),
                )
                for row_obj in table_mapped:
                    dedupe = json.dumps(row_obj, sort_keys=True, ensure_ascii=False).lower()
                    if dedupe not in seen_keys:
                        seen_keys.add(dedupe)
                        items.append(row_obj)
                if table_mapped:
                    continue

            # 2. If the page has repeated structured cards (e.g., quotes, products, articles, listings)
            if snap.cards and len(snap.cards) >= 2:
                card_mapped = self._map_cards(snap, item_props)
                for card_obj in card_mapped:
                    dedupe = json.dumps(card_obj, sort_keys=True, ensure_ascii=False).lower()
                    if dedupe not in seen_keys:
                        seen_keys.add(dedupe)
                        items.append(card_obj)
                if card_mapped:
                    continue

            candidates = self._discover_candidates(snap, relevance_terms=relevance_terms)
            if not candidates:
                candidates = [{"title": snap.title or urlparse(snap.url).netloc, "url": snap.url}]

            for candidate in candidates[:40]:
                title = candidate["title"].strip()
                url = candidate["url"].strip()
                dedupe = f"{title.lower()}|{url.lower()}"
                if not title or dedupe in seen_keys:
                    continue
                seen_keys.add(dedupe)

                entry: dict[str, Any] = {}
                for field_name, field_schema in item_props.items():
                    if not isinstance(field_schema, dict):
                        continue
                    entry[field_name] = self._infer_scalar_or_simple_field(
                        key=field_name,
                        prop_schema=field_schema,
                        snap=snap,
                        item_title=title,
                        item_url=url,
                        is_list_item=True,
                    )
                items.append(entry)

        return items

    def _map_table_rows(
        self,
        snap: DOMSnapshot,
        item_props: dict[str, Any],
        *,
        required_fields: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        required = required_fields or set()
        mapped: list[dict[str, Any]] = []
        for table in snap.tables:
            for row in table:
                norm_row = {re.sub(r"[^a-z0-9]", "", k.lower()): v for k, v in row.items()}
                entry: dict[str, Any] = {}
                matched_any = False
                for field_name, field_schema in item_props.items():
                    if not isinstance(field_schema, dict):
                        continue
                    norm_field = re.sub(r"[^a-z0-9]", "", field_name.lower())
                    raw_val: str | None = None
                    for col_key, col_val in norm_row.items():
                        if col_key == norm_field or norm_field in col_key or col_key in norm_field:
                            raw_val = col_val
                            matched_any = True
                            break
                    if raw_val is not None:
                        entry[field_name] = self._coerce_cell_value(raw_val, field_schema)
                    else:
                        entry[field_name] = self._infer_scalar_or_simple_field(
                            key=field_name,
                            prop_schema=field_schema,
                            snap=snap,
                            item_title=next(iter(row.values()), snap.title),
                            item_url=snap.url,
                            is_list_item=True,
                        )
                if not matched_any:
                    continue
                # Skip spacer/sub-header rows where required string fields are empty
                if any(
                    isinstance(entry.get(req), str) and not entry[req].strip()
                    for req in required
                ):
                    continue
                mapped.append(entry)
        return mapped

    def _map_cards(self, snap: DOMSnapshot, item_props: dict[str, Any]) -> list[dict[str, Any]]:
        mapped: list[dict[str, Any]] = []
        for card in snap.cards[:50]:
            card_text = card.get("text") or ""
            card_title = card.get("title") or card_text[:120]
            card_url = card.get("url") or snap.url
            card_author = card.get("author")
            entry: dict[str, Any] = {}
            for field_name, field_schema in item_props.items():
                if not isinstance(field_schema, dict):
                    continue
                lowered = field_name.lower()
                prop_type = field_schema.get("type")
                nullable = bool(field_schema.get("nullable"))
                if prop_type == "string":
                    if any(tok in lowered for tok in ("author", "byline", "company", "seller")):
                        entry[field_name] = card_author if card_author else (None if nullable else "")
                    elif any(tok in lowered for tok in ("quote", "text", "body", "desc", "summary", "content")):
                        entry[field_name] = card_text
                    elif any(tok in lowered for tok in ("url", "link", "href")):
                        entry[field_name] = card_url
                    elif any(tok in lowered for tok in ("title", "name", "heading")):
                        entry[field_name] = card_title
                    else:
                        entry[field_name] = self._infer_scalar_or_simple_field(
                            key=field_name,
                            prop_schema=field_schema,
                            snap=snap,
                            item_title=card_title,
                            item_url=card_url,
                            is_list_item=True,
                        )
                elif prop_type in {"number", "integer"} and any(tok in lowered for tok in ("price", "cost", "amount", "salary", "fee")):
                    m = self._PRICE_RE.search(card_text)
                    if m:
                        num = float(m.group(1).replace(",", ""))
                        entry[field_name] = int(round(num)) if prop_type == "integer" else num
                    else:
                        entry[field_name] = None if nullable else 0
                else:
                    entry[field_name] = self._infer_scalar_or_simple_field(
                        key=field_name,
                        prop_schema=field_schema,
                        snap=snap,
                        item_title=card_title,
                        item_url=card_url,
                        is_list_item=True,
                    )
            mapped.append(entry)
        return mapped

    def _coerce_cell_value(self, raw_val: str, field_schema: dict[str, Any]) -> Any:
        prop_type = field_schema.get("type")
        nullable = bool(field_schema.get("nullable"))
        cleaned = raw_val.strip()
        if not cleaned:
            return None if nullable else ("" if prop_type == "string" else 0)
        if prop_type == "number":
            m = re.search(r"-?\d+(?:,\d{3})*(?:\.\d+)?", cleaned)
            return float(m.group(0).replace(",", "")) if m else (None if nullable else 0.0)
        if prop_type == "integer":
            m = re.search(r"-?\d+(?:,\d{3})*", cleaned)
            return int(m.group(0).replace(",", "")) if m else (None if nullable else 0)
        if prop_type == "boolean":
            return cleaned.lower() in {"true", "yes", "1", "included", "✓"}
        return cleaned

    def _discover_candidates(self, snap: DOMSnapshot, *, relevance_terms: set[str]) -> list[dict[str, str]]:
        candidates: list[dict[str, str]] = []
        seen_titles: set[str] = set()
        base_host = urlparse(snap.url).netloc.lower()

        # First pass: same-host links matching goal/schema terms
        for link in snap.links:
            text = link["text"].strip()
            href = link["url"]
            if len(text) < 4 or len(text) > 160:
                continue
            link_host = urlparse(href).netloc.lower()
            if base_host and link_host and link_host != base_host and not link_host.endswith(f".{base_host}"):
                continue
            haystack = f"{text} {href}".lower()
            if relevance_terms and not any(term in haystack for term in relevance_terms):
                continue
            lowered = text.lower()
            if lowered in seen_titles:
                continue
            seen_titles.add(lowered)
            candidates.append({"title": text, "url": href})

        # Second pass: headings matching relevance terms
        if not candidates and relevance_terms:
            for heading in snap.headings:
                lowered = heading.lower()
                if len(heading) >= 4 and lowered not in seen_titles and any(term in lowered for term in relevance_terms):
                    seen_titles.add(lowered)
                    candidates.append({"title": heading, "url": snap.url})

        # Third pass: any same-host content links if page looks like a listing
        if not candidates and len(snap.links) <= 40:
            for link in snap.links:
                text = link["text"].strip()
                href = link["url"]
                if len(text) < 6 or len(text) > 140:
                    continue
                link_host = urlparse(href).netloc.lower()
                if base_host and link_host == base_host and text.lower() not in seen_titles:
                    seen_titles.add(text.lower())
                    candidates.append({"title": text, "url": href})

        return candidates

    def _infer_scalar_or_simple_field(
        self,
        *,
        key: str,
        prop_schema: dict[str, Any],
        snap: DOMSnapshot,
        item_title: str,
        item_url: str,
        is_list_item: bool = False,
    ) -> Any:
        prop_type = prop_schema.get("type")
        nullable = bool(prop_schema.get("nullable"))
        lowered = key.lower()
        combined = f"{snap.title}\n{snap.meta_description or ''}\n{snap.text_content}"

        # For list items, candidate title/url take precedence over page-level JSON-LD metadata
        if is_list_item and prop_type == "string":
            if any(tok in lowered for tok in ("url", "link", "href")):
                return item_url
            if any(tok in lowered for tok in ("title", "name", "heading")):
                return item_title or snap.title or snap.url

        # Check JSON-LD exact match for page-level or non-title fields
        for ld in snap.json_ld:
            if key in ld and ld[key] is not None:
                val = ld[key]
                if prop_type == "string" and isinstance(val, str):
                    return val
                if prop_type in {"number", "integer"} and isinstance(val, (int, float)) and not isinstance(val, bool):
                    return int(val) if prop_type == "integer" else float(val)

        if prop_type == "string":
            if prop_schema.get("format") == "date" or any(tok in lowered for tok in ("date", "deadline", "due", "published")):
                found_date = self._find_date(combined)
                return found_date if found_date is not None else (None if nullable else "")
            if any(tok in lowered for tok in ("url", "link", "href")):
                return item_url
            if any(tok in lowered for tok in ("title", "name", "heading")):
                return item_title or snap.title or snap.url
            if "email" in lowered:
                email_match = self._EMAIL_RE.search(combined)
                return email_match.group(0) if email_match else (None if nullable else "")
            if any(tok in lowered for tok in ("summary", "desc", "text", "excerpt", "content")):
                return snap.meta_description or snap.text_content[:500]
            if "enum" in prop_schema and prop_schema["enum"]:
                lower_combined = combined.lower()
                for opt in prop_schema["enum"]:
                    if opt.lower() in lower_combined:
                        return opt
                return None if nullable else prop_schema["enum"][0]
            return None if nullable else ""

        if prop_type in {"number", "integer"}:
            if any(tok in lowered for tok in ("price", "cost", "amount", "salary", "fee")):
                price_match = self._PRICE_RE.search(combined)
                if price_match:
                    num = float(price_match.group(1).replace(",", ""))
                    return int(round(num)) if prop_type == "integer" else num
            # Generic numeric extraction matching the field name stem (e.g., gpa_required -> "gpa ... 3.2")
            stem = lowered.split("_")[0]
            if len(stem) >= 3:
                pattern = re.compile(rf"\b{re.escape(stem)}\D{{0,18}}(\d+(?:\.\d{{1,2}})?)", re.IGNORECASE)
                match = pattern.search(combined)
                if match:
                    num = float(match.group(1))
                    return int(round(num)) if prop_type == "integer" else num
            return None if nullable else 0

        if prop_type == "boolean":
            phrase = lowered.replace("_", " ")
            if phrase in combined.lower():
                return True
            return None if nullable else False

        if prop_type == "array":
            if "heading" in lowered:
                return snap.headings[:20]
            if "link" in lowered or "url" in lowered:
                return [lnk["url"] for lnk in snap.links[:20]]
            return []

        if prop_type == "object":
            return {}

        return None

    def _extract_goal_terms(self, goal: str) -> set[str]:
        tokens = re.findall(r"[a-zA-Z]{4,}", goal.lower())
        terms: set[str] = set()
        for tok in tokens:
            if tok in STOPWORDS:
                continue
            terms.add(tok)
            if tok.endswith("s") and len(tok) > 4:
                terms.add(tok[:-1])
        return terms

    def _find_date(self, text: str) -> str | None:
        iso = self._ISO_DATE_RE.search(text)
        if iso:
            return iso.group(1)
        long_match = self._LONG_DATE_RE.search(text)
        if long_match:
            raw = long_match.group(1).replace(",", "")
            for fmt in ("%d %B %Y", "%B %d %Y"):
                try:
                    return datetime.strptime(raw, fmt).date().isoformat()
                except ValueError:
                    continue
        return None
