from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import re
import threading
import time
from typing import Any

import pytest

from kitefin import (
    AgentConfig,
    DomainPolitenessManager,
    KitefinEngine,
    PolitenessConfig,
    ProfileStore,
    RunRequest,
    RunStatus,
    build_matching_user_agent,
    open_profile_session,
)


class _HygieneTestHandler(BaseHTTPRequestHandler):
    seen_user_agents: list[str] = []

    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        ua = self.headers.get("User-Agent", "")
        self.__class__.seen_user_agents.append(ua)
        host = self.headers.get("Host", "127.0.0.1")

        if self.path == "/robots.txt":
            body = (
                "User-agent: *\n"
                "Disallow: /private/\n"
                "Crawl-delay: 0.2\n"
                f"Sitemap: http://{host}/sitemap.xml\n"
            )
            self._send_text(body, "text/plain")
            return

        if self.path == "/sitemap.xml":
            body = f"""<?xml version="1.0" encoding="UTF-8"?>
            <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
              <url><loc>http://{host}/docs/page-a</loc></url>
              <url><loc>http://{host}/docs/page-b</loc></url>
            </urlset>"""
            self._send_text(body, "application/xml")
            return

        if self.path == "/ua-echo":
            self._send_text(
                f"<!doctype html><html><head><title>UA Echo</title></head><body><main><p>UA={ua}</p></main></body></html>",
                "text/html",
            )
            return

        if self.path == "/set-cookie":
            body = b"<html><body><main><h1>Session Ready</h1></main></body></html>"
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.send_header("Set-Cookie", "human_verified=yes; Path=/")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if self.path.startswith("/docs/"):
            slug = self.path.rsplit("/", 1)[1]
            self._send_text(
                f"<!doctype html><html><head><title>Doc {slug}</title></head><body><main><h1>Doc {slug}</h1><p>Content {slug}</p></main></body></html>",
                "text/html",
            )
            return

        if self.path == "/private/secret":
            self._send_text("<html><body><main><h1>Secret</h1></main></body></html>", "text/html")
            return

        self._send_text("<html><head><title>Home</title></head><body><main><h1>Home</h1></main></body></html>", "text/html")

    def _send_text(self, text: str, content_type: str) -> None:
        body = text.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", f"{content_type}; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def hygiene_site() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _HygieneTestHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_real_chrome_sends_matching_non_headless_user_agent(hygiene_site: str) -> None:
    _HygieneTestHandler.seen_user_agents.clear()
    engine = KitefinEngine(llm=None, use_browser=True, headless=True)
    rec = await engine.run(
        RunRequest(
            url=f"{hygiene_site}/ua-echo",
            goal="Inspect real Chrome UA",
            agent_config=AgentConfig(follow_links=False),
        )
    )
    assert rec.status == RunStatus.COMPLETED
    summary = (rec.result or {}).get("summary", "")
    assert "HeadlessChrome" not in summary
    match = re.search(r"Chrome/(\d+)\.0\.0\.0", summary)
    assert match is not None
    # Verify version matches real modern Chrome (not stale hardcoded 131 if newer Chrome is installed)
    assert int(match.group(1)) >= 131
    assert build_matching_user_agent("158.0.8127.109").find("Chrome/158.0.0.0") != -1


@pytest.mark.asyncio
async def test_robots_txt_enforcement_and_crawl_delay(hygiene_site: str) -> None:
    engine = KitefinEngine(
        llm=None,
        use_browser=False,
        politeness_config=PolitenessConfig(respect_robots_txt=True),
    )
    blocked = await engine.run(
        RunRequest(
            url=f"{hygiene_site}/private/secret",
            goal="Should be disallowed by robots.txt",
            agent_config=AgentConfig(follow_links=False),
        )
    )
    assert blocked.status == RunStatus.FAILED
    assert blocked.error is not None
    assert blocked.error.code == "ROBOTS_DISALLOWED"

    # Two allowed requests should honor Crawl-delay: 0.2s
    t0 = time.monotonic()
    r1 = await engine.run(RunRequest(url=f"{hygiene_site}/docs/page-a", goal="Read A", agent_config=AgentConfig(follow_links=False)))
    r2 = await engine.run(RunRequest(url=f"{hygiene_site}/docs/page-b", goal="Read B", agent_config=AgentConfig(follow_links=False)))
    elapsed = time.monotonic() - t0
    assert r1.status == RunStatus.COMPLETED and r2.status == RunStatus.COMPLETED
    assert elapsed >= 0.18


@pytest.mark.asyncio
async def test_sitemap_xml_discovery_crawls_canonical_urls(hygiene_site: str) -> None:
    engine = KitefinEngine(llm=None, use_browser=False)
    rec = await engine.run(
        RunRequest(
            url=f"{hygiene_site}/",
            goal="Discover pages via sitemap",
            agent_config=AgentConfig(use_sitemap=True, follow_links=False, max_pages=5, max_steps=6),
        )
    )
    assert rec.status == RunStatus.COMPLETED
    visited = (rec.result or {}).get("pages_visited", [])
    assert any(u.endswith("/docs/page-a") for u in visited)
    assert any(u.endswith("/docs/page-b") for u in visited)


@pytest.mark.asyncio
async def test_per_domain_pacing_and_retry_after() -> None:
    mgr = DomainPolitenessManager(PolitenessConfig(min_delay_seconds=0.15, jitter_seconds=0.05))
    t0 = time.monotonic()
    await mgr.check_and_wait("https://example.test/1")
    await mgr.check_and_wait("https://example.test/2")
    assert (time.monotonic() - t0) >= 0.14

    mgr.record_retry_after("https://example.test/3", 0.2)
    t1 = time.monotonic()
    await mgr.check_and_wait("https://example.test/3")
    assert (time.monotonic() - t1) >= 0.18


@pytest.mark.asyncio
async def test_open_profile_session_persists_cookies_to_profile_store(hygiene_site: str, tmp_path: Path) -> None:
    store = ProfileStore(storage_dir=tmp_path)
    prof = store.create_profile("human-session")
    updated = await open_profile_session(
        store,
        prof.profile_id,
        f"{hygiene_site}/set-cookie",
        headless=True,
        wait_fn=lambda: None,
    )
    assert updated.storage_state_path is not None
    state_text = Path(updated.storage_state_path).read_text(encoding="utf-8")
    assert "human_verified" in state_text
