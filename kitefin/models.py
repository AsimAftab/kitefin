from __future__ import annotations

from datetime import datetime, timezone
from enum import StrEnum
import json
from typing import Any, Literal
from urllib.parse import urlparse

from pydantic import BaseModel, Field, field_validator, model_validator


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class RunStatus(StrEnum):
    PENDING = "PENDING"
    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"
    NOT_FOUND = "NOT_FOUND"

    @property
    def is_terminal(self) -> bool:
        return self in {
            RunStatus.COMPLETED,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
            RunStatus.NOT_FOUND,
        }


class BrowserProfile(StrEnum):
    LITE = "lite"
    STEALTH = "stealth"


class AgentMode(StrEnum):
    DEFAULT = "default"
    STRICT = "strict"


class ProxyConfig(BaseModel):
    enabled: bool = False
    type: Literal["custom", "builtin"] = "custom"
    country_code: str | None = None
    url: str | None = None
    username: str | None = None
    password: str | None = None

    @model_validator(mode="after")
    def validate_proxy(self) -> "ProxyConfig":
        if self.enabled and self.type == "custom" and not self.url:
            raise ValueError("proxy_config.url is required when enabled=True and type='custom'")
        if self.url:
            parsed = urlparse(self.url)
            if parsed.scheme not in {"http", "https", "socks5"} or not parsed.netloc:
                raise ValueError("proxy_config.url must be a valid http(s) or socks5 URL")
        return self


class AgentConfig(BaseModel):
    mode: AgentMode = AgentMode.DEFAULT
    max_steps: int = Field(default=12, ge=1, le=500)
    max_duration_seconds: int | None = Field(default=180, ge=5, le=3600)
    follow_links: bool = True
    max_detail_pages: int = Field(default=3, ge=0, le=50)
    paginate: bool = False
    infinite_scroll: bool = False
    max_pages: int = Field(default=10, ge=1, le=200)
    crawl_depth: int = Field(default=1, ge=0, le=5)
    max_scrolls: int = Field(default=8, ge=1, le=50)
    include_url_patterns: list[str] = Field(default_factory=list)
    exclude_url_patterns: list[str] = Field(default_factory=list)
    allow_external_links: bool = False
    use_vision: bool = False
    auto_stealth_fallback: bool = True
    auto_dismiss_popups: bool = True
    block_heavy_resources: bool = False
    max_navigation_retries: int = Field(default=2, ge=0, le=5)
    respect_robots_txt: bool | None = None
    min_delay_seconds: float | None = Field(default=None, ge=0.0, le=60.0)
    jitter_seconds: float | None = Field(default=None, ge=0.0, le=30.0)
    use_sitemap: bool = False


class CaptureConfig(BaseModel):
    html: bool = False
    screenshots: bool = False
    snapshots: bool = False
    elements: bool = False
    recording: bool = False


class RunRequest(BaseModel):
    url: str = Field(min_length=1)
    goal: str = Field(min_length=1)
    output_schema: dict[str, Any] | None = None
    browser_profile: BrowserProfile = BrowserProfile.LITE
    proxy_config: ProxyConfig | None = None
    agent_config: AgentConfig = Field(default_factory=AgentConfig)
    capture_config: CaptureConfig = Field(default_factory=CaptureConfig)
    webhook_url: str | None = None
    use_profile: bool = False
    profile_id: str | None = None
    use_vault: bool = False
    credential_item_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("url")
    @classmethod
    def validate_url(cls, value: str) -> str:
        normalized = value.strip()
        parsed = urlparse(normalized)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("url must be a valid http:// or https:// URL")
        return normalized

    @field_validator("goal")
    @classmethod
    def validate_goal(cls, value: str) -> str:
        normalized = value.strip()
        if not normalized:
            raise ValueError("goal must not be empty")
        return normalized

    @field_validator("webhook_url")
    @classmethod
    def validate_webhook_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normalized = value.strip()
        if not normalized:
            return None
        parsed = urlparse(normalized)
        if parsed.scheme != "https" or not parsed.netloc:
            raise ValueError("webhook_url must use https://")
        return normalized

    @model_validator(mode="after")
    def validate_flags(self) -> "RunRequest":
        if self.profile_id and not self.use_profile:
            self.use_profile = True
        if self.credential_item_ids and not self.use_vault:
            raise ValueError("credential_item_ids requires use_vault=True")
        return self


class BatchRunItem(BaseModel):
    url: str = Field(min_length=1)
    goal: str = Field(min_length=1)
    browser_profile: BrowserProfile = BrowserProfile.LITE
    proxy_config: ProxyConfig | None = None
    agent_config: AgentConfig = Field(default_factory=AgentConfig)
    capture_config: CaptureConfig = Field(default_factory=CaptureConfig)
    webhook_url: str | None = None
    use_profile: bool = False
    use_vault: bool = False
    credential_item_ids: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)

    @model_validator(mode="before")
    @classmethod
    def reject_item_level_batch_overrides(cls, data: Any) -> Any:
        if isinstance(data, dict):
            if "profile_id" in data and data["profile_id"] is not None:
                raise ValueError("profile_id must be set at the top level of a batch request, not inside runs[]")
            if "output_schema" in data and data["output_schema"] is not None:
                raise ValueError("output_schema must be set at the top level of a batch request, not inside runs[]")
        return data


class BatchRunRequest(BaseModel):
    runs: list[BatchRunItem] = Field(min_length=1, max_length=100)
    profile_id: str | None = None
    output_schema: dict[str, Any] | None = None

    def to_run_requests(self) -> list[RunRequest]:
        converted: list[RunRequest] = []
        for item in self.runs:
            converted.append(
                RunRequest(
                    url=item.url,
                    goal=item.goal,
                    output_schema=self.output_schema,
                    browser_profile=item.browser_profile,
                    proxy_config=item.proxy_config,
                    agent_config=item.agent_config,
                    capture_config=item.capture_config,
                    webhook_url=item.webhook_url,
                    use_profile=item.use_profile or bool(self.profile_id),
                    profile_id=self.profile_id,
                    use_vault=item.use_vault,
                    credential_item_ids=list(item.credential_item_ids),
                    metadata=item.metadata,
                )
            )
        return converted


class RunError(BaseModel):
    code: str = "UNKNOWN_ERROR"
    message: str
    category: Literal["SYSTEM_FAILURE", "AGENT_FAILURE", "BILLING_FAILURE", "UNKNOWN"] = "UNKNOWN"
    retry_after: int | None = None
    help_url: str | None = None
    help_message: str | None = None


class StepRecord(BaseModel):
    step_id: str
    step_number: int
    action: str
    purpose: str
    url: str
    timestamp: datetime = Field(default_factory=utc_now)
    details: dict[str, Any] = Field(default_factory=dict)
    has_html: bool = False
    has_screenshot: bool = False
    html_path: str | None = None
    screenshot_path: str | None = None
    html: str | None = None
    screenshot: str | None = None
    snapshot: dict[str, Any] | None = None
    elements: list[dict[str, Any]] | None = None


class RunRecord(BaseModel):
    run_id: str
    status: RunStatus = RunStatus.PENDING
    url: str
    goal: str
    browser_profile: BrowserProfile = BrowserProfile.LITE
    created_at: datetime = Field(default_factory=utc_now)
    started_at: datetime | None = None
    finished_at: datetime | None = None
    cancelled_at: datetime | None = None
    num_of_steps: int = 0
    result: dict[str, Any] | None = None
    output_schema: dict[str, Any] | None = None
    profile_attached: bool = False
    profile_id: str | None = None
    streaming_url: str | None = None
    video_url: str | None = None
    video_path: str | None = None
    browser_config: dict[str, Any] | None = None
    error: RunError | None = None
    steps: list[StepRecord] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class CancelRunResponse(BaseModel):
    run_id: str
    status: RunStatus
    cancelled_at: datetime | None = None
    message: str | None = None


class BatchRunsLookupRequest(BaseModel):
    run_ids: list[str] = Field(min_length=1, max_length=100)


class BatchRunsLookupResponse(BaseModel):
    data: list[RunRecord] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)


class BatchCancelResponse(BaseModel):
    results: list[CancelRunResponse] = Field(default_factory=list)
    not_found: list[str] = Field(default_factory=list)


class PaginationInfo(BaseModel):
    total: int
    next_cursor: str | None = None
    has_more: bool = False


class RunListResponse(BaseModel):
    data: list[RunRecord] = Field(default_factory=list)
    pagination: PaginationInfo


class StreamEvent(BaseModel):
    type: Literal["STARTED", "STREAMING_URL", "PROGRESS", "HEARTBEAT", "COMPLETE"]
    run_id: str | None = None
    timestamp: datetime = Field(default_factory=utc_now)
    purpose: str | None = None
    step: int | None = None
    step_id: str | None = None
    has_screenshot: bool | None = None
    url: str | None = None
    streaming_url: str | None = None
    status: RunStatus | None = None
    result: dict[str, Any] | None = None
    error: RunError | None = None

    def to_sse(self) -> str:
        payload = self.model_dump(mode="json", exclude_none=True)
        return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n"


class BrowserSessionProfile(BaseModel):
    profile_id: str
    name: str
    description: str | None = None
    created_at: datetime = Field(default_factory=utc_now)
    updated_at: datetime = Field(default_factory=utc_now)
    storage_state_path: str | None = None


class VaultCredentialSummary(BaseModel):
    """Public metadata for a vault credential item (never contains raw secret values)."""

    item_id: str
    label: str
    domains: list[str] = Field(default_factory=list)
    fields: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utc_now)
