"""数据根目录的发现与读取：源目录、快照清单、实时 inode 行。"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .archive import MANIFEST_NAME, TREE_DIRNAME, scan_tree

SNAPSHOT_ID_RE = re.compile(r"^[A-Za-z0-9._-]+$")
DEMO_PRESET_NAME = "demo-preset.json"


def now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- #
# 路径解析
# --------------------------------------------------------------------------- #

def resolve_source_ref(data_root: Path, ref: str) -> tuple[Path, str]:
    """把网页/CLI 传入的 source 引用解析为 ``(绝对路径, 展示名)``。

    优先匹配 ``<data_root>/sources/<ref>``（网页下拉只传名字）；
    否则按文件系统路径处理（CLI / 测试可传任意目录）。
    """
    ref = (ref or "").strip()
    if not ref:
        raise ValueError("未指定源目录")

    candidate = (data_root / "sources" / ref)
    if not ref.startswith(("/", "\\")) and candidate.is_dir():
        return candidate.resolve(), ref

    p = Path(ref).expanduser()
    if not p.is_absolute():
        p = Path.cwd() / p
    p = p.resolve()
    if not p.is_dir():
        raise FileNotFoundError(f"源目录不存在: {ref}")
    # 若恰好在 sources 根下，展示名用目录名。
    try:
        p.relative_to((data_root / "sources").resolve())
        name = p.name
    except ValueError:
        name = p.name
    return p, name


def snapshot_dir(data_root: Path, snapshot_id: str) -> Path:
    if not snapshot_id or not SNAPSHOT_ID_RE.match(snapshot_id) or snapshot_id in (".", ".."):
        raise ValueError(f"非法快照 ID: {snapshot_id!r}")
    return data_root / "snapshots" / snapshot_id


def load_manifest(data_root: Path, snapshot_id: str) -> dict[str, Any]:
    path = snapshot_dir(data_root, snapshot_id) / MANIFEST_NAME
    if not path.is_file():
        raise FileNotFoundError(f"快照不存在: {snapshot_id}")
    with open(path, "r", encoding="utf-8") as fh:
        return json.load(fh)


# --------------------------------------------------------------------------- #
# 源目录列表
# --------------------------------------------------------------------------- #

def read_release(source_path: Path) -> dict[str, Any] | None:
    for name in ("RELEASE.json", "seal.json"):
        f = source_path / name
        if f.is_file():
            try:
                data = json.loads(f.read_text(encoding="utf-8"))
                if isinstance(data, dict):
                    data["_marker"] = name
                    return data
            except (json.JSONDecodeError, OSError):
                continue
    if (source_path / "SEALED").is_file():
        return {"sealed": True, "_marker": "SEALED"}
    return None


def list_sources(data_root: Path) -> list[dict[str, Any]]:
    sources_root = data_root / "sources"
    if not sources_root.is_dir():
        return []
    out: list[dict[str, Any]] = []
    for child in sorted(sources_root.iterdir(), key=lambda p: p.name):
        if not child.is_dir() or child.is_symlink():
            continue
        try:
            scan = scan_tree(child)
        except OSError:
            continue
        release = read_release(child)
        file_bytes = sum(f.size for f in scan.files)
        st = child.stat()
        out.append(
            {
                "name": child.name,
                "path": str(child),
                "sealed": bool(release and release.get("sealed") is not False and release),
                "release": release,
                "dirs": len(scan.dirs),
                "file_paths": len(scan.files),
                "groups": len({(f.dev, f.ino) for f in scan.files}),
                "skipped_other": len(scan.skipped),
                "file_bytes": file_bytes,
                "mtime": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
            }
        )
    return out


# --------------------------------------------------------------------------- #
# 快照列表与详情
# --------------------------------------------------------------------------- #

def _summary_from_manifest(m: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": m.get("id"),
        "created_at": m.get("created_at"),
        "label": m.get("label", ""),
        "source_name": (m.get("source") or {}).get("name", ""),
        "old_snapshot_id": m.get("old_snapshot_id"),
        "old_snapshot_label": m.get("old_snapshot_label", ""),
        "stats": m.get("stats", {}),
    }


def list_snapshots(data_root: Path) -> list[dict[str, Any]]:
    root = data_root / "snapshots"
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for child in root.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        mf = child / MANIFEST_NAME
        if not mf.is_file():
            continue  # 未发布完成的残留（正常流程不会出现）
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        items.append(_summary_from_manifest(m))
    items.sort(key=lambda x: x.get("created_at") or "", reverse=True)
    return items


def live_file_rows(data_root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """实时 stat 快照树，返回每条路径的真实 inode / 权限，并关联分组与复用信息。"""
    sid = manifest["id"]
    tree = snapshot_dir(data_root, sid) / TREE_DIRNAME
    scan = scan_tree(tree)

    path_to_group: dict[str, dict[str, Any]] = {}
    for g in manifest.get("groups", []):
        for rel in g.get("paths", []):
            path_to_group[rel] = g

    rows: list[dict[str, Any]] = []
    for f in scan.files:
        g = path_to_group.get(f.rel)
        rows.append(
            {
                "path": f.rel,
                "inode": f.ino,
                "dev": f.dev,
                "mode": f.mode,
                "mode_octal": format(f.mode & 0o7777, "04o"),
                "size": f.size,
                "mtime_ns": f.mtime_ns,
                "sha256": (g or {}).get("sha256"),
                "gid": (g or {}).get("gid"),
                "link_count": (g or {}).get("link_count", 1),
                "reused": bool((g or {}).get("reused")),
                "old_snapshot_id": (g or {}).get("old_snapshot_id"),
                "old_inode": (g or {}).get("old_inode"),
                "primary_old_inode": (g or {}).get("primary_old_inode"),
                "old_paths": (g or {}).get("old_paths", []),
                "fallback": (g or {}).get("fallback"),
                "reuse_switched": bool((g or {}).get("reuse_switched")),
                "emlink_recovered": bool((g or {}).get("emlink_recovered")),
                "reuse_events": (g or {}).get("reuse_events", []),
            }
        )
    rows.sort(key=lambda r: r["path"])
    return rows


def snapshot_detail(data_root: Path, snapshot_id: str) -> dict[str, Any]:
    manifest = load_manifest(data_root, snapshot_id)
    files = live_file_rows(data_root, manifest)
    old_summary: dict[str, Any] | None = None
    old_id = manifest.get("old_snapshot_id")
    if old_id:
        try:
            old_manifest = load_manifest(data_root, old_id)
            old_summary = _summary_from_manifest(old_manifest)
        except (FileNotFoundError, ValueError):
            old_summary = None
    return {
        "manifest": manifest,
        "files": files,
        "old_summary": old_summary,
    }


# --------------------------------------------------------------------------- #
# 样例预设（由 scripts/init_samples.py 写入）
# --------------------------------------------------------------------------- #

def read_demo_preset(data_root: Path) -> dict[str, Any]:
    p = data_root / "registry" / DEMO_PRESET_NAME
    if not p.is_file():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError):
        return {}


def write_demo_preset(data_root: Path, preset: dict[str, Any]) -> Path:
    reg = data_root / "registry"
    reg.mkdir(parents=True, exist_ok=True)
    p = reg / DEMO_PRESET_NAME
    p.write_text(json.dumps(preset, ensure_ascii=False, indent=2), encoding="utf-8")
    return p


def snapshot_file_checksums(data_root: Path, snapshot_id: str) -> dict[str, dict[str, Any]]:
    """返回快照树 ``相对路径 -> {sha256, mode, inode}``，用于完整性核对。"""
    import hashlib

    tree = snapshot_dir(data_root, snapshot_id) / TREE_DIRNAME
    scan = scan_tree(tree)
    out: dict[str, dict[str, Any]] = {}
    for f in scan.files:
        h = hashlib.sha256()
        with open(f.path, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        out[f.rel] = {
            "sha256": h.hexdigest(),
            "mode": f.mode,
            "inode": f.ino,
            "size": f.size,
        }
    return out
