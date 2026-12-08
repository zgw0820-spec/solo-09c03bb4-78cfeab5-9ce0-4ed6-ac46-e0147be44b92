"""运行配置：所有路径都位于同一个数据根目录下，确保硬链接不跨文件系统。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_DATA_ROOT = "/data"
FALLBACK_DATA_ROOT = ".archive-data"


def _default_data_root() -> Path:
    """默认数据根：优先 /data（容器 / Compose 卷）；不可创建/写入时回退 cwd。"""
    env = os.environ.get("ARCHIVE_DATA_ROOT")
    if env:
        return Path(env).expanduser()
    candidate = Path(DEFAULT_DATA_ROOT)
    try:
        candidate.mkdir(parents=True, exist_ok=True)
        probe = candidate / ".write-probe"
        probe.write_bytes(b"ok")
        probe.unlink()
        return candidate
    except OSError:
        return Path.cwd() / FALLBACK_DATA_ROOT


@dataclass(frozen=True)
class Settings:
    data_root: Path

    @property
    def sources_dir(self) -> Path:
        return self.data_root / "sources"

    @property
    def snapshots_dir(self) -> Path:
        return self.data_root / "snapshots"

    @property
    def staging_dir(self) -> Path:
        return self.data_root / "staging"

    @property
    def registry_dir(self) -> Path:
        return self.data_root / "registry"

    def ensure_layout(self) -> None:
        for d in (
            self.data_root,
            self.sources_dir,
            self.snapshots_dir,
            self.staging_dir,
            self.registry_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)


def get_settings(data_root: str | Path | None = None) -> Settings:
    if data_root is not None:
        root = Path(data_root).expanduser()
    else:
        root = _default_data_root()
    return Settings(data_root=root.resolve())
