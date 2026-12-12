from __future__ import annotations

import json

from fastapi.testclient import TestClient
import httpx

from kitefin import KitefinEngine, WebAuthConfig
from kitefin.server import create_app


def test_web_playground_auth_cookie_flow_and_sse_step_screenshots() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="<html><head><title>Demo Target</title></head><body><main><h1>Hello Kitefin</h1><p>Live web test.</p></main></body></html>",
            headers={"Content-Type": "text/html"},
        )

    engine = KitefinEngine(
        llm=None,
        use_browser=False,
        http_transport=httpx.MockTransport(handler),
    )
    app = create_app(
        engine,
        api_key="api-key-123",
        auth_config=WebAuthConfig(username="admin", password="super-secret-password"),
    )

    with TestClient(app) as client:
        # Playground HTML served at /
        index = client.get("/")
        assert index.status_code == 200
        assert "KITEFIN" in index.text

        # Static assets served cleanly
        assert client.get("/static/styles.css").status_code == 200
        assert client.get("/static/app.js").status_code == 200

        # Unauthenticated state
        me_before = client.get("/auth/me")
        assert me_before.status_code == 200
        assert me_before.json()["authenticated"] is False
        assert me_before.json()["auth_required"] is True

        # Protected endpoints reject unauthenticated callers
        assert client.get("/v1/runs").status_code == 401

        # Wrong password rejected
        bad_login = client.post("/auth/login", json={"username": "admin", "password": "wrong"})
        assert bad_login.status_code == 401

        # Valid login sets HttpOnly session cookie
        good_login = client.post("/auth/login", json={"username": "admin", "password": "super-secret-password"})
        assert good_login.status_code == 200
        assert good_login.json()["authenticated"] is True
        assert "kitefin_session" in client.cookies

        # Authenticated /auth/me & /v1/runs succeed using cookie alone
        me_after = client.get("/auth/me")
        assert me_after.json()["authenticated"] is True
        assert me_after.json()["username"] == "admin"
        assert client.get("/v1/runs").status_code == 200

        # Cookie-authenticated SSE stream emits STARTED, PROGRESS (with step_id), and COMPLETE
        events = []
        with client.stream(
            "POST",
            "/v1/automation/run-sse",
            json={
                "url": "https://demo.test/",
                "goal": "Extract title",
                "agent_config": {"max_steps": 1, "follow_links": False},
                "capture_config": {"html": True},
            },
        ) as stream:
            assert stream.status_code == 200
            for line in stream.iter_lines():
                if line.startswith("data: "):
                    events.append(json.loads(line[6:]))

        types = [e["type"] for e in events]
        assert types[0] == "STARTED"
        assert any(e["type"] == "PROGRESS" and e.get("step_id") for e in events)
        assert types[-1] == "COMPLETE"

        # Logout clears cookie and blocks protected endpoints again
        assert client.post("/auth/logout").status_code == 200
        assert client.get("/v1/runs").status_code == 401

        # X-API-Key still works independently of cookie auth
        assert client.get("/v1/runs", headers={"X-API-Key": "api-key-123"}).status_code == 200
