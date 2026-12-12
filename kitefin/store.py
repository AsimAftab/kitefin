from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import shutil
import sqlite3
import threading

from kitefin.exceptions import RunNotFoundError
from kitefin.models import PaginationInfo, RunError, RunListResponse, RunRecord, RunStatus, StepRecord, utc_now


class RunStore:
    """Thread-safe store for RunRecords and artifacts backed by crash-safe SQLite when storage_dir is set."""

    def __init__(self, storage_dir: str | Path | None = None) -> None:
        self._lock = threading.RLock()
        self._runs: dict[str, RunRecord] = {}
        self._html_artifacts: dict[tuple[str, str], str] = {}
        self._screenshot_artifacts: dict[tuple[str, str], bytes] = {}
        self._video_artifacts: dict[str, bytes] = {}
        self._storage_dir = Path(storage_dir) if storage_dir else None
        self._db_path: Path | None = None

        if self._storage_dir is not None:
            (self._storage_dir / "artifacts").mkdir(parents=True, exist_ok=True)
            (self._storage_dir / "videos").mkdir(parents=True, exist_ok=True)
            self._db_path = self._storage_dir / "kitefin.db"
            self._init_sqlite()
            self._load_and_recover_runs()

    def _connect(self) -> sqlite3.Connection:
        assert self._db_path is not None
        conn = sqlite3.connect(str(self._db_path), timeout=30.0)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA synchronous=NORMAL;")
        return conn

    def _init_sqlite(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS runs (
                    run_id TEXT PRIMARY KEY,
                    status TEXT NOT NULL,
                    goal TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    payload_json TEXT NOT NULL
                )
                """
            )
            conn.execute("CREATE INDEX IF NOT EXISTS ix_runs_status ON runs (status)")
            conn.execute("CREATE INDEX IF NOT EXISTS ix_runs_created_at ON runs (created_at)")
            conn.commit()

    def _load_and_recover_runs(self) -> None:
        """Load persisted runs and mark any orphaned in-flight runs from a previous crash as FAILED."""
        with self._connect() as conn:
            rows = conn.execute("SELECT payload_json FROM runs").fetchall()

        recovered: list[RunRecord] = []
        for (payload_json,) in rows:
            try:
                record = RunRecord.model_validate_json(payload_json)
            except Exception:
                continue
            if record.status in {RunStatus.PENDING, RunStatus.RUNNING}:
                record.status = RunStatus.FAILED
                record.finished_at = utc_now()
                record.error = RunError(
                    code="SERVER_RESTARTED",
                    message="Run was interrupted by a process restart before completion",
                    category="SYSTEM_FAILURE",
                )
                recovered.append(record)
            self._runs[record.run_id] = record

        for rec in recovered:
            self._persist_run(rec)

    def save(self, record: RunRecord) -> RunRecord:
        with self._lock:
            self._runs[record.run_id] = record
            self._persist_run(record)
            return record.model_copy(deep=True)

    def get(self, run_id: str) -> RunRecord | None:
        with self._lock:
            record = self._runs.get(run_id)
            return record.model_copy(deep=True) if record is not None else None

    def get_many(self, run_ids: list[str]) -> tuple[list[RunRecord], list[str]]:
        found: list[RunRecord] = []
        not_found: list[str] = []
        with self._lock:
            for run_id in run_ids:
                record = self._runs.get(run_id)
                if record is None:
                    not_found.append(run_id)
                else:
                    found.append(record.model_copy(deep=True))
        return found, not_found

    def list_runs(
        self,
        *,
        status: RunStatus | str | None = None,
        goal: str | None = None,
        created_after: datetime | None = None,
        created_before: datetime | None = None,
        sort_direction: str = "desc",
        cursor: str | None = None,
        limit: int = 20,
    ) -> RunListResponse:
        bounded_limit = max(1, min(limit, 100))
        status_filter = RunStatus(status.upper()) if isinstance(status, str) else status
        goal_query = goal.strip().lower() if goal else None

        with self._lock:
            records = list(self._runs.values())

        filtered: list[RunRecord] = []
        for rec in records:
            if status_filter is not None and rec.status != status_filter:
                continue
            if goal_query and goal_query not in rec.goal.lower():
                continue
            if created_after is not None and rec.created_at < created_after:
                continue
            if created_before is not None and rec.created_at > created_before:
                continue
            filtered.append(rec)

        reverse = sort_direction.lower() != "asc"
        filtered.sort(key=lambda item: (item.created_at, item.run_id), reverse=reverse)
        total = len(filtered)

        start_index = 0
        if cursor:
            try:
                start_index = max(0, int(cursor))
            except ValueError:
                start_index = 0

        page = [item.model_copy(deep=True) for item in filtered[start_index : start_index + bounded_limit]]
        next_index = start_index + len(page)
        has_more = next_index < total
        return RunListResponse(
            data=page,
            pagination=PaginationInfo(
                total=total,
                next_cursor=str(next_index) if has_more else None,
                has_more=has_more,
            ),
        )

    def save_step_html(self, run_id: str, step: StepRecord, html: str) -> None:
        with self._lock:
            step.has_html = True
            if self._storage_dir is not None:
                target = self._storage_dir / "artifacts" / f"{run_id}_{step.step_id}.html"
                target.write_text(html, encoding="utf-8")
                step.html_path = str(target)
            else:
                self._html_artifacts[(run_id, step.step_id)] = html

    def save_step_screenshot(self, run_id: str, step: StepRecord, png_bytes: bytes) -> None:
        with self._lock:
            step.has_screenshot = True
            if self._storage_dir is not None:
                target = self._storage_dir / "artifacts" / f"{run_id}_{step.step_id}.png"
                target.write_bytes(png_bytes)
                step.screenshot_path = str(target)
            else:
                self._screenshot_artifacts[(run_id, step.step_id)] = png_bytes

    def get_step_html(self, run_id: str, step_id: str) -> str | None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                raise RunNotFoundError(run_id)
            for step in record.steps:
                if step.step_id == step_id:
                    if step.html_path:
                        path = Path(step.html_path)
                        return path.read_text(encoding="utf-8") if path.exists() else None
                    return self._html_artifacts.get((run_id, step_id))
        return None

    def get_step_screenshot(self, run_id: str, step_id: str) -> bytes | None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                raise RunNotFoundError(run_id)
            for step in record.steps:
                if step.step_id == step_id:
                    if step.screenshot_path:
                        path = Path(step.screenshot_path)
                        return path.read_bytes() if path.exists() else None
                    return self._screenshot_artifacts.get((run_id, step_id))
        return None

    def save_run_video(self, record: RunRecord, source_video_path: str | Path) -> str | None:
        src = Path(source_video_path)
        if not src.exists():
            return None
        with self._lock:
            if self._storage_dir is not None:
                dest = self._storage_dir / "videos" / f"{record.run_id}.webm"
                shutil.copy2(src, dest)
                record.video_path = str(dest)
            else:
                self._video_artifacts[record.run_id] = src.read_bytes()
                record.video_path = str(src)
            self._persist_run(record)
            return record.video_path

    def get_run_video(self, run_id: str) -> bytes | None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                raise RunNotFoundError(run_id)
            if record.run_id in self._video_artifacts:
                return self._video_artifacts[record.run_id]
            if record.video_path:
                path = Path(record.video_path)
                return path.read_bytes() if path.exists() else None
        return None

    def get_latest_screenshot(self, run_id: str) -> bytes | None:
        with self._lock:
            record = self._runs.get(run_id)
            if record is None:
                raise RunNotFoundError(run_id)
            for step in reversed(record.steps):
                if step.has_screenshot:
                    data = self.get_step_screenshot(run_id, step.step_id)
                    if data:
                        return data
        return None

    def prune_old_runs(self, *, max_age_hours: float = 168.0) -> int:
        """Delete terminal runs older than max_age_hours along with their stored artifacts."""
        cutoff = utc_now() - timedelta(hours=max_age_hours)
        removed = 0
        with self._lock:
            to_delete = [
                rec
                for rec in self._runs.values()
                if rec.status.is_terminal and rec.created_at < cutoff
            ]
            for rec in to_delete:
                self._runs.pop(rec.run_id, None)
                self._video_artifacts.pop(rec.run_id, None)
                for step in rec.steps:
                    self._html_artifacts.pop((rec.run_id, step.step_id), None)
                    self._screenshot_artifacts.pop((rec.run_id, step.step_id), None)
                    for path_str in (step.html_path, step.screenshot_path):
                        if path_str:
                            Path(path_str).unlink(missing_ok=True)
                if rec.video_path and self._storage_dir is not None:
                    Path(rec.video_path).unlink(missing_ok=True)
                removed += 1

            if self._db_path is not None and to_delete:
                with self._connect() as conn:
                    conn.executemany(
                        "DELETE FROM runs WHERE run_id = ?",
                        [(rec.run_id,) for rec in to_delete],
                    )
                    conn.commit()
        return removed

    def _persist_run(self, record: RunRecord) -> None:
        if self._db_path is None:
            return
        with self._connect() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO runs (run_id, status, goal, created_at, payload_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    record.run_id,
                    record.status.value,
                    record.goal,
                    record.created_at.isoformat(),
                    record.model_dump_json(),
                ),
            )
            conn.commit()
