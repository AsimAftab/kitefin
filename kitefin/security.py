from __future__ import annotations

import ipaddress
import socket
from urllib.parse import urlparse

from pydantic import BaseModel, Field

from kitefin.exceptions import KitefinError


class SecurityError(KitefinError):
    """Raised when a URL violates Kitefin's network/domain security policy."""

    def __init__(self, message: str) -> None:
        super().__init__(message, code="URL_BLOCKED", category="AGENT_FAILURE")


class SecurityConfig(BaseModel):
    """Controls which target URLs and network ranges Kitefin is permitted to access."""

    allow_private_networks: bool = True
    allowed_domains: list[str] = Field(default_factory=list)
    blocked_domains: list[str] = Field(default_factory=list)
    max_redirects: int = Field(default=10, ge=0, le=30)

    def validate_url(self, url: str) -> None:
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise SecurityError(f"Unsupported URL scheme or missing host: '{url}'")

        host = parsed.hostname.lower().strip(".")
        if self.blocked_domains and self._matches_any_domain(host, self.blocked_domains):
            raise SecurityError(f"Host '{host}' is blocked by security policy")

        if self.allowed_domains and not self._matches_any_domain(host, self.allowed_domains):
            raise SecurityError(f"Host '{host}' is not in allowed_domains policy")

        if not self.allow_private_networks:
            self._reject_private_host(host)

    def _matches_any_domain(self, host: str, domains: list[str]) -> bool:
        for raw in domains:
            domain = raw.lower().strip().lstrip(".")
            if not domain:
                continue
            if host == domain or host.endswith(f".{domain}"):
                return True
        return False

    def _reject_private_host(self, host: str) -> None:
        if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
            raise SecurityError(f"Access to private/local host '{host}' is denied")

        try:
            ip = ipaddress.ip_address(host)
            if self._is_non_public_ip(ip):
                raise SecurityError(f"Access to private IP '{host}' is denied")
            return
        except ValueError:
            pass

        try:
            infos = socket.getaddrinfo(host, None)
        except OSError:
            return
        for info in infos:
            addr = info[4][0]
            try:
                ip = ipaddress.ip_address(addr)
            except ValueError:
                continue
            if self._is_non_public_ip(ip):
                raise SecurityError(f"Host '{host}' resolves to private IP '{addr}', which is denied")

    def _is_non_public_ip(self, ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
        return (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        )
