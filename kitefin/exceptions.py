from __future__ import annotations


class KitefinError(Exception):
    """Base exception for all kitefin errors."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "KITEFIN_ERROR",
        category: str = "UNKNOWN",
        retry_after: int | None = None,
    ) -> None:
        self.code = code
        self.category = category
        self.retry_after = retry_after
        super().__init__(message)


class SchemaValidationError(KitefinError):
    """Raised when an output_schema definition or result fails validation."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="INVALID_OUTPUT_SCHEMA", category="AGENT_FAILURE")


class RateLimitError(KitefinError):
    """Raised when concurrency or submission rate limits are exceeded."""

    def __init__(self, message: str = "Kitefin rate limit exceeded", retry_after: int | None = None) -> None:
        if retry_after is not None and "retry" not in message.lower():
            message = f"{message}; retry after {retry_after}s"
        super().__init__(message, code="RATE_LIMITED", category="SYSTEM_FAILURE", retry_after=retry_after)


class BrowserError(KitefinError):
    """Raised when browser launch, navigation, or DOM interaction fails."""

    def __init__(self, message: str, *, code: str = "BROWSER_ERROR") -> None:
        super().__init__(message, code=code, category="SYSTEM_FAILURE")


class LLMBackendError(KitefinError):
    """Raised when the configured LLM backend fails to produce a usable response."""

    def __init__(self, message: str, *, code: str = "LLM_ERROR") -> None:
        super().__init__(message, code=code, category="AGENT_FAILURE")


class RunNotFoundError(KitefinError):
    """Raised when a requested run_id does not exist."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(f"Run '{run_id}' not found", code="RUN_NOT_FOUND", category="AGENT_FAILURE")


class RunCancelledError(KitefinError):
    """Raised internally when an in-flight run is cancelled."""

    def __init__(self, run_id: str) -> None:
        self.run_id = run_id
        super().__init__(f"Run '{run_id}' was cancelled", code="RUN_CANCELLED", category="AGENT_FAILURE")


class ProfileNotFoundError(KitefinError):
    """Raised when a requested persistent browser profile does not exist."""

    def __init__(self, profile_id: str) -> None:
        self.profile_id = profile_id
        super().__init__(f"Browser profile '{profile_id}' not found", code="PROFILE_NOT_FOUND", category="AGENT_FAILURE")


class VaultItemNotFoundError(KitefinError):
    """Raised when a requested credential vault item does not exist."""

    def __init__(self, item_id: str) -> None:
        self.item_id = item_id
        super().__init__(f"Vault credential '{item_id}' not found", code="VAULT_ITEM_NOT_FOUND", category="AGENT_FAILURE")
