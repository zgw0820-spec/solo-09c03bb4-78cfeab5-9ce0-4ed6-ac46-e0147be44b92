"""核心场景测试：硬链接分组一致性、按内容+权限复用旧 inode、
路径改名复用、拆分硬链接、失败原子性、旧快照原样、HTTP API 全流程。"""
from __future__ import annotations

import errno
import os
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import archive as A
from app import store
from app.config import get_settings
from app.main import create_app
from app.samples import V1_NAME, V2_NAME, build_demo_samples


# --------------------------------------------------------------------------- #
# 辅助
# --------------------------------------------------------------------------- #

def _write(path: Path, content: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _inode_map(tree: Path) -> dict[tuple[int, int], list[str]]:
    """返回快照树中 (dev, ino) -> 相对路径列表。"""
    scan = A.scan_tree(tree)
    out: dict[tuple[int, int], list[str]] = {}
    for f in scan.files:
        out.setdefault((f.dev, f.ino), []).append(f.rel)
    for paths in out.values():
        paths.sort()
    return out


def _wait_job(client: TestClient, job_id: str, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = client.get(f"/api/jobs/{job_id}").json()
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.2)
    raise AssertionError(f"任务 {job_id} 超时未结束")


# --------------------------------------------------------------------------- #
# 1. 基础：无旧快照留档，分组/权限/跳过项正确
# --------------------------------------------------------------------------- #

def test_basic_archive_preserves_groups_modes_and_skips(tmp_path: Path) -> None:
    data = tmp_path / "data"
    src = tmp_path / "src"
    _write(src / "conf" / "a.yaml", "alpha-content\n", 0o644)
    os.link(src / "conf" / "a.yaml", src / "conf" / "a-link.yaml")  # 硬链接组
    _write(src / "conf" / "b.sh", "#!/bin/sh\necho hi\n", 0o755)
    (src / "empty-dir").mkdir(parents=True)
    os.symlink("a.yaml", src / "conf" / "link-to-a")  # 应被跳过

    manifest = A.archive_snapshot(
        source_path=src, data_root=data, label="basic", source_name="src"
    )
    sid = manifest["id"]
    snap_dir = data / "snapshots" / sid
    assert (snap_dir / "snapshot.json").is_file()
    tree = snap_dir / "tree"

    st = manifest["stats"]
    assert st["dirs"] == 3  # 根 + conf + empty-dir
    assert st["file_paths"] == 3
    assert st["source_groups"] == 2
    assert st["snapshot_groups"] == 2
    assert st["skipped_other"] == 1
    assert st["new_groups"] == 2
    assert st["bytes_new_written"] == len(b"alpha-content\n") + len(b"#!/bin/sh\necho hi\n")

    imap = _inode_map(tree)
    linked = [paths for paths in imap.values() if "conf/a.yaml" in paths]
    assert len(linked) == 1
    assert set(linked[0]) == {"conf/a.yaml", "conf/a-link.yaml"}

    assert (tree / "conf" / "a.yaml").stat().st_mode & 0o7777 == 0o644
    assert (tree / "conf" / "b.sh").stat().st_mode & 0o7777 == 0o755
    assert (tree / "empty-dir").is_dir()
    assert not (tree / "conf" / "link-to-a").exists()  # 符号链接未进入快照

    # 清单记录的实际 inode 与实时 stat 一致
    for g in manifest["groups"]:
        live = os.stat(tree / g["paths"][0])
        assert (live.st_dev, live.st_ino) == (g["snapshot_dev"], g["snapshot_inode"])


# --------------------------------------------------------------------------- #
# 2. 核心场景：跨路径复用 + 拆分硬链接后的配对语义与数据量
# --------------------------------------------------------------------------- #

ING = "INGRESS-SHARED-CONTENT-0001\n"
GW = "GATEWAY-MAIN-CONTENT\n"
TOK = "TOKEN-SECRET-CONTENT\n"
NEW = "BRAND-NEW-CONTENT\n"


def _build_v1_v2(tmp_path: Path) -> tuple[Path, Path]:
    v1 = tmp_path / "v1"
    _write(v1 / "routes" / "ingress.yaml", ING, 0o644)
    os.link(v1 / "routes" / "ingress.yaml", v1 / "routes" / "ingress-alias.yaml")
    _write(v1 / "cfg" / "gw.yaml", GW, 0o644)
    _write(v1 / "sec" / "t.yaml", TOK, 0o600)
    os.link(v1 / "sec" / "t.yaml", v1 / "sec" / "t-bak.yaml")

    v2 = tmp_path / "v2"
    # H1 被拆分：两份相同内容变成两个独立 inode，且路径全部改变
    _write(v2 / "routes" / "v2" / "ingress-main.yaml", ING, 0o644)
    _write(v2 / "routes" / "v2" / "ingress-copy.yaml", ING, 0o644)
    # 单文件仅改路径
    _write(v2 / "config" / "gw.yaml", GW, 0o644)
    # H2 仍为硬链接组，整体迁移路径，权限 0600
    _write(v2 / "secrets2" / "token.yaml", TOK, 0o600)
    os.link(v2 / "secrets2" / "token.yaml", v2 / "secrets2" / "token-mirror.yaml")
    # 全新内容
    _write(v2 / "new.yaml", NEW, 0o644)
    return v1, v2


def test_reuse_rename_and_split_hardlinks(tmp_path: Path) -> None:
    data = tmp_path / "data"
    v1, v2 = _build_v1_v2(tmp_path)

    m1 = A.archive_snapshot(source_path=v1, data_root=data, label="baseline", source_name="v1")
    s1_tree = data / "snapshots" / m1["id"] / "tree"
    h1_ino = os.stat(s1_tree / "routes" / "ingress.yaml").st_ino
    h2_ino = os.stat(s1_tree / "sec" / "t.yaml").st_ino
    gw_ino = os.stat(s1_tree / "cfg" / "gw.yaml").st_ino
    old_before = store.snapshot_file_checksums(data, m1["id"])

    m2 = A.archive_snapshot(
        source_path=v2, data_root=data, old_snapshot_id=m1["id"],
        label="split", source_name="v2",
    )
    st = m2["stats"]
    # 5 个源分组：2 个拆分后的 ingress 单文件组 + gw + token 组 + new
    assert st["source_groups"] == 5
    assert st["snapshot_groups"] == 5  # 分组严格 1:1，未合并
    # 键 ING 在旧快照只有 1 个 inode -> 2 个拆分源组中恰有 1 个复用；
    # gw、token 组各复用 1 个 -> 共 3 个复用组；其余 2 个写新 inode。
    assert st["reused_groups"] == 3
    assert st["new_groups"] == 2
    assert st["bytes_reused"] == len(ING) + len(GW) + len(TOK)
    assert st["bytes_new_written"] == len(ING) + len(NEW)
    assert st["bytes_content_total"] == 2 * len(ING) + len(GW) + len(TOK) + len(NEW)

    t2 = data / "snapshots" / m2["id"] / "tree"
    im = os.stat(t2 / "routes" / "v2" / "ingress-main.yaml")
    ic = os.stat(t2 / "routes" / "v2" / "ingress-copy.yaml")
    assert im.st_ino != ic.st_ino  # 拆分后的分组在新快照中仍为两个 inode
    assert {im.st_ino, ic.st_ino} & {h1_ino}  # 恰有一个复用旧 H1 inode
    assert len({im.st_ino, ic.st_ino} & {h1_ino}) == 1

    # 改路径的单文件命中旧 inode
    assert os.stat(t2 / "config" / "gw.yaml").st_ino == gw_ino
    # 迁移路径的硬链接组保持分组并复用 H2
    tt = os.stat(t2 / "secrets2" / "token.yaml")
    tm = os.stat(t2 / "secrets2" / "token-mirror.yaml")
    assert tt.st_ino == tm.st_ino == h2_ino
    assert tt.st_mode & 0o7777 == 0o600
    # 新内容是全新 inode
    assert os.stat(t2 / "new.yaml").st_ino not in {h1_ino, h2_ino, gw_ino}

    # 新快照自身的分组结构与 v2 源目录一致（按路径集合核对）
    imap = _inode_map(t2)
    group_paths = {tuple(sorted(p)) for p in imap.values()}
    assert ("routes/v2/ingress-main.yaml",) in group_paths
    assert ("routes/v2/ingress-copy.yaml",) in group_paths
    assert ("secrets2/token-mirror.yaml", "secrets2/token.yaml") in group_paths

    # 旧快照内容、权限、各路径 inode 完全不变
    old_after = store.snapshot_file_checksums(data, m1["id"])
    assert old_after == old_before


# --------------------------------------------------------------------------- #
# 3. 写入失败 / 故障注入：不发布、无残留、旧快照完好
# --------------------------------------------------------------------------- #

def test_injected_write_failure_atomic_no_publish(tmp_path: Path) -> None:
    data = tmp_path / "data"
    src = tmp_path / "src"
    _write(src / "a.txt", "x" * 4096)
    _write(src / "b.txt", "y" * 4096)

    with pytest.raises(OSError) as excinfo:
        A.archive_snapshot(source_path=src, data_root=data, inject_failure=True)
    assert excinfo.value.errno == errno.ENOSPC

    assert (data / "snapshots").exists()
    assert list((data / "snapshots").iterdir()) == []
    assert list((data / "staging").glob("build-*")) == []


def test_real_link_failure_rolls_back_and_keeps_old(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    v1, v2 = _build_v1_v2(tmp_path)
    m1 = A.archive_snapshot(source_path=v1, data_root=data, label="baseline", source_name="v1")
    old_before = store.snapshot_file_checksums(data, m1["id"])
    old_tree = data / "snapshots" / m1["id"] / "tree"
    real_link = os.link

    def failing_link(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        if str(src).startswith(str(old_tree)):
            raise OSError(errno.EACCES, "simulated link permission failure")
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(A.os, "link", failing_link)
    with pytest.raises(A.ArchiveError):
        A.archive_snapshot(
            source_path=v2, data_root=data, old_snapshot_id=m1["id"], label="bad"
        )

    assert list((data / "snapshots").iterdir()) == [data / "snapshots" / m1["id"]]
    assert list((data / "staging").glob("build-*")) == []
    assert store.snapshot_file_checksums(data, m1["id"]) == old_before


# --------------------------------------------------------------------------- #
# 4. 跨设备硬链接不可用时回退复制，分组仍保持
# --------------------------------------------------------------------------- #

def test_cross_device_link_falls_back_to_copy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path / "data"
    v1, v2 = _build_v1_v2(tmp_path)
    m1 = A.archive_snapshot(source_path=v1, data_root=data, label="baseline", source_name="v1")
    old_tree = data / "snapshots" / m1["id"] / "tree"
    real_link = os.link

    def exdev_link(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        if str(src).startswith(str(old_tree)):
            raise OSError(errno.EXDEV, "cross-device link")
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(A.os, "link", exdev_link)
    m2 = A.archive_snapshot(
        source_path=v2, data_root=data, old_snapshot_id=m1["id"], label="fallback"
    )
    st = m2["stats"]
    # 所有“本应复用”的 3 个分组都回退为新写；连同原本就新建的 2 组，共 5 个新 inode
    assert st["reused_groups"] == 0
    assert st["new_groups"] == 5
    fallback_groups = [g for g in m2["groups"] if g.get("fallback") == "cross-device-copy"]
    assert len(fallback_groups) == 3
    tree = data / "snapshots" / m2["id"] / "tree"
    imap = _inode_map(tree)
    # 分组结构依旧与 v2 一致（token 组仍两两同 inode，拆分文件仍不同）
    token_inos = {k for k, p in imap.items() if "secrets2/token.yaml" in p}
    assert len(token_inos) == 1
    inos = {os.stat(tree / "routes/v2/ingress-main.yaml").st_ino,
            os.stat(tree / "routes/v2/ingress-copy.yaml").st_ino}
    assert len(inos) == 2


# --------------------------------------------------------------------------- #
# 5. 完整内置样例 + FastAPI HTTP 全流程
# --------------------------------------------------------------------------- #

def test_demo_samples_and_api_flow(tmp_path: Path) -> None:
    data_root = tmp_path / "data"
    settings = get_settings(data_root)
    result = build_demo_samples(settings)

    app = create_app(settings)
    with TestClient(app) as client:
        health = client.get("/api/health").json()
        assert health["ok"] is True
        assert health["data_root"] == str(data_root.resolve())

        sources = client.get("/api/sources").json()["sources"]
        names = {s["name"] for s in sources}
        assert {V1_NAME, V2_NAME} <= names
        v2_info = next(s for s in sources if s["name"] == V2_NAME)
        assert v2_info["sealed"] is True

        snapshots = client.get("/api/snapshots").json()["snapshots"]
        labels = {s.get("label") for s in snapshots}
        assert {"baseline-v1", "split-demo-v2"} <= labels

        # 预生成的拆分示例：核对关键统计（与人工核算一致）
        detail = client.get(f"/api/snapshots/{result.split_example_snapshot_id}").json()
        m = detail["manifest"]
        st = m["stats"]
        assert st["source_groups"] == 13
        assert st["reused_groups"] == 9
        assert st["new_groups"] == 4
        # S2 清单只统计 v2 源，v2 含 1 个被跳过的符号链接
        assert st["skipped_other"] == 1
        assert st["bytes_new_written"] > 0
        # 实时行里有真实 inode
        assert detail["files"] and all("inode" in f for f in detail["files"])
        ingress_rows = [f for f in detail["files"] if f["path"].startswith("routes/v2/ingress")]
        assert len(ingress_rows) == 2
        assert len({f["inode"] for f in ingress_rows}) == 2  # 拆分后两个不同 inode
        reused_ing = [f for f in ingress_rows if f["reused"]]
        assert len(reused_ing) == 1  # 恰好一份复用旧 H1
        assert reused_ing[0]["old_inode"] is not None

        # 通过网页同款 API 再生成一次（轮询任务）
        r = client.post(
            "/api/archive",
            json={"source": V2_NAME, "old_snapshot": result.baseline_snapshot_id, "label": "api-rerun"},
        )
        assert r.status_code == 200
        job = _wait_job(client, r.json()["job_id"])
        assert job["status"] == "succeeded", job.get("error")
        new_id = job["result"]["id"]
        assert new_id != result.split_example_snapshot_id
        new_detail = client.get(f"/api/snapshots/{new_id}").json()
        assert new_detail["manifest"]["stats"]["reused_groups"] == 9
        assert new_detail["manifest"]["stats"]["bytes_new_written"] == st["bytes_new_written"]

        # 故障注入任务：失败且不新增快照
        before_ids = {s["id"] for s in client.get("/api/snapshots").json()["snapshots"]}
        r = client.post(
            "/api/archive",
            json={"source": V2_NAME, "old_snapshot": result.baseline_snapshot_id, "inject_failure": True},
        )
        job2 = _wait_job(client, r.json()["job_id"])
        assert job2["status"] == "failed"
        assert "ENOSPC" in job2["error"] or "写入失败" in job2["error"] or "injected" in job2["error"]
        after_ids = {s["id"] for s in client.get("/api/snapshots").json()["snapshots"]}
        assert after_ids == before_ids

        # 错误入参
        assert client.post("/api/archive", json={"source": "does-not-exist"}).status_code == 404
        assert client.post(
            "/api/archive", json={"source": V2_NAME, "old_snapshot": "missing-id"}
        ).status_code == 404
        assert client.get("/api/snapshots/not-a-valid-id!").status_code in (400, 404)
        assert client.get("/api/snapshots/..%2F..%2Fetc").status_code in (400, 404)

        # 首页可访问且包含关键文案
        page = client.get("/")
        assert page.status_code == 200
        assert "硬链接" in page.text and "inode" in page.text and "新增文件数据量" in page.text

    # 磁盘层面确认失败任务没有留下 build 目录
    assert list((data_root / "staging").glob("build-*")) == []


def test_demo_preset_endpoint(tmp_path: Path) -> None:
    settings = get_settings(tmp_path / "data")
    result = build_demo_samples(settings)
    app = create_app(settings)
    with TestClient(app) as client:
        preset = client.get("/api/demo/preset").json()
        assert preset["source"] == V2_NAME
        assert preset["old_snapshot"] == result.baseline_snapshot_id
        assert preset["example_snapshot_id"] == result.split_example_snapshot_id
