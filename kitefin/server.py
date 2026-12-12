from __future__ import annotations

import base64
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Literal

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, HTMLResponse, PlainTextResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from kitefin.auth import SessionAuthManager, WebAuthConfig
from kitefin.engine import KitefinEngine
from kitefin.exceptions import (
    ProfileNotFoundError,
    RateLimitError,
    RunNotFoundError,
    SchemaValidationError,
    VaultItemNotFoundError,
)
from kitefin.models import (
    BatchCancelResponse,
    BatchRunRequest,
    BatchRunsLookupRequest,
    BatchRunsLookupResponse,
    BrowserSessionProfile,
    CancelRunResponse,
    RunListResponse,
    RunRecord,
    RunRequest,
    VaultCredentialSummary,
)
from kitefin.schema_validator import validate_output_schema
from kitefin.security import SecurityError


class ProfileCreateRequest(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    description: str | None = None


class VaultItemCreateRequest(BaseModel):
    label: str = Field(min_length=1, max_length=120)
    secrets: dict[str, str]
    domains: list[str] = Field(default_factory=list)
    item_id: str | None = None


class LoginRequest(BaseModel):
    username: str = Field(min_length=1)
    password: str = Field(min_length=1)


def create_router(
    engine: KitefinEngine,
    *,
    api_key: str | None = None,
    auth_manager: SessionAuthManager | None = None,
) -> APIRouter:
    router = APIRouter()
    auth = auth_manager or SessionAuthManager()

    def verify_api_key(
        request: Request,
        x_api_key: str | None = Header(default=None, alias="X-API-Key"),
    ) -> None:
        # Allow authenticated Web Playground session cookies OR valid X-API-Key
        if not api_key and not auth.enabled:
            return
        if api_key and x_api_key and x_api_key == api_key:
            return
        if auth.enabled:
            cookie_token = request.cookies.get(auth.config.cookie_name)
            if auth.verify_session_token(cookie_token) is not None:
                return
        raise HTTPException(status_code=401, detail="Authentication required (sign in or provide X-API-Key)")

    @router.post("/auth/login")
    async def auth_login(payload: LoginRequest, response: Response) -> dict[str, Any]:
        if not auth.enabled:
            return {"authenticated": True, "username": payload.username, "auth_required": False}
        if not auth.verify_credentials(payload.username, payload.password):
            raise HTTPException(status_code=401, detail="Invalid username or password")
        token = auth.create_session_token(auth.config.username)
        response.set_cookie(
            key=auth.config.cookie_name,
            value=token,
            max_age=auth.config.session_ttl_seconds,
            httponly=True,
            samesite="lax",
            secure=auth.config.cookie_secure,
            path="/",
        )
        return {"authenticated": True, "username": auth.config.username, "auth_required": True}

    @router.post("/auth/logout")
    async def auth_logout(response: Response) -> dict[str, Any]:
        response.delete_cookie(key=auth.config.cookie_name, path="/")
        return {"authenticated": False}

    @router.get("/auth/me")
    async def auth_me(request: Request) -> dict[str, Any]:
        llm = engine._resolve_llm()
        llm_info = {
            "llm_configured": bool(llm is not None and llm.is_available),
            "llm_provider": llm.name if (llm is not None and llm.is_available) else "heuristic",
        }
        if not auth.enabled:
            return {"authenticated": True, "username": "local", "auth_required": False, **llm_info}
        cookie_token = request.cookies.get(auth.config.cookie_name)
        session = auth.verify_session_token(cookie_token)
        if session is None:
            return {"authenticated": False, "username": None, "auth_required": True, **llm_info}
        return {"authenticated": True, "username": session.get("sub"), "auth_required": True, **llm_info}

    def _format_run_artifacts(
        record: RunRecord,
        *,
        base_url: str,
        screenshots: Literal["url", "base64", "none"] = "url",
        html: Literal["url", "none"] = "url",
    ) -> RunRecord:
        formatted = record.model_copy(deep=True)
        if formatted.video_path and not formatted.video_url:
            formatted.video_url = f"{base_url}/v1/runs/{formatted.run_id}/video"
        for step in formatted.steps:
            if step.has_screenshot:
                if screenshots == "url":
                    step.screenshot = f"{base_url}/v1/runs/{formatted.run_id}/steps/{step.step_id}/screenshot"
                elif screenshots == "base64":
                    png = engine.get_step_screenshot(formatted.run_id, step.step_id)
                    step.screenshot = base64.b64encode(png).decode("ascii") if png else None
                else:
                    step.screenshot = None
            if step.has_html:
                if html == "url":
                    step.html = f"{base_url}/v1/runs/{formatted.run_id}/steps/{step.step_id}/html"
                else:
                    step.html = None
        return formatted

    @router.post("/v1/automation/run", response_model=RunRecord, dependencies=[Depends(verify_api_key)])
    async def automation_run(payload: RunRequest, request: Request) -> RunRecord:
        try:
            record = await engine.run(payload)
            return _format_run_artifacts(record, base_url=str(request.base_url).rstrip("/"))
        except SchemaValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ProfileNotFoundError, VaultItemNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RateLimitError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            raise HTTPException(status_code=429, detail=str(exc), headers=headers) from exc

    @router.post("/v1/automation/run-async", dependencies=[Depends(verify_api_key)])
    async def automation_run_async(payload: RunRequest) -> dict[str, Any]:
        try:
            run_id = await engine.run_async(payload)
            return {"run_id": run_id, "error": None}
        except SchemaValidationError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ProfileNotFoundError, VaultItemNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RateLimitError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            raise HTTPException(status_code=429, detail=str(exc), headers=headers) from exc

    @router.post("/v1/automation/run-batch", dependencies=[Depends(verify_api_key)])
    async def automation_run_batch(payload: BatchRunRequest) -> dict[str, Any]:
        try:
            run_ids = await engine.run_batch(payload)
            return {"run_ids": run_ids, "error": None}
        except (SchemaValidationError, ValueError) as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except SecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except (ProfileNotFoundError, VaultItemNotFoundError) as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except RateLimitError as exc:
            headers = {"Retry-After": str(exc.retry_after)} if exc.retry_after else None
            raise HTTPException(status_code=429, detail=str(exc), headers=headers) from exc

    @router.post("/v1/automation/run-sse", dependencies=[Depends(verify_api_key)])
    async def automation_run_sse(payload: RunRequest) -> StreamingResponse:
        try:
            engine.security_config.validate_url(payload.url)
        except SecurityError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        if payload.output_schema is not None:
            try:
                validate_output_schema(payload.output_schema)
            except SchemaValidationError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

        async def event_stream():
            async for event in engine.stream_run(payload):
                yield event.to_sse()

        return StreamingResponse(
            event_stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "Connection": "keep-alive"},
        )

    @router.get("/v1/runs", response_model=RunListResponse, dependencies=[Depends(verify_api_key)])
    async def list_runs(
        status: str | None = Query(default=None),
        goal: str | None = Query(default=None),
        created_after: datetime | None = Query(default=None),
        created_before: datetime | None = Query(default=None),
        sort_direction: str = Query(default="desc"),
        cursor: str | None = Query(default=None),
        limit: int = Query(default=20, ge=1, le=100),
    ) -> RunListResponse:
        return engine.list_runs(
            status=status,
            goal=goal,
            created_after=created_after,
            created_before=created_before,
            sort_direction=sort_direction,
            cursor=cursor,
            limit=limit,
        )

    @router.get("/v1/runs/{run_id}", response_model=RunRecord, dependencies=[Depends(verify_api_key)])
    async def get_run(
        run_id: str,
        request: Request,
        screenshots: Literal["url", "base64", "none"] = Query(default="url"),
        html: Literal["url", "none"] = Query(default="url"),
    ) -> RunRecord:
        try:
            record = engine.get_run(run_id)
            return _format_run_artifacts(
                record,
                base_url=str(request.base_url).rstrip("/"),
                screenshots=screenshots,
                html=html,
            )
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.get("/v1/runs/{run_id}/live", dependencies=[Depends(verify_api_key)])
    async def get_run_live_view(run_id: str) -> HTMLResponse:
        try:
            record = engine.get_run(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        latest_png = engine.get_latest_screenshot(run_id)
        img_tag = (
            f'<img id="frame" src="data:image/png;base64,{base64.b64encode(latest_png).decode("ascii")}" style="max-width:100%;border:1px solid #333;" />'
            if latest_png
            else f'<img id="frame" src="/v1/runs/{record.run_id}/latest-frame" style="max-width:100%;border:1px solid #333;" alt="Waiting for frame..." />'
        )
        refresh_script = (
            f"<script>setInterval(() => {{ const img = document.getElementById('frame'); "
            f"if (img) img.src = '/v1/runs/{record.run_id}/latest-frame?t=' + Date.now(); }}, 1500);</script>"
            if not record.status.is_terminal
            else ""
        )
        return HTMLResponse(
            content=(
                f"<!doctype html><html><head><title>Kitefin Live: {record.run_id}</title></head>"
                f"<body style='font-family:sans-serif;background:#0f172a;color:#e2e8f0;padding:16px;'>"
                f"<h2>Kitefin Run {record.run_id} ({record.status.value})</h2>"
                f"<p>Steps: {record.num_of_steps} | URL: {record.url}</p>{img_tag}{refresh_script}</body></html>"
            )
        )

    @router.get("/v1/runs/{run_id}/latest-frame", dependencies=[Depends(verify_api_key)])
    async def get_run_latest_frame(run_id: str) -> Response:
        try:
            png = engine.get_latest_screenshot(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if png is None:
            raise HTTPException(status_code=404, detail="No screenshot captured yet")
        return Response(content=png, media_type="image/png", headers={"Cache-Control": "no-store"})

    @router.get("/v1/runs/{run_id}/video", dependencies=[Depends(verify_api_key)])
    async def get_run_video(run_id: str) -> Response:
        try:
            video = engine.get_run_video(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if video is None:
            raise HTTPException(status_code=404, detail="Run video recording not found")
        return Response(content=video, media_type="video/webm")

    @router.post("/v1/runs/prune", dependencies=[Depends(verify_api_key)])
    async def prune_runs(max_age_hours: float = Query(default=168.0, ge=0.0)) -> dict[str, int]:
        removed = engine.prune_old_runs(max_age_hours=max_age_hours)
        return {"removed": removed}

    @router.post("/v1/runs/{run_id}/cancel", response_model=CancelRunResponse, dependencies=[Depends(verify_api_key)])
    async def cancel_run(run_id: str) -> CancelRunResponse:
        try:
            return await engine.cancel_run(run_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.post("/v1/runs/batch", response_model=BatchRunsLookupResponse, dependencies=[Depends(verify_api_key)])
    async def get_runs_batch(payload: BatchRunsLookupRequest) -> BatchRunsLookupResponse:
        return engine.get_runs(payload.run_ids)

    @router.post("/v1/runs/batch/cancel", response_model=BatchCancelResponse, dependencies=[Depends(verify_api_key)])
    async def cancel_runs_batch(payload: BatchRunsLookupRequest) -> BatchCancelResponse:
        return await engine.cancel_runs(payload.run_ids)

    @router.get("/v1/runs/{run_id}/steps/{step_id}/html", dependencies=[Depends(verify_api_key)])
    async def get_step_html(run_id: str, step_id: str) -> PlainTextResponse:
        try:
            html = engine.get_step_html(run_id, step_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if html is None:
            raise HTTPException(status_code=404, detail="Step HTML artifact not found")
        return PlainTextResponse(content=html, media_type="text/html")

    @router.get("/v1/runs/{run_id}/steps/{step_id}/screenshot", dependencies=[Depends(verify_api_key)])
    async def get_step_screenshot(run_id: str, step_id: str) -> Response:
        try:
            png = engine.get_step_screenshot(run_id, step_id)
        except RunNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        if png is None:
            raise HTTPException(status_code=404, detail="Step screenshot artifact not found")
        return Response(content=png, media_type="image/png")

    @router.get("/v1/profiles", response_model=list[BrowserSessionProfile], dependencies=[Depends(verify_api_key)])
    async def list_profiles() -> list[BrowserSessionProfile]:
        return engine.profiles.list_profiles()

    @router.post("/v1/profiles", response_model=BrowserSessionProfile, dependencies=[Depends(verify_api_key)])
    async def create_profile(payload: ProfileCreateRequest) -> BrowserSessionProfile:
        return engine.profiles.create_profile(payload.name, description=payload.description)

    @router.get("/v1/profiles/{profile_id}", response_model=BrowserSessionProfile, dependencies=[Depends(verify_api_key)])
    async def get_profile(profile_id: str) -> BrowserSessionProfile:
        try:
            return engine.profiles.get_profile(profile_id)
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @router.delete("/v1/profiles/{profile_id}", status_code=204, dependencies=[Depends(verify_api_key)])
    async def delete_profile(profile_id: str) -> Response:
        try:
            engine.profiles.delete_profile(profile_id)
        except ProfileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(status_code=204)

    @router.get("/v1/vault/items", response_model=list[VaultCredentialSummary], dependencies=[Depends(verify_api_key)])
    async def list_vault_items() -> list[VaultCredentialSummary]:
        return engine.vault.list_items()

    @router.post("/v1/vault/items", response_model=VaultCredentialSummary, dependencies=[Depends(verify_api_key)])
    async def create_vault_item(payload: VaultItemCreateRequest) -> VaultCredentialSummary:
        try:
            return engine.vault.add_item(
                label=payload.label,
                secrets=payload.secrets,
                domains=payload.domains,
                item_id=payload.item_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @router.delete("/v1/vault/items/{item_id}", status_code=204, dependencies=[Depends(verify_api_key)])
    async def delete_vault_item(item_id: str) -> Response:
        try:
            engine.vault.delete_item(item_id)
        except VaultItemNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        return Response(status_code=204)

    return router


def create_app(
    engine: KitefinEngine | None = None,
    *,
    api_key: str | None = None,
    auth_config: WebAuthConfig | None = None,
) -> FastAPI:
    resolved_engine = engine or KitefinEngine()
    auth_manager = SessionAuthManager(auth_config)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        yield
        await resolved_engine.shutdown()

    app = FastAPI(title="Kitefin Web Agent API", version="0.1.0", lifespan=lifespan)
    app.state.engine = resolved_engine
    app.state.auth = auth_manager
    app.include_router(create_router(resolved_engine, api_key=api_key, auth_manager=auth_manager))

    web_dir = Path(__file__).resolve().parent / "web"
    if web_dir.is_dir():
        app.mount("/static", StaticFiles(directory=str(web_dir)), name="static")

        @app.get("/", include_in_schema=False)
        async def playground_index() -> FileResponse:
            return FileResponse(str(web_dir / "index.html"), media_type="text/html")

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    return app
