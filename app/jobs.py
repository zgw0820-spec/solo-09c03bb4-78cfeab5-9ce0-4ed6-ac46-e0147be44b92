"""轻量后台归档任务：线程执行 + 内存状态 + 进度日志（快照本身持久化在卷上）。"""
from __future__ import annotations

import threading
import traceback
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from . import archive as archive_mod
from . import store


def _now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


class ArchiveJob:
    def __init__(self, job_id: str, request: dict[str, Any]):
        self.id = job_id
        self.request = request
        self.status = "queued"  # queued | running | succeeded | failed
        self.percent = 0
        self.stage = "queued"
        self.message = "排队中"
        self.logs: list[dict[str, str]] = []
        self.result: dict[str, Any] | None = None
        self.error: str | None = None
        self.created_at = _now()
        self.started_at: str | None = None
        self.finished_at: str | None = None

    def add_log(self, stage: str, message: str, percent: int | None = None) -> None:
        self.stage = stage
        self.message = message
        if percent is not None:
            self.percent = percent
        self.logs.append({"at": _now(), "stage": stage, "message": message})
        if len(self.logs) > 300:
            self.logs = self.logs[-300:]

    def to_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "request": self.request,
            "status": self.status,
            "percent": self.percent,
            "stage": self.stage,
            "message": self.message,
            "logs": self.logs,
            "result": self.result,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
        }


class JobManager:
    def __init__(self, data_root: Path):
        self.data_root = Path(data_root)
        self._jobs: dict[str, ArchiveJob] = {}
        self._lock = threading.Lock()

    def create_archive_job(
        self,
        *,
        source_ref: str,
        old_snapshot_id: str | None,
        label: str | None,
        inject_failure: bool,
    ) -> str:
        job_id = uuid.uuid4().hex[:12]
        job = ArchiveJob(
            job_id,
            {
                "source": source_ref,
                "old_snapshot": old_snapshot_id,
                "label": label or "",
                "inject_failure": bool(inject_failure),
            },
        )
        with self._lock:
            self._jobs[job_id] = job

        thread = threading.Thread(
            target=self._run,
            args=(job_id, source_ref, old_snapshot_id, label, inject_failure),
            daemon=True,
            name=f"archive-{job_id}",
        )
        thread.start()
        return job_id

    def get(self, job_id: str) -> ArchiveJob | None:
        with self._lock:
            return self._jobs.get(job_id)

    def list_recent(self, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            jobs = sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)
            return [j.to_dict() for j in jobs[:limit]]

    def _run(
        self,
        job_id: str,
        source_ref: str,
        old_snapshot_id: str | None,
        label: str | None,
        inject_failure: bool,
    ) -> None:
        job = self._jobs[job_id]
        job.status = "running"
        job.started_at = _now()
        job.add_log("start", "任务开始")

        def progress(stage: str, message: str, **extra: Any) -> None:
            job.add_log(stage, message, percent=extra.get("percent"))

        try:
            source_path, source_name = store.resolve_source_ref(self.data_root, source_ref)
            job.add_log("resolve", f"源目录解析为 {source_path}（名称 {source_name}）", percent=2)

            if old_snapshot_id:
                # 提前校验旧快照存在，给出明确错误。
                store.load_manifest(self.data_root, old_snapshot_id)
                job.add_log("resolve", f"旧快照 {old_snapshot_id} 可用", percent=5)

            manifest = archive_mod.archive_snapshot(
                source_path=source_path,
                data_root=self.data_root,
                old_snapshot_id=old_snapshot_id or None,
                label=label or None,
                inject_failure=inject_failure,
                source_name=source_name,
                on_progress=progress,
            )
            job.result = {
                "id": manifest["id"],
                "created_at": manifest["created_at"],
                "label": manifest.get("label", ""),
                "source_name": manifest["source"]["name"],
                "old_snapshot_id": manifest.get("old_snapshot_id"),
                "stats": manifest["stats"],
            }
            job.status = "succeeded"
            job.percent = 100
            job.add_log("done", f"快照 {manifest['id']} 发布成功")
        except Exception as exc:  # noqa: BLE001 - 任何失败都要回传给页面
            job.status = "failed"
            job.error = f"{type(exc).__name__}: {exc}"
            job.add_log("failed", f"归档失败，未发布新快照：{job.error}")
            job.logs.append(
                {"at": _now(), "stage": "traceback", "message": traceback.format_exc(limit=4)}
            )
        finally:
            job.finished_at = _now()
