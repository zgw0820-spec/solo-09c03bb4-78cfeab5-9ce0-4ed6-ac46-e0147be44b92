"""FastAPI 留档页后端：源/快照发现、归档任务、快照详情（实时 inode）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, Field

from . import __version__, store
from .config import Settings, get_settings
from .jobs import JobManager

WEB_INDEX = Path(__file__).resolve().parent / "web" / "index.html"


class ArchiveRequest(BaseModel):
    source: str = Field(..., min_length=1, description="sources/ 下的源目录名或绝对路径")
    old_snapshot: str | None = Field(default=None, description="可复用旧快照 ID")
    label: str | None = Field(default=None, max_length=120)
    inject_failure: bool = Field(default=False, description="故障注入：验证写入失败不发布")


def create_app(data_root: str | Path | Settings | None = None) -> FastAPI:
    settings = get_settings(data_root) if not isinstance(data_root, Settings) else data_root
    settings.ensure_layout()

    app = FastAPI(
        title="网关配置硬链接留档平台",
        version=__version__,
        description="选择封版源目录与旧快照，按内容+权限复用旧 inode 生成硬链接快照",
    )
    app.state.settings = settings
    app.state.jobs = JobManager(settings.data_root)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        return {
            "ok": True,
            "service": "gw-hardlink-archive",
            "version": __version__,
            "data_root": str(settings.data_root),
        }

    @app.get("/api/demo/preset")
    def demo_preset() -> dict[str, Any]:
        return store.read_demo_preset(settings.data_root)

    @app.post("/api/demo/nearfull/reset")
    def reset_nearfull() -> dict[str, Any]:
        """重建近满 inode 填充，把 EMLINK 演示名额恢复到设计值。

        同步执行（FastAPI 在线程池中运行）：约 3×65000 个填充硬链接，
        通常十余秒；网页“重置近满名额”按钮与核对脚本调用。
        """
        from .nearfull_demo import build_nearfull_demo

        try:
            info = build_nearfull_demo(
                settings.data_root,
                force_fill=True,
                progress=lambda msg: None,
            )
        except Exception as exc:  # noqa: BLE001 - 回传给页面
            raise HTTPException(
                status_code=500, detail=f"{type(exc).__name__}: {exc}"
            ) from exc
        return {"ok": True, "nearfull": info.to_dict()}

    @app.get("/api/sources")
    def get_sources() -> dict[str, Any]:
        return {"sources": store.list_sources(settings.data_root)}

    @app.get("/api/snapshots")
    def get_snapshots() -> dict[str, Any]:
        return {"snapshots": store.list_snapshots(settings.data_root)}

    @app.get("/api/snapshots/{snapshot_id}")
    def get_snapshot(snapshot_id: str) -> dict[str, Any]:
        try:
            return store.snapshot_detail(settings.data_root, snapshot_id)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/api/archive")
    def post_archive(req: ArchiveRequest) -> dict[str, Any]:
        # 入参立即校验，错误在创建任务前返回。
        try:
            _source_path, source_name = store.resolve_source_ref(settings.data_root, req.source)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except FileNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

        if req.old_snapshot:
            try:
                store.load_manifest(settings.data_root, req.old_snapshot)
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            except FileNotFoundError as exc:
                raise HTTPException(status_code=404, detail=f"旧快照不存在: {req.old_snapshot}") from exc

        job_id = app.state.jobs.create_archive_job(
            source_ref=req.source,
            old_snapshot_id=req.old_snapshot or None,
            label=req.label or None,
            inject_failure=req.inject_failure,
        )
        return {"job_id": job_id, "source_name": source_name}

    @app.get("/api/jobs")
    def list_jobs() -> dict[str, Any]:
        return {"jobs": app.state.jobs.list_recent()}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = app.state.jobs.get(job_id)
        if job is None:
            raise HTTPException(status_code=404, detail=f"任务不存在: {job_id}")
        return job.to_dict()

    @app.get("/", response_class=HTMLResponse)
    def index() -> HTMLResponse:
        try:
            html = WEB_INDEX.read_text(encoding="utf-8")
        except OSError as exc:
            return HTMLResponse(
                f"<h1>页面文件缺失: {WEB_INDEX}</h1><pre>{exc}</pre>", status_code=500
            )
        return HTMLResponse(html)

    @app.exception_handler(Exception)
    async def unhandled(_request: Any, exc: Exception) -> JSONResponse:
        return JSONResponse(status_code=500, content={"detail": f"{type(exc).__name__}: {exc}"})

    return app


# uvicorn app.main:app
app = create_app()
