from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any

from pydantic import BaseModel, Field


class WebAuthConfig(BaseModel):
    """Configuration for built-in signed-cookie authentication on the Kitefin Web Playground & API."""

    username: str = "admin"
    password: str = ""
    session_secret: str = Field(default_factory=lambda: secrets.token_urlsafe(32))
    cookie_name: str = "kitefin_session"
    cookie_secure: bool = False
    session_ttl_seconds: int = Field(default=60 * 60 * 24 * 7, ge=300, le=60 * 60 * 24 * 30)

    @property
    def enabled(self) -> bool:
        return bool(self.password.strip())


class SessionAuthManager:
    """Stateless HMAC-SHA256 signed session cookie manager with constant-time PBKDF2 password verification."""

    def __init__(self, config: WebAuthConfig | None = None) -> None:
        self.config = config or WebAuthConfig()
        self._salt = secrets.token_bytes(16)
        self._password_hash = (
            self._hash_password(self.config.password, self._salt)
            if self.config.enabled
            else b""
        )

    @property
    def enabled(self) -> bool:
        return self.config.enabled

    def verify_credentials(self, username: str, password: str) -> bool:
        if not self.enabled:
            return True
        user_ok = hmac.compare_digest(username.strip().lower(), self.config.username.strip().lower())
        candidate_hash = self._hash_password(password, self._salt)
        pass_ok = hmac.compare_digest(candidate_hash, self._password_hash)
        return user_ok and pass_ok

    def create_session_token(self, username: str) -> str:
        now = int(time.time())
        payload = {
            "sub": username.strip(),
            "iat": now,
            "exp": now + self.config.session_ttl_seconds,
        }
        payload_b64 = self._b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8"))
        sig = hmac.new(
            self.config.session_secret.encode("utf-8"),
            payload_b64.encode("ascii"),
            hashlib.sha256,
        ).digest()
        sig_b64 = self._b64encode(sig)
        return f"{payload_b64}.{sig_b64}"

    def verify_session_token(self, token: str | None) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        try:
            payload_b64, sig_b64 = token.split(".", 1)
            expected_sig = hmac.new(
                self.config.session_secret.encode("utf-8"),
                payload_b64.encode("ascii"),
                hashlib.sha256,
            ).digest()
            actual_sig = self._b64decode(sig_b64)
            if not hmac.compare_digest(actual_sig, expected_sig):
                return None
            payload = json.loads(self._b64decode(payload_b64).decode("utf-8"))
            if not isinstance(payload, dict):
                return None
            if int(payload.get("exp", 0)) < int(time.time()):
                return None
            return payload
        except Exception:
            return None

    def _hash_password(self, password: str, salt: bytes) -> bytes:
        return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)

    def _b64encode(self, raw: bytes) -> str:
        return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")

    def _b64decode(self, text: str) -> bytes:
        padding = "=" * (-len(text) % 4)
        return base64.urlsafe_b64decode(text + padding)
