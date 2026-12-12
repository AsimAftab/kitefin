from __future__ import annotations

from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
import threading
from typing import Any

from fastapi.testclient import TestClient
import httpx
import pytest

from kitefin import (
    AgentConfig,
    AgentMode,
    BrowserProfile,
    CallableLLM,
    CaptureConfig,
    KitefinEngine,
    MultiLLMBackend,
    OllamaLLM,
    OpenAICompatibleLLM,
    RunRecord,
    RunRequest,
    RunStatus,
    RunStore,
    SecurityConfig,
    SecurityError,
    distill_html,
    is_bot_blocked,
)
from kitefin.models import utc_now
from kitefin.server import create_app


class _AdvancedSiteHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/anonymous-spa":
            # Zero id/name/aria-label attributes — relies entirely on live data-kf-id injection!
            self._send_html(
                """<!doctype html><html><head><title>Anonymous SPA</title></head><body>
                <main>
                  <h1>No-ID SPA</h1>
                  <div role="button" onclick="document.getElementById('res').textContent='ANON_CLICKED_OK'">
                    Reveal Secret Plan
                  </div>
                  <div id="res">HIDDEN</div>
                </main></body></html>"""
            )
            return

        if self.path == "/popup-and-dialog":
            self._send_html(
                """<!doctype html><html><head><title>Popups and Dialogs</title></head><body>
                <main>
                  <button onclick="this.parentElement.setAttribute('data-accepted','yes')">Accept All</button>
                  <a href="/new-tab-target" target="_blank">Open Details Tab</a>
                  <button id="alertbtn" onclick="alert('Blocking alert!'); document.getElementById('after').textContent='SURVIVED_ALERT';">
                    Trigger Alert
                  </button>
                  <div id="after">BEFORE</div>
                </main></body></html>"""
            )
            return

        if self.path == "/new-tab-target":
            self._send_html(
                """<!doctype html><html><head><title>Opened Detail Tab</title></head><body>
                <main><h1>Opened In New Tab</h1><p>DETAIL_PAYLOAD=TAB_SUCCESS_9001</p></main></body></html>"""
            )
            return

        if self.path == "/hover-and-delayed":
            self._send_html(
                """<!doctype html><html><head><title>Hover and Async</title></head><body>
                <main>
                  <div id="menu-trigger" onmouseenter="document.getElementById('hover-msg').textContent='HOVER_REVEALED'">
                    Hover Me
                  </div>
                  <div id="hover-msg">NO_HOVER</div>
                  <div id="delayed-box"></div>
                  <script>
                    setTimeout(() => {
                      const el = document.createElement('div');
                      el.className = 'async-ready';
                      el.textContent = 'ASYNC_SELECTOR_LOADED';
                      document.getElementById('delayed-box').appendChild(el);
                    }, 300);
                  </script>
                </main></body></html>"""
            )
            return

        if self.path == "/bot-gate":
            # Block lite mode (no DNT header), allow stealth mode (sets DNT: 1)
            if self.headers.get("DNT") == "1":
                self._send_html(
                    """<!doctype html><html><head><title>Protected Content</title></head><body>
                    <main><h1>Unlocked Content</h1><p>STEALTH_BYPASS_OK</p></main></body></html>"""
                )
            else:
                self._send_html(
                    """<!doctype html><html><head><title>Just a moment...</title></head><body>
                    <p>Checking your browser before accessing this site. Cloudflare Turnstile.</p></body></html>""",
                    status=403,
                )
            return

        if self.path == "/table":
            self._send_html(
                """<!doctype html><html><head><title>Pricing Matrix</title></head><body>
                <main>
                  <h1>Plans</h1>
                  <table>
                    <tr><th>Tier</th><th>Monthly</th></tr>
                    <tr><td>Starter</td><td>$19</td></tr>
                    <tr><td>Scale</td><td>$99</td></tr>
                  </table>
                </main></body></html>"""
            )
            return

        self.send_response(404)
        self.end_headers()

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture(scope="module")
def advanced_site() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _AdvancedSiteHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_real_chrome_anonymous_dom_tagging_and_click(advanced_site: str) -> None:
    """Proves live data-kf-id tagging clicks anonymous role=button elements with zero id/name attributes."""
    step = {"i": 0}

    def llm(sys_p: str, user_p: str, temp: float, as_json: bool) -> str:
        step["i"] += 1
        if step["i"] == 1:
            return json.dumps({"action": "click", "purpose": "Click anonymous div button", "element_index": 0})
        assert "ANON_CLICKED_OK" in user_p
        return json.dumps({"action": "finish", "purpose": "Done", "result": {"status": "ANON_CLICKED_OK"}})

    engine = KitefinEngine(llm=CallableLLM(llm, provider_name="anon-test"), use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{advanced_site}/anonymous-spa",
            goal="Click the reveal button and read result",
            agent_config=AgentConfig(max_steps=4, auto_dismiss_popups=False),
        )
    )
    assert record.status == RunStatus.COMPLETED
    assert record.result == {"status": "ANON_CLICKED_OK"}


@pytest.mark.asyncio
async def test_real_chrome_dialog_dismissal_and_new_tab_switching(advanced_site: str) -> None:
    """Proves unexpected alert() doesn't hang browser AND target=_blank opens and switches to new tab."""
    step = {"i": 0}

    def llm(sys_p: str, user_p: str, temp: float, as_json: bool) -> str:
        step["i"] += 1
        if step["i"] == 1:
            return json.dumps({"action": "click", "purpose": "Trigger alert", "selector": "#alertbtn"})
        if step["i"] == 2:
            assert "SURVIVED_ALERT" in user_p
            return json.dumps({"action": "click", "purpose": "Open new tab link", "selector": 'a[target="_blank"]'})
        assert "TAB_SUCCESS_9001" in user_p
        return json.dumps({"action": "finish", "purpose": "Read new tab", "result": {"code": "TAB_SUCCESS_9001"}})

    engine = KitefinEngine(llm=CallableLLM(llm, provider_name="tab-test"), use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{advanced_site}/popup-and-dialog",
            goal="Survive alert and read new tab payload",
            agent_config=AgentConfig(max_steps=5),
        )
    )
    assert record.status == RunStatus.COMPLETED
    assert record.result == {"code": "TAB_SUCCESS_9001"}


@pytest.mark.asyncio
async def test_real_chrome_hover_and_wait_for_selector(advanced_site: str) -> None:
    """Proves hover action reveals hidden content and wait_for_selector waits for async SPA nodes."""
    step = {"i": 0}

    def llm(sys_p: str, user_p: str, temp: float, as_json: bool) -> str:
        step["i"] += 1
        if step["i"] == 1:
            return json.dumps({"action": "hover", "purpose": "Hover trigger", "selector": "#menu-trigger"})
        if step["i"] == 2:
            assert "HOVER_REVEALED" in user_p
            return json.dumps({"action": "wait_for_selector", "purpose": "Wait for async node", "selector": ".async-ready"})
        assert "ASYNC_SELECTOR_LOADED" in user_p
        return json.dumps({"action": "finish", "purpose": "Done", "result": {"hover": True, "async": True}})

    engine = KitefinEngine(llm=CallableLLM(llm, provider_name="hover-test"), use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{advanced_site}/hover-and-delayed",
            goal="Hover trigger and wait for async box",
            agent_config=AgentConfig(max_steps=5),
        )
    )
    assert record.status == RunStatus.COMPLETED
    assert record.result == {"hover": True, "async": True}


@pytest.mark.asyncio
async def test_real_chrome_auto_stealth_escalation_and_video_recording(advanced_site: str) -> None:
    """Proves lite -> stealth automatic escalation on 403 Cloudflare challenge AND real .webm video recording."""
    engine = KitefinEngine(
        llm=None,
        use_browser=True,
        headless=True,
        public_base_url="http://testserver",
    )
    record = await engine.run(
        RunRequest(
            url=f"{advanced_site}/bot-gate",
            goal="Read protected content",
            browser_profile=BrowserProfile.LITE,
            agent_config=AgentConfig(max_steps=1, follow_links=False, auto_stealth_fallback=True),
            capture_config=CaptureConfig(recording=True, screenshots=True),
        )
    )
    assert record.status == RunStatus.COMPLETED
    assert record.browser_profile == BrowserProfile.STEALTH
    assert "STEALTH_BYPASS_OK" in (record.result or {}).get("summary", "")
    assert record.video_url == f"http://testserver/v1/runs/{record.run_id}/video"
    video_bytes = engine.get_run_video(record.run_id)
    assert video_bytes is not None and len(video_bytes) > 500


@pytest.mark.asyncio
async def test_security_config_blocks_private_networks_and_disallowed_domains() -> None:
    sec = SecurityConfig(allow_private_networks=False, allowed_domains=["example.com"])
    engine = KitefinEngine(security_config=sec, use_browser=False)

    with pytest.raises(SecurityError):
        await engine.run(RunRequest(url="http://127.0.0.1:8000/admin", goal="SSRF check"))
    with pytest.raises(SecurityError):
        await engine.run(RunRequest(url="http://169.254.169.254/latest/meta-data/", goal="Metadata check"))
    with pytest.raises(SecurityError):
        await engine.run(RunRequest(url="https://evil.org/steal", goal="Disallowed domain"))

    # Server returns 403 for blocked URL
    app = create_app(engine)
    with TestClient(app) as client:
        resp = client.post("/v1/automation/run", json={"url": "http://127.0.0.1:8000/", "goal": "Blocked"})
        assert resp.status_code == 403


@pytest.mark.asyncio
async def test_multi_llm_failover_retries_and_multimodal_vision_payload() -> None:
    attempts = {"primary": 0}
    seen_vision_payload: dict[str, Any] = {}

    def flaky_handler(request: httpx.Request) -> httpx.Response:
        attempts["primary"] += 1
        return httpx.Response(503, text="Service unavailable")

    def healthy_vision_handler(request: httpx.Request) -> httpx.Response:
        seen_vision_payload.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(
            200,
            json={"choices": [{"message": {"content": '{"action":"finish","result":{"ok":true}}'}}]},
        )

    primary = OpenAICompatibleLLM(
        api_key="k1",
        provider_name="primary",
        max_retries=1,
        transport=httpx.MockTransport(flaky_handler),
    )
    secondary = OpenAICompatibleLLM(
        api_key="k2",
        provider_name="secondary",
        vision_enabled=True,
        transport=httpx.MockTransport(healthy_vision_handler),
    )
    multi = MultiLLMBackend([primary, secondary])
    assert multi.supports_vision is True

    result = await multi.complete_json("sys", "user", image_bytes=b"\x89PNG\r\n\x1a\nFAKEPNG")
    assert result == {"action": "finish", "result": {"ok": True}}
    assert attempts["primary"] == 2  # initial + 1 retry before failover
    user_msg_content = seen_vision_payload["messages"][1]["content"]
    assert isinstance(user_msg_content, list)
    assert user_msg_content[1]["type"] == "image_url"
    assert user_msg_content[1]["image_url"]["url"].startswith("data:image/png;base64,")

    # Also verify Ollama vision payload shape
    ollama_seen: dict[str, Any] = {}

    def ollama_handler(request: httpx.Request) -> httpx.Response:
        ollama_seen.update(json.loads(request.content.decode("utf-8")))
        return httpx.Response(200, json={"message": {"content": '{"ok": true}'}})

    ollama = OllamaLLM(vision_enabled=True, transport=httpx.MockTransport(ollama_handler))
    assert await ollama.complete_json("sys", "usr", image_bytes=b"PNGDATA") == {"ok": True}
    assert "images" in ollama_seen["messages"][1]


def test_sqlite_run_store_persistence_crash_recovery_and_pruning(tmp_path: Path) -> None:
    store1 = RunStore(storage_dir=tmp_path)
    done_rec = RunRecord(
        run_id="run_done_old",
        status=RunStatus.COMPLETED,
        url="https://example.com",
        goal="old finished run",
        created_at=utc_now() - timedelta(hours=200),
        result={"ok": True},
    )
    inflight_rec = RunRecord(
        run_id="run_crashed",
        status=RunStatus.RUNNING,
        url="https://example.com",
        goal="interrupted run",
    )
    store1.save(done_rec)
    store1.save(inflight_rec)

    # Simulate process restart by instantiating a brand new RunStore on the same directory
    store2 = RunStore(storage_dir=tmp_path)
    loaded_done = store2.get("run_done_old")
    assert loaded_done is not None and loaded_done.status == RunStatus.COMPLETED
    loaded_crashed = store2.get("run_crashed")
    assert loaded_crashed is not None
    assert loaded_crashed.status == RunStatus.FAILED
    assert loaded_crashed.error is not None and loaded_crashed.error.code == "SERVER_RESTARTED"

    # Prune runs older than 168h (7 days)
    removed = store2.prune_old_runs(max_age_hours=168.0)
    assert removed == 1
    assert store2.get("run_done_old") is None
    assert store2.get("run_crashed") is not None


def test_markdown_table_distillation_and_bot_detection() -> None:
    html = "<html><body><main><table><tr><th>Plan</th><th>Price</th></tr><tr><td>Pro</td><td>$49</td></tr></table></main></body></html>"
    snap = distill_html(html, "https://example.com")
    assert "| Plan | Price |" in snap.text_content
    assert "| Pro | $49 |" in snap.text_content
    assert is_bot_blocked(403, "<html><title>Just a moment...</title>Cloudflare</html>") is True
    assert is_bot_blocked(200, "<html><title>Welcome</title><p>Normal content</p></html>") is False
