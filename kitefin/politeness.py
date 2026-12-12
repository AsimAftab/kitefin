from __future__ import annotations

import asyncio
from dataclasses import dataclass
import logging
import random
import re
import time
from urllib.parse import urlparse
from urllib.robotparser import RobotFileParser
import xml.etree.ElementTree as ET

import httpx
from pydantic import BaseModel, Field

from kitefin.exceptions import KitefinError

logger = logging.getLogger(__name__)

SITEMAP_LINE_RE = re.compile(r"^\s*sitemap:\s*(\S+)", re.IGNORECASE | re.MULTILINE)
CRAWL_DELAY_RE = re.compile(r"^\s*crawl-delay:\s*([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE | re.MULTILINE)


class RobotsDisallowedError(KitefinError):
    """Raised when a URL is disallowed by the target site's robots.txt policy."""

    def __init__(self, url: str) -> None:
        super().__init__(
            f"Navigation to '{url}' is disallowed by robots.txt",
            code="ROBOTS_DISALLOWED",
            category="AGENT_FAILURE",
        )


class PolitenessConfig(BaseModel):
    """Controls respectful per-domain pacing, robots.txt compliance, and jitter."""

    respect_robots_txt: bool = False
    user_agent_token: str = "*"
    min_delay_seconds: float = Field(default=0.0, ge=0.0, le=60.0)
    jitter_seconds: float = Field(default=0.0, ge=0.0, le=30.0)
    max_concurrency_per_domain: int = Field(default=2, ge=1, le=20)
    robots_cache_ttl_seconds: int = Field(default=3600, ge=60, le=86400)


@dataclass(slots=True)
class _CachedRobots:
    parser: RobotFileParser
    sitemaps: list[str]
    crawl_delay_seconds: float | None
    fetched_at: float


class DomainPolitenessManager:
    """Coordinates per-host request spacing, Retry-After backoff, robots.txt compliance, and sitemap discovery."""

    def __init__(
        self,
        config: PolitenessConfig | None = None,
        *,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.config = config or PolitenessConfig()
        self._transport = http_transport
        self._robots_cache: dict[str, _CachedRobots] = {}
        self._next_allowed_at: dict[str, float] = {}
        self._host_locks: dict[str, asyncio.Lock] = {}
        self._host_semaphores: dict[str, asyncio.Semaphore] = {}

    def _origin(self, url: str) -> str:
        parsed = urlparse(url)
        return f"{parsed.scheme}://{parsed.netloc}".lower()

    def _host(self, url: str) -> str:
        return (urlparse(url).hostname or "").lower()

    def _get_host_lock(self, host: str) -> asyncio.Lock:
        lock = self._host_locks.get(host)
        if lock is None:
            lock = asyncio.Lock()
            self._host_locks[host] = lock
        return lock

    def get_host_semaphore(self, url: str) -> asyncio.Semaphore:
        host = self._host(url)
        sem = self._host_semaphores.get(host)
        if sem is None:
            sem = asyncio.Semaphore(self.config.max_concurrency_per_domain)
            self._host_semaphores[host] = sem
        return sem

    def record_retry_after(self, url: str, retry_after_seconds: float) -> None:
        """Respect a server's Retry-After header across subsequent requests to the same host."""
        host = self._host(url)
        if not host or retry_after_seconds <= 0:
            return
        until = time.monotonic() + min(retry_after_seconds, 300.0)
        current = self._next_allowed_at.get(host, 0.0)
        if until > current:
            self._next_allowed_at[host] = until

    async def check_and_wait(
        self,
        url: str,
        *,
        respect_robots_override: bool | None = None,
        min_delay_override: float | None = None,
        jitter_override: float | None = None,
    ) -> None:
        """Check robots.txt (if enabled) and sleep politely to honor per-domain pacing & Crawl-delay."""
        host = self._host(url)
        if not host:
            return

        enforce_robots = (
            respect_robots_override
            if respect_robots_override is not None
            else self.config.respect_robots_txt
        )
        crawl_delay = 0.0
        if enforce_robots:
            cached = await self._get_robots(url)
            if cached is not None:
                if not cached.parser.can_fetch(self.config.user_agent_token, url):
                    raise RobotsDisallowedError(url)
                raw_delay = cached.parser.crawl_delay(self.config.user_agent_token)
                if raw_delay is None:
                    raw_delay = cached.crawl_delay_seconds
                if raw_delay is not None:
                    try:
                        crawl_delay = max(0.0, min(float(raw_delay), 30.0))
                    except (TypeError, ValueError):
                        crawl_delay = 0.0

        base_delay = (
            min_delay_override if min_delay_override is not None else self.config.min_delay_seconds
        )
        jitter = jitter_override if jitter_override is not None else self.config.jitter_seconds
        effective_delay = max(base_delay, crawl_delay)

        lock = self._get_host_lock(host)
        async with lock:
            now = time.monotonic()
            next_at = self._next_allowed_at.get(host, 0.0)
            wait_seconds = max(0.0, next_at - now)
            if wait_seconds > 0:
                await asyncio.sleep(wait_seconds)
            extra_jitter = random.uniform(0.0, jitter) if jitter > 0 else 0.0
            self._next_allowed_at[host] = time.monotonic() + effective_delay + extra_jitter

    async def discover_sitemap_urls(self, base_url: str, *, limit: int = 50) -> list[str]:
        """Discover canonical URLs from robots.txt Sitemap directives or /sitemap.xml."""
        origin = self._origin(base_url)
        sitemap_sources: list[str] = []
        cached = await self._get_robots(base_url)
        if cached and cached.sitemaps:
            sitemap_sources.extend(cached.sitemaps)
        default_sitemap = f"{origin}/sitemap.xml"
        if default_sitemap not in sitemap_sources:
            sitemap_sources.append(default_sitemap)

        discovered: list[str] = []
        seen: set[str] = set()
        client_kwargs = {"follow_redirects": True, "timeout": 10.0}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        async with httpx.AsyncClient(**client_kwargs) as client:
            for sm_url in sitemap_sources[:5]:
                if len(discovered) >= limit:
                    break
                await self._collect_sitemap_urls(client, sm_url, discovered, seen, limit=limit, depth=0)
        return discovered[:limit]

    async def _collect_sitemap_urls(
        self,
        client: httpx.AsyncClient,
        sitemap_url: str,
        discovered: list[str],
        seen: set[str],
        *,
        limit: int,
        depth: int,
    ) -> None:
        if depth > 1 or len(discovered) >= limit:
            return
        try:
            response = await client.get(sitemap_url)
            if response.status_code != 200:
                return
            root = ET.fromstring(response.text)
        except Exception:
            return

        tag_name = root.tag.lower()
        if tag_name.endswith("sitemapindex"):
            for child in root:
                if len(discovered) >= limit:
                    break
                for sub in child:
                    if sub.tag.lower().endswith("loc") and sub.text:
                        await self._collect_sitemap_urls(
                            client,
                            sub.text.strip(),
                            discovered,
                            seen,
                            limit=limit,
                            depth=depth + 1,
                        )
                        break
        elif tag_name.endswith("urlset"):
            for child in root:
                if len(discovered) >= limit:
                    break
                for sub in child:
                    if sub.tag.lower().endswith("loc") and sub.text:
                        loc = sub.text.strip()
                        if loc.startswith(("http://", "https://")) and loc not in seen:
                            seen.add(loc)
                            discovered.append(loc)
                        break

    async def _get_robots(self, url: str) -> _CachedRobots | None:
        origin = self._origin(url)
        now = time.monotonic()
        cached = self._robots_cache.get(origin)
        if cached is not None and (now - cached.fetched_at) < self.config.robots_cache_ttl_seconds:
            return cached

        robots_url = f"{origin}/robots.txt"
        parser = RobotFileParser()
        parser.set_url(robots_url)
        sitemaps: list[str] = []
        parsed_crawl_delay: float | None = None

        client_kwargs = {"follow_redirects": True, "timeout": 8.0}
        if self._transport is not None:
            client_kwargs["transport"] = self._transport

        try:
            async with httpx.AsyncClient(**client_kwargs) as client:
                resp = await client.get(robots_url)
                if resp.status_code == 200 and resp.text:
                    parser.parse(resp.text.splitlines())
                    sitemaps = [m.group(1).strip() for m in SITEMAP_LINE_RE.finditer(resp.text)]
                    delay_match = CRAWL_DELAY_RE.search(resp.text)
                    if delay_match:
                        try:
                            parsed_crawl_delay = float(delay_match.group(1))
                        except ValueError:
                            parsed_crawl_delay = None
                else:
                    parser.allow_all = True
        except Exception as exc:
            logger.debug("robots.txt unavailable for %s (%s); defaulting to allow", origin, exc)
            parser.allow_all = True

        entry = _CachedRobots(
            parser=parser,
            sitemaps=sitemaps,
            crawl_delay_seconds=parsed_crawl_delay,
            fetched_at=now,
        )
        self._robots_cache[origin] = entry
        return entry
