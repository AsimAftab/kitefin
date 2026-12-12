from __future__ import annotations

from pathlib import Path
import json
import tempfile
import uuid

from kitefin.exceptions import ProfileNotFoundError
from kitefin.models import BrowserSessionProfile, utc_now


class ProfileStore:
    """Manages reusable browser context profiles (cookies & localStorage storage_state)."""

    def __init__(self, storage_dir: str | Path | None = None) -> None:
        if storage_dir is not None:
            self._storage_dir = Path(storage_dir) / "profiles"
            self._ephemeral = False
        else:
            # Always allocate a backing directory so Playwright can persist storage_state across runs
            self._storage_dir = Path(tempfile.mkdtemp(prefix="kitefin_profiles_"))
            self._ephemeral = True
        self._storage_dir.mkdir(parents=True, exist_ok=True)
        self._profiles: dict[str, BrowserSessionProfile] = {}
        if not self._ephemeral:
            self._load_index()

    def create_profile(self, name: str, description: str | None = None) -> BrowserSessionProfile:
        profile_id = f"prof_{uuid.uuid4().hex[:16]}"
        state_file = self._storage_dir / f"{profile_id}.state.json"
        state_file.write_text(json.dumps({"cookies": [], "origins": []}), encoding="utf-8")

        profile = BrowserSessionProfile(
            profile_id=profile_id,
            name=name.strip() or profile_id,
            description=description,
            storage_state_path=str(state_file),
        )
        self._profiles[profile_id] = profile
        self._save_index()
        return profile

    def get_profile(self, profile_id: str) -> BrowserSessionProfile:
        profile = self._profiles.get(profile_id)
        if profile is None:
            raise ProfileNotFoundError(profile_id)
        return profile

    def get_default_profile(self) -> BrowserSessionProfile:
        if self._profiles:
            return next(iter(self._profiles.values()))
        return self.create_profile("default", description="Default persistent browser profile")

    def list_profiles(self) -> list[BrowserSessionProfile]:
        return list(self._profiles.values())

    def delete_profile(self, profile_id: str) -> None:
        profile = self._profiles.pop(profile_id, None)
        if profile is None:
            raise ProfileNotFoundError(profile_id)
        if profile.storage_state_path:
            path = Path(profile.storage_state_path)
            if path.exists():
                path.unlink()
        self._save_index()

    def touch_profile(self, profile_id: str) -> None:
        profile = self._profiles.get(profile_id)
        if profile is not None:
            profile.updated_at = utc_now()
            self._save_index()

    def _index_path(self) -> Path:
        return self._storage_dir / "index.json"

    def _load_index(self) -> None:
        index_path = self._index_path()
        if not index_path.exists():
            return
        try:
            raw = json.loads(index_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return
        if isinstance(raw, list):
            for entry in raw:
                try:
                    profile = BrowserSessionProfile.model_validate(entry)
                    self._profiles[profile.profile_id] = profile
                except Exception:
                    continue

    def _save_index(self) -> None:
        if self._ephemeral:
            return
        payload = [profile.model_dump(mode="json") for profile in self._profiles.values()]
        self._index_path().write_text(json.dumps(payload, indent=2), encoding="utf-8")


async def open_profile_session(
    store: ProfileStore,
    profile_id: str,
    url: str,
    *,
    headless: bool = False,
    wait_fn=None,
) -> BrowserSessionProfile:
    """Launch a headed browser for human-in-the-loop sign-in / verification and persist the saved session state."""
    from kitefin.browser import PlaywrightBrowserRuntime
    from kitefin.models import BrowserProfile

    profile = store.get_profile(profile_id)
    runtime = PlaywrightBrowserRuntime(
        browser_profile=BrowserProfile.STEALTH,
        headless=headless,
        storage_state_path=profile.storage_state_path,
    )
    await runtime.start()
    try:
        await runtime.navigate(url)
        if wait_fn is not None:
            result = wait_fn()
            if hasattr(result, "__await__"):
                await result
        else:
            import asyncio

            await asyncio.to_thread(
                input,
                f"\nComplete sign-in/verification for {url} in the browser window, then press Enter to save profile '{profile.profile_id}'...",
            )
    finally:
        await runtime.close()
        store.touch_profile(profile.profile_id)
    return store.get_profile(profile.profile_id)
