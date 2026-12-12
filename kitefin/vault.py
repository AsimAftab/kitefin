from __future__ import annotations

from dataclasses import dataclass, field
import re
import threading
import uuid
from urllib.parse import urlparse

from kitefin.exceptions import VaultItemNotFoundError
from kitefin.models import VaultCredentialSummary, utc_now

PLACEHOLDER_RE = re.compile(r"\{\{vault:(.+?):([^:}]+)\}\}")


@dataclass(slots=True)
class _VaultRecord:
    summary: VaultCredentialSummary
    secrets: dict[str, str] = field(default_factory=dict)


class CredentialVault:
    """In-memory credential vault that injects secrets only at browser input time, never into LLM prompts."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._items: dict[str, _VaultRecord] = {}

    def add_item(
        self,
        *,
        label: str,
        secrets: dict[str, str],
        domains: list[str] | None = None,
        item_id: str | None = None,
    ) -> VaultCredentialSummary:
        clean_secrets = {str(k).strip(): str(v) for k, v in secrets.items() if str(k).strip()}
        if not clean_secrets:
            raise ValueError("secrets must contain at least one key/value pair")

        resolved_id = (item_id or f"cred:{uuid.uuid4().hex[:8]}:{label.strip().replace(' ', '_')}").strip()
        summary = VaultCredentialSummary(
            item_id=resolved_id,
            label=label.strip(),
            domains=[d.strip().lower() for d in (domains or []) if d.strip()],
            fields=sorted(clean_secrets.keys()),
            created_at=utc_now(),
        )
        with self._lock:
            self._items[resolved_id] = _VaultRecord(summary=summary, secrets=clean_secrets)
        return summary.model_copy(deep=True)

    def list_items(self) -> list[VaultCredentialSummary]:
        with self._lock:
            return [rec.summary.model_copy(deep=True) for rec in self._items.values()]

    def get_item_summary(self, item_id: str) -> VaultCredentialSummary:
        with self._lock:
            rec = self._items.get(item_id)
            if rec is None:
                raise VaultItemNotFoundError(item_id)
            return rec.summary.model_copy(deep=True)

    def delete_item(self, item_id: str) -> None:
        with self._lock:
            if item_id not in self._items:
                raise VaultItemNotFoundError(item_id)
            del self._items[item_id]

    def build_prompt_reference(self, allowed_item_ids: list[str] | None = None) -> str:
        """Render safe placeholder instructions for the LLM (raw secrets are never included)."""
        with self._lock:
            if allowed_item_ids:
                records: list[_VaultRecord] = []
                for item_id in allowed_item_ids:
                    rec = self._items.get(item_id)
                    if rec is None:
                        raise VaultItemNotFoundError(item_id)
                    records.append(rec)
            else:
                records = list(self._items.values())

        if not records:
            return ""

        lines = ["AVAILABLE_VAULT_CREDENTIALS (use exact {{vault:<item_id>:<field>}} tokens in 'type' actions):"]
        for rec in records:
            tokens = ", ".join(f"{{{{vault:{rec.summary.item_id}:{f}}}}}" for f in rec.summary.fields)
            domains = f" (domains: {', '.join(rec.summary.domains)})" if rec.summary.domains else ""
            lines.append(f"- {rec.summary.label}{domains}: {tokens}")
        return "\n".join(lines)

    def resolve_text(
        self,
        text: str,
        *,
        current_url: str,
        allowed_item_ids: list[str] | None = None,
    ) -> str:
        """Substitute {{vault:<item_id>:<field>}} placeholders with secret values if domain and scope match."""
        host = (urlparse(current_url).hostname or "").lower()
        allowed_set = set(allowed_item_ids) if allowed_item_ids else None

        def _replace(match: re.Match[str]) -> str:
            item_id, field_name = match.group(1), match.group(2)
            if allowed_set is not None and item_id not in allowed_set:
                raise VaultItemNotFoundError(item_id)
            with self._lock:
                rec = self._items.get(item_id)
            if rec is None:
                raise VaultItemNotFoundError(item_id)
            if rec.summary.domains and host:
                domain_ok = any(host == d or host.endswith(f".{d}") for d in rec.summary.domains)
                if not domain_ok:
                    raise ValueError(f"Vault credential '{item_id}' is not permitted for host '{host}'")
            if field_name not in rec.secrets:
                raise ValueError(f"Vault credential '{item_id}' has no field '{field_name}'")
            return rec.secrets[field_name]

        return PLACEHOLDER_RE.sub(_replace, text)
