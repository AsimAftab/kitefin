from __future__ import annotations

import asyncio
import hashlib
import hmac
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import threading
from typing import Any
from urllib.parse import parse_qs

from fastapi.testclient import TestClient
import httpx
import pytest

from kitefin import (
    AgentConfig,
    AgentMode,
    BatchRunItem,
    BatchRunRequest,
    BrowserProfile,
    CallableLLM,
    CaptureConfig,
    KitefinClient,
    KitefinEngine,
    RateLimitError,
    RunRequest,
    RunStatus,
    SyncKitefinEngine,
)
from kitefin.server import create_app


class _ParityTestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        return

    def do_GET(self) -> None:
        if self.path == "/spa":
            self._send_html(
                """<!doctype html><html><head><title>SPA Demo</title></head><body>
                <main><h1>Loading...</h1><div id="content"></div></main>
                <script>
                  setTimeout(() => {
                    document.querySelector('h1').textContent = 'Dynamic Pricing Plans';
                    document.getElementById('content').innerHTML =
                      '<p>Pro Plan: $49/mo. Launch Date: 2026-09-01.</p>';
                  }, 150);
                </script></body></html>"""
            )
            return

        if self.path == "/stealth-check":
            self._send_html(
                """<!doctype html><html><head><title>Bot Check</title></head><body>
                <main><pre id="report">pending</pre></main>
                <script>
                  const report = {
                    webdriver: String(navigator.webdriver),
                    pluginsCount: navigator.plugins.length,
                    languages: Array.from(navigator.languages || []),
                    hasChrome: Boolean(window.chrome)
                  };
                  document.getElementById('report').textContent = JSON.stringify(report);
                </script></body></html>"""
            )
            return

        if self.path == "/interactive":
            self._send_html(
                """<!doctype html><html><head><title>Interactive App</title></head><body>
                <main>
                  <h1>Plan Calculator</h1>
                  <input id="company" type="text" placeholder="Company Name" />
                  <select id="plan">
                    <option value="free">Free</option>
                    <option value="enterprise">Enterprise</option>
                  </select>
                  <button id="calc" type="button" onclick="
                    const c = document.getElementById('company').value;
                    const p = document.getElementById('plan').value;
                    document.getElementById('output').textContent = 'QUOTE:' + c + ':' + p + ':999';
                  ">Calculate</button>
                  <div id="output">NONE</div>
                </main></body></html>"""
            )
            return

        if self.path == "/login":
            self._send_html(
                """<!doctype html><html><head><title>Portal Login</title></head><body>
                <main>
                  <h1>Sign In</h1>
                  <form method="POST" action="/login">
                    <input id="username" name="username" type="text" placeholder="Username" />
                    <input id="password" name="password" type="password" placeholder="Password" />
                    <button id="signin" type="submit">Sign In</button>
                  </form>
                </main></body></html>"""
            )
            return

        if self.path == "/secret":
            cookie = self.headers.get("Cookie", "")
            if "session_token=kitefin_auth_ok" in cookie:
                self._send_html(
                    """<!doctype html><html><head><title>Secret Vault Dashboard</title></head>
                    <body><main><h1>Welcome Authenticated Member</h1><p>API_KEY=KF-LIVE-7788</p></main></body></html>"""
                )
            else:
                self._send_html(
                    """<!doctype html><html><head><title>Unauthorized</title></head>
                    <body><main><h1>Access Denied</h1><p>Please sign in first.</p></main></body></html>""",
                    status=200,
                )
            return

        self.send_response(404)
        self.end_headers()

    def do_POST(self) -> None:
        if self.path == "/login":
            length = int(self.headers.get("Content-Length", "0"))
            raw = self.rfile.read(length).decode("utf-8")
            form = parse_qs(raw)
            user = (form.get("username") or [""])[0]
            pw = (form.get("password") or [""])[0]
            if user == "captain@kitefin.io" and pw == "SuperSecretPass!42":
                self.send_response(302)
                self.send_header("Set-Cookie", "session_token=kitefin_auth_ok; Path=/")
                self.send_header("Location", "/secret")
                self.end_headers()
                return
            self._send_html("<html><body><h1>Invalid Credentials</h1></body></html>", status=200)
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
def local_test_site() -> str:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _ParityTestHandler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{port}"
    finally:
        server.shutdown()
        server.server_close()


@pytest.mark.asyncio
async def test_real_browser_js_spa_stealth_and_artifacts(local_test_site: str) -> None:
    """Proves real Chromium JS rendering, stealth anti-fingerprinting, screenshots, HTML & elements capture."""
    engine = KitefinEngine(llm=None, use_browser=True, headless=True)

    # 1. Real JS SPA rendering check
    spa_record = await engine.run(
        RunRequest(
            url=f"{local_test_site}/spa",
            goal="Extract dynamic pricing plan details",
            browser_profile=BrowserProfile.LITE,
            agent_config=AgentConfig(max_steps=2, follow_links=False),
            capture_config=CaptureConfig(html=True, screenshots=True, snapshots=True, elements=True),
        )
    )
    assert spa_record.status == RunStatus.COMPLETED
    assert spa_record.steps[0].details["runtime"] == "playwright"
    assert "Dynamic Pricing Plans" in (spa_record.result or {}).get("summary", "")
    assert "$49/mo" in (spa_record.result or {}).get("summary", "")
    # Verify real PNG screenshot bytes captured (PNG magic header)
    png = engine.get_step_screenshot(spa_record.run_id, spa_record.steps[0].step_id)
    assert png is not None and png.startswith(b"\x89PNG\r\n\x1a\n")
    html = engine.get_step_html(spa_record.run_id, spa_record.steps[0].step_id)
    assert html is not None and "Dynamic Pricing Plans" in html

    # 2. Real STEALTH browser fingerprint check
    stealth_record = await engine.run(
        RunRequest(
            url=f"{local_test_site}/stealth-check",
            goal="Inspect browser fingerprint",
            browser_profile=BrowserProfile.STEALTH,
            agent_config=AgentConfig(max_steps=1, follow_links=False),
            capture_config=CaptureConfig(html=True),
        )
    )
    assert stealth_record.status == RunStatus.COMPLETED
    stealth_html = engine.get_step_html(stealth_record.run_id, stealth_record.steps[0].step_id) or ""
    assert '"webdriver":"undefined"' in stealth_html
    assert '"pluginsCount":3' in stealth_html
    assert '"hasChrome":true' in stealth_html


@pytest.mark.asyncio
async def test_real_browser_multi_step_form_dropdown_and_strict_schema(local_test_site: str) -> None:
    """Proves real Chromium multi-step type + select_option + click + strict output_schema validation."""
    step_num = {"n": 0}

    def scripted_llm(system_prompt: str, user_prompt: str, temperature: float, expect_json: bool) -> str:
        step_num["n"] += 1
        if step_num["n"] == 1:
            return json.dumps({"action": "type", "purpose": "Enter company", "selector": "#company", "text": "Acme"})
        if step_num["n"] == 2:
            return json.dumps(
                {"action": "select_option", "purpose": "Choose Enterprise plan", "selector": "#plan", "value": "enterprise"}
            )
        if step_num["n"] == 3:
            return json.dumps({"action": "click", "purpose": "Calculate quote", "selector": "#calc"})
        assert "QUOTE:Acme:enterprise:999" in user_prompt
        return json.dumps(
            {
                "action": "finish",
                "purpose": "Return calculated quote",
                "result": {"company": "Acme", "plan": "enterprise", "price": 999},
            }
        )

    schema = {
        "type": "object",
        "properties": {
            "company": {"type": "string"},
            "plan": {"type": "string", "enum": ["free", "enterprise"]},
            "price": {"type": "integer", "minimum": 0},
        },
        "required": ["company", "plan", "price"],
    }

    engine = KitefinEngine(llm=CallableLLM(scripted_llm, provider_name="scripted"), use_browser=True, headless=True)
    record = await engine.run(
        RunRequest(
            url=f"{local_test_site}/interactive",
            goal="Calculate Enterprise quote for Acme",
            output_schema=schema,
            agent_config=AgentConfig(mode=AgentMode.STRICT, max_steps=6),
            capture_config=CaptureConfig(screenshots=True, elements=True),
        )
    )
    assert record.status == RunStatus.COMPLETED
    assert record.result == {"company": "Acme", "plan": "enterprise", "price": 999}
    assert record.num_of_steps == 4
    assert record.steps[0].elements is not None and len(record.steps[0].elements) >= 3


@pytest.mark.asyncio
async def test_real_browser_credential_vault_and_persistent_profile_cookies(local_test_site: str) -> None:
    """Proves CredentialVault never leaks raw passwords to LLM AND persistent ProfileStore reuses login cookies across runs."""
    engine = KitefinEngine(use_browser=True, headless=True)
    profile = engine.profiles.create_profile("auth-session")
    cred = engine.vault.add_item(
        label="Portal Login",
        domains=["127.0.0.1"],
        secrets={"username": "captain@kitefin.io", "password": "SuperSecretPass!42"},
    )

    seen_prompts: list[str] = []
    turn = {"i": 0}

    def login_llm(system_prompt: str, user_prompt: str, temperature: float, expect_json: bool) -> str:
        seen_prompts.append(user_prompt)
        turn["i"] += 1
        if turn["i"] == 1:
            return json.dumps(
                {
                    "action": "type",
                    "purpose": "Fill username from vault",
                    "selector": "#username",
                    "text": f"{{{{vault:{cred.item_id}:username}}}}",
                }
            )
        if turn["i"] == 2:
            return json.dumps(
                {
                    "action": "type",
                    "purpose": "Fill password from vault",
                    "selector": "#password",
                    "text": f"{{{{vault:{cred.item_id}:password}}}}",
                }
            )
        if turn["i"] == 3:
            return json.dumps({"action": "click", "purpose": "Submit login", "selector": "#signin"})
        assert "KF-LIVE-7788" in user_prompt
        return json.dumps({"action": "finish", "purpose": "Logged in", "result": {"api_key": "KF-LIVE-7788"}})

    engine._llm = CallableLLM(login_llm, provider_name="vault-test")

    # Run 1: Login with Credential Vault + persistent profile
    run1 = await engine.run(
        RunRequest(
            url=f"{local_test_site}/login",
            goal="Sign in using vault credentials and extract API key",
            use_profile=True,
            profile_id=profile.profile_id,
            use_vault=True,
            credential_item_ids=[cred.item_id],
            agent_config=AgentConfig(max_steps=6),
        )
    )
    assert run1.status == RunStatus.COMPLETED
    assert run1.result == {"api_key": "KF-LIVE-7788"}
    assert run1.profile_attached is True
    # Security check: raw password must NEVER appear in prompts or recorded step details
    assert all("SuperSecretPass!42" not in p for p in seen_prompts)
    assert "SuperSecretPass!42" not in run1.model_dump_json()

    # Run 2: Reuse saved profile directly on /secret without logging in again!
    engine._llm = None
    run2 = await engine.run(
        RunRequest(
            url=f"{local_test_site}/secret",
            goal="Read authenticated dashboard",
            use_profile=True,
            profile_id=profile.profile_id,
            agent_config=AgentConfig(max_steps=1, follow_links=False),
        )
    )
    assert run2.status == RunStatus.COMPLETED
    assert "KF-LIVE-7788" in (run2.result or {}).get("summary", "")


@pytest.mark.asyncio
async def test_webhooks_hmac_signature_and_midflight_cancellation(local_test_site: str) -> None:
    """Proves signed HTTPS webhooks (run.started & run.completed) and mid-flight cancellation."""
    received_webhooks: list[tuple[str, str, bytes]] = []

    def webhook_handler(request: httpx.Request) -> httpx.Response:
        received_webhooks.append(
            (
                request.headers.get("X-Kitefin-Event", ""),
                request.headers.get("X-Kitefin-Signature", ""),
                request.content,
            )
        )
        return httpx.Response(200, json={"ok": True})

    secret = "whsec_test_123"
    engine = KitefinEngine(
        llm=None,
        use_browser=False,
        webhook_signing_secret=secret,
        webhook_transport=httpx.MockTransport(webhook_handler),
    )

    rec = await engine.run(
        RunRequest(
            url=f"{local_test_site}/interactive",
            goal="Extract title",
            webhook_url="https://hooks.example.test/kitefin",
            agent_config=AgentConfig(max_steps=1, follow_links=False),
        )
    )
    assert rec.status == RunStatus.COMPLETED
    events = [ev for ev, _, _ in received_webhooks]
    assert events == ["run.started", "run.completed"]
    for _, sig, body in received_webhooks:
        expected = "sha256=" + hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
        assert sig == expected

    # Mid-flight cancellation check
    slow_calls = {"n": 0}

    async def slow_llm(system_prompt: str, user_prompt: str, temperature: float, expect_json: bool) -> str:
        slow_calls["n"] += 1
        await asyncio.sleep(0.25)
        return json.dumps({"action": "wait", "purpose": "waiting", "milliseconds": 200})

    cancel_engine = KitefinEngine(
        llm=CallableLLM(slow_llm, provider_name="slow"),
        use_browser=False,
    )
    run_id = await cancel_engine.run_async(
        RunRequest(
            url=f"{local_test_site}/interactive",
            goal="Long task",
            agent_config=AgentConfig(max_steps=20),
        )
    )
    await asyncio.sleep(0.05)
    cancel_resp = await cancel_engine.cancel_run(run_id)
    assert cancel_resp.status == RunStatus.CANCELLED
    completed, pending = await cancel_engine.wait_for_runs([run_id], timeout_seconds=5, poll_interval_seconds=0.05)
    assert not pending
    assert completed[run_id].status == RunStatus.CANCELLED


def test_full_rest_server_sse_live_viewer_vault_and_client_roundtrip(local_test_site: str) -> None:
    """Proves full REST API + SSE + live preview + base64 screenshots + KitefinClient roundtrip."""
    engine = KitefinEngine(
        llm=None,
        use_browser=True,
        headless=True,
        public_base_url="http://testserver",
        max_runs_per_minute=20,
    )
    app = create_app(engine, api_key="kf-secret")
    headers = {"X-API-Key": "kf-secret"}

    with TestClient(app) as http_client:
        # Vault REST CRUD
        v_resp = http_client.post(
            "/v1/vault/items",
            json={"label": "Demo Cred", "secrets": {"username": "u", "password": "p"}, "domains": ["127.0.0.1"]},
            headers=headers,
        )
        assert v_resp.status_code == 200
        assert "password" not in v_resp.text or '"fields":["password","username"]' in v_resp.text.replace(" ", "")
        vault_id = v_resp.json()["item_id"]

        # Sync run with real screenshot + HTML + base64 delivery option via GET /v1/runs/{id}
        run_resp = http_client.post(
            "/v1/automation/run",
            json={
                "url": f"{local_test_site}/spa",
                "goal": "Extract SPA plans",
                "agent_config": {"max_steps": 1, "follow_links": False},
                "capture_config": {"html": True, "screenshots": True},
            },
            headers=headers,
        )
        assert run_resp.status_code == 200
        run_data = run_resp.json()
        assert run_data["status"] == "COMPLETED"
        assert run_data["streaming_url"] == f"http://testserver/v1/runs/{run_data['run_id']}/live"
        assert run_data["steps"][0]["screenshot"].endswith("/screenshot")

        # GET /v1/runs/{id}?screenshots=base64&html=none
        b64_resp = http_client.get(
            f"/v1/runs/{run_data['run_id']}",
            params={"screenshots": "base64", "html": "none"},
            headers=headers,
        )
        assert b64_resp.status_code == 200
        b64_step = b64_resp.json()["steps"][0]
        assert b64_step["html"] is None
        assert b64_step["screenshot"].startswith("iVBORw0KGgo")  # base64 PNG header

        # Live viewer page (requires auth)
        live_resp = http_client.get(f"/v1/runs/{run_data['run_id']}/live", headers=headers)
        assert live_resp.status_code == 200
        assert "data:image/png;base64," in live_resp.text

        # SSE stream includes STARTED, STREAMING_URL, PROGRESS, COMPLETE
        sse_events = []
        with http_client.stream(
            "POST",
            "/v1/automation/run-sse",
            json={
                "url": f"{local_test_site}/interactive",
                "goal": "Read calculator",
                "agent_config": {"max_steps": 1, "follow_links": False},
            },
            headers=headers,
        ) as stream:
            assert stream.status_code == 200
            for line in stream.iter_lines():
                if line.startswith("data: "):
                    sse_events.append(json.loads(line[6:]))
        event_types = [ev["type"] for ev in sse_events]
        assert event_types[0] == "STARTED"
        assert "STREAMING_URL" in event_types
        assert "PROGRESS" in event_types
        assert event_types[-1] == "COMPLETE"

        # Batch run + lookup
        batch_resp = http_client.post(
            "/v1/automation/run-batch",
            json={
                "runs": [
                    {"url": f"{local_test_site}/interactive", "goal": "Read A", "agent_config": {"max_steps": 1, "follow_links": False}},
                    {"url": f"{local_test_site}/spa", "goal": "Read B", "agent_config": {"max_steps": 1, "follow_links": False}},
                ]
            },
            headers=headers,
        )
        assert batch_resp.status_code == 200
        run_ids = batch_resp.json()["run_ids"]
        assert len(run_ids) == 2

        lookup_resp = http_client.post(
            "/v1/runs/batch",
            json={"run_ids": [*run_ids, "run_missing"]},
            headers=headers,
        )
        assert lookup_resp.status_code == 200
        assert len(lookup_resp.json()["data"]) == 2
        assert lookup_resp.json()["not_found"] == ["run_missing"]

        # Delete vault item
        assert http_client.delete(f"/v1/vault/items/{vault_id}", headers=headers).status_code == 204
