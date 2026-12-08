"""EMLINK 复用修复测试：

- 一组路径链接到近满旧 inode 中途 EMLINK 时，回滚本组已加链接并改试
  同键另一个能容纳整组的旧 inode，整单成功；
- 内容与权限完全相同的独立源组 / 旧 inode 始终 1:1 分开，绝不合并；
- 真实内核 EMLINK 的近满演示场景（大组改链另一旧 inode、小组卡边复用、
  紧组名额不足复制）；
- 两个归档单并发争用同一近满 inode 时，回滚 / 改试 / 复制语义正确且不失败。
"""
from __future__ import annotations

import errno
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from app import archive as A
from app import store
from app.nearfull_demo import (
    NF_V2_NAME,
    build_nearfull_demo,
    reset_nearfull_fill,
)


def _write(path: Path, content: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


# --------------------------------------------------------------------------- #
# 1. 注入式 EMLINK：部分链接 -> 回滚 -> 改用另一个旧 inode
# --------------------------------------------------------------------------- #

BIG = "EMLINK-SWITCH-CONTENT-0001\n"


def test_emlink_mid_group_rolls_back_and_switches_old_inode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "data"
    old_src = tmp_path / "oldv1"
    new_src = tmp_path / "newv2"

    # 旧基线：同一 (内容, 0644) 的两个独立硬链接组 -> O1 / O2。
    _write(old_src / "a" / "big-primary.yaml", BIG)
    os.link(old_src / "a" / "big-primary.yaml", old_src / "a" / "big-primary-bak.yaml")
    _write(old_src / "b" / "big-backup.yaml", BIG)
    os.link(old_src / "b" / "big-backup.yaml", old_src / "b" / "big-backup-bak.yaml")

    m1 = A.archive_snapshot(
        source_path=old_src, data_root=data, label="base", source_name="oldv1"
    )
    base_tree = data / "snapshots" / m1["id"] / "tree"
    o1 = os.stat(base_tree / "a" / "big-primary.yaml").st_ino
    o2 = os.stat(base_tree / "b" / "big-backup.yaml").st_ino
    assert o1 != o2

    # 新源：一个 5 路径的大硬链接组，同内容同权限。
    first = new_src / "edge" / "node-00.yaml"
    _write(first, BIG)
    for i in range(1, 5):
        p = new_src / "edge" / f"node-{i:02d}.yaml"
        p.parent.mkdir(parents=True, exist_ok=True)
        os.link(first, p)

    real_link = os.link
    calls = {"o1": 0}

    def emlink_link(src: str, dst: str, *args: Any, **kwargs: Any) -> None:
        if os.stat(src).st_ino == o1:
            calls["o1"] += 1
            if calls["o1"] <= 2:  # 前 2 条真链上，第 3 条模拟 EMLINK
                return real_link(src, dst, *args, **kwargs)
            raise OSError(errno.EMLINK, "simulated EMLINK on near-full O1")
        return real_link(src, dst, *args, **kwargs)

    monkeypatch.setattr(A.os, "link", emlink_link)
    m2 = A.archive_snapshot(
        source_path=new_src,
        data_root=data,
        old_snapshot_id=m1["id"],
        label="emlink-switch",
        source_name="newv2",
    )

    g = m2["groups"][0]
    tree2 = data / "snapshots" / m2["id"] / "tree"
    actual_inos = {os.stat(tree2 / rel).st_ino for rel in g["paths"]}

    # 整组 5 条路径仍是一个 inode，且全部指向“另一个”旧 inode O2。
    assert len(g["paths"]) == 5
    assert actual_inos == {o2}
    assert g["reused"] is True
    assert g["old_inode"] == o2
    assert g["primary_old_inode"] == o1
    assert g["reuse_switched"] is True
    assert g["emlink_recovered"] is True
    events = [(e["event"], e.get("links_rolled_back")) for e in g["reuse_events"]]
    assert ("emlink-rollback", 2) in events
    assert any(e["event"] == "linked-switched" for e in g["reuse_events"])

    st = m2["stats"]
    assert st["emlink_groups"] == 1
    assert st["emlink_recovered_groups"] == 1
    assert st["reuse_switched_groups"] == 1
    assert st["reused_groups"] == 1 and st["new_groups"] == 0

    # 回滚干净：O1 的 nlink 回到基线的 2（本组的 2 个临时入口已撤）。
    assert os.stat(base_tree / "a" / "big-primary.yaml").st_nlink == 2
    # O2 承接整组 5 个新入口：2 + 5 = 7。
    assert os.stat(base_tree / "b" / "big-backup.yaml").st_nlink == 7
    assert list((data / "staging").glob("build-*")) == []


# --------------------------------------------------------------------------- #
# 2. 同内容同权限的独立组：1:1 配对到不同旧 inode，绝不合并
# --------------------------------------------------------------------------- #

def test_identical_content_independent_groups_stay_separate(tmp_path: Path) -> None:
    data = tmp_path / "data"
    old_src = tmp_path / "old"
    new_src = tmp_path / "new"
    CONTENT = "SAME-CONTENT-FOR-INDEPENDENT-GROUPS\n"

    # 旧源有两个互相独立的单文件组（不同 inode），内容与权限完全相同。
    _write(old_src / "old" / "g1.yaml", CONTENT, 0o644)
    _write(old_src / "old" / "g2.yaml", CONTENT, 0o644)
    m1 = A.archive_snapshot(source_path=old_src, data_root=data, label="base")
    bt = data / "snapshots" / m1["id"] / "tree"
    o1 = os.stat(bt / "old" / "g1.yaml").st_ino
    o2 = os.stat(bt / "old" / "g2.yaml").st_ino
    assert o1 != o2

    # 新源同样是两个独立单文件组（路径全改），内容权限不变。
    _write(new_src / "new" / "a.yaml", CONTENT, 0o644)
    _write(new_src / "new" / "b.yaml", CONTENT, 0o644)
    m2 = A.archive_snapshot(
        source_path=new_src, data_root=data, old_snapshot_id=m1["id"], label="new"
    )
    assert m2["stats"]["source_groups"] == 2
    assert m2["stats"]["snapshot_groups"] == 2
    assert m2["stats"]["reused_groups"] == 2
    t2 = data / "snapshots" / m2["id"] / "tree"
    ia = os.stat(t2 / "new" / "a.yaml").st_ino
    ib = os.stat(t2 / "new" / "b.yaml").st_ino
    assert {ia, ib} == {o1, o2}  # 两个新组分别链到两个不同旧 inode
    assert ia != ib


# --------------------------------------------------------------------------- #
# 3. 真实内核 EMLINK：近满演示模块的大 / 小 / 紧三组完整结局
# --------------------------------------------------------------------------- #

def test_nearfull_real_emlink_demo_outcomes(tmp_path: Path) -> None:
    data = tmp_path / "data"
    info = build_nearfull_demo(data, progress=lambda _m: None)

    v2 = data / "sources" / NF_V2_NAME
    m = A.archive_snapshot(
        source_path=v2,
        data_root=data,
        old_snapshot_id=info.baseline_snapshot_id,
        label="pytest-nearfull",
        source_name=NF_V2_NAME,
    )
    tree = data / "snapshots" / m["id"] / "tree"
    oi = info.old_inodes

    bg = next(g for g in m["groups"] if g["paths"][0].startswith("edge/big/"))
    sg = next(g for g in m["groups"] if g["paths"][0].startswith("edge/small/"))
    tg = next(g for g in m["groups"] if g["paths"][0].startswith("edge/tight/"))

    # 大组 8 路径一个 inode；首选近满 O_B1 真实 EMLINK 回滚后改链充足 O_B2。
    assert len(bg["paths"]) == 8
    assert len({os.stat(tree / p).st_ino for p in bg["paths"]}) == 1
    assert bg["primary_old_inode"] == oi["big_primary"]
    assert bg["old_inode"] == oi["big_backup"]
    assert (tree / bg["paths"][0]).stat().st_ino == oi["big_backup"]
    assert bg["reuse_switched"] is True
    assert bg["emlink_recovered"] is True

    # 小组 2 路径卡边复用仅剩 2 名额的 O_S，nlink 恰好达到 65000。
    assert sg["reused"] is True
    assert sg["old_inode"] == oi["small"]
    assert len({os.stat(tree / p).st_ino for p in sg["paths"]}) == 1
    base_tree = data / "snapshots" / info.baseline_snapshot_id / "tree"
    assert (base_tree / info.old_rel_paths["small"][0]).stat().st_nlink == A.LINUX_LINK_MAX

    # 紧组 0600、O_T 仅剩 1 名额：EMLINK 回滚后无候选 -> 复制新 inode。
    assert tg["reused"] is False
    assert tg["fallback"] == "link-capacity-copy"
    assert len({os.stat(tree / p).st_ino for p in tg["paths"]}) == 1
    assert (tree / tg["paths"][0]).stat().st_ino != oi["tight"]

    st = m["stats"]
    assert st["emlink_groups"] == 2          # 大组 + 紧组都撞到真实 EMLINK
    assert st["emlink_recovered_groups"] == 1  # 仅大组找到另一旧 inode
    assert st["reuse_switched_groups"] == 1
    assert st["link_capacity_copy_groups"] == 1
    assert st["bytes_new_written"] == info.expected_new_bytes == 655

    # 旧快照内容 / 权限 / 各旧路径 inode 保持原样（nlink 的预期变化除外）。
    before = store.snapshot_file_checksums(data, info.baseline_snapshot_id)
    assert before[info.old_rel_paths["big_primary"][0]]["mode"] == 0o644
    assert before[info.old_rel_paths["tight"][0]]["mode"] == 0o600
    assert list((data / "staging").glob("build-*")) == []

    # 清理含 6×65000 填充入口的临时数据（只读封版目录需先恢复写位）。
    A.force_rmtree(data)


# --------------------------------------------------------------------------- #
# 4. 两单并发争用同一近满 inode：都成功，回滚/复用/复制语义不变
# --------------------------------------------------------------------------- #

def test_concurrent_archives_contend_near_full_inode(tmp_path: Path) -> None:
    data = tmp_path / "data"
    old_src = tmp_path / "oldc"
    new_src = tmp_path / "newc"
    CONTENT = "CONCURRENT-NEARFULL-CONTENT\n"

    _write(old_src / "c" / "token-a.yaml", CONTENT, 0o644)
    os.link(old_src / "c" / "token-a.yaml", old_src / "c" / "token-b.yaml")
    m1 = A.archive_snapshot(source_path=old_src, data_root=data, label="base-c")
    base_tree = data / "snapshots" / m1["id"] / "tree"
    rep = base_tree / "c" / "token-a.yaml"
    o_c = rep.stat().st_ino

    # 把唯一旧 inode 顶到距上限仅 2 个名额（与每个新分组的路径数相同）。
    from app.nearfull_demo import _fill_near_full

    _fill_near_full(rep, "contend", 2, data / "link-fill", force=False)
    before_checksums = store.snapshot_file_checksums(data, m1["id"])

    _write(new_src / "n" / "svc.yaml", CONTENT, 0o644)
    os.link(new_src / "n" / "svc.yaml", new_src / "n" / "svc-mirror.yaml")

    results: dict[str, Any] = {}
    errors: dict[str, BaseException] = {}

    def run(sid: str) -> None:
        try:
            results[sid] = A.archive_snapshot(
                source_path=new_src,
                data_root=data,
                old_snapshot_id=m1["id"],
                label=f"conc-{sid}",
                snapshot_id=sid,
            )
        except BaseException as exc:  # noqa: BLE001 - 线程内回传
            errors[sid] = exc

    t_a = threading.Thread(target=run, args=("conc-a",))
    t_b = threading.Thread(target=run, args=("conc-b",))
    t_a.start(); t_b.start()
    t_a.join(timeout=60); t_b.join(timeout=60)
    assert not t_a.is_alive() and not t_b.is_alive()
    assert errors == {}, {k: repr(v) for k, v in errors.items()}
    assert set(results) == {"conc-a", "conc-b"}

    reused = 0
    for sid, man in results.items():
        g = man["groups"][0]
        tree = data / "snapshots" / sid / "tree"
        inos = {os.stat(tree / p).st_ino for p in g["paths"]}
        assert len(inos) == 1  # 每个分组在自己的快照里仍严格一个 inode
        if g["reused"]:
            reused += 1
            assert inos == {o_c}
            assert g["old_inode"] == o_c
        else:
            # 争用失败且无其他候选 -> 容量复制回退，整组仍是一个新 inode。
            assert g["fallback"] == "link-capacity-copy"
            assert inos != {o_c}
    # 只有 2 个名额、每组需要 2 条：至多一单完整复用。
    assert reused <= 1

    # 旧快照内容 / 权限 / 旧路径 inode 不变；无暂存残留；三快照齐全。
    assert store.snapshot_file_checksums(data, m1["id"]) == before_checksums
    assert list((data / "staging").glob("build-*")) == []
    assert {p.name for p in (data / "snapshots").iterdir()} == {
        m1["id"], "conc-a", "conc-b"
    }
    A.force_rmtree(data)


def test_reset_nearfull_fill_restores_slots(tmp_path: Path) -> None:
    data = tmp_path / "data"
    info = build_nearfull_demo(data, progress=lambda _m: None)
    # 模拟演练消耗掉 small 的卡边名额（直接把 O_S 再链两条到临时目录）。
    base_tree = data / "snapshots" / info.baseline_snapshot_id / "tree"
    small_rep = base_tree / info.old_rel_paths["small"][0]
    probe_dir = tmp_path / "probe"
    probe_dir.mkdir()
    os.link(small_rep, probe_dir / "consume-1")
    os.link(small_rep, probe_dir / "consume-2")
    assert small_rep.stat().st_nlink == A.LINUX_LINK_MAX

    reset = reset_nearfull_fill(data, progress=lambda _m: None)
    assert reset.old_inodes == info.old_inodes
    assert small_rep.stat().st_nlink == A.LINUX_LINK_MAX - 2
    # 重置清理填充目录时不得 chmod 共享的旧 inode：0644 的 small 仍为 0644。
    assert small_rep.stat().st_mode & 0o7777 == 0o644
    big_primary = base_tree / info.old_rel_paths["big_primary"][0]
    assert big_primary.stat().st_mode & 0o7777 == 0o644
    A.force_rmtree(data)
    A.force_rmtree(probe_dir)


# --------------------------------------------------------------------------- #
# 5. 失败清理 / 填充清理都不得改写被硬链接共享的旧快照 inode 权限
# --------------------------------------------------------------------------- #

def test_force_rmtree_never_chmods_hardlinked_inode(tmp_path: Path) -> None:
    old_dir = tmp_path / "old-snapshot-tree"
    old_dir.mkdir()
    target = old_dir / "cfg.yaml"
    _write(target, "shared-content\n", 0o644)

    # 构建树中放一个指向旧 inode 的硬链接，再放进只读子目录。
    build = tmp_path / "build"
    rodir = build / "ro"
    rodir.mkdir(parents=True)
    os.link(target, rodir / "cfg-link.yaml")
    os.chmod(rodir, 0o555)

    A.force_rmtree(build)

    assert not build.exists()
    st = target.stat()
    assert st.st_mode & 0o7777 == 0o644  # 旧 inode 权限未被清理动作改写
    assert st.st_nlink == 1              # 构建树入口已删，旧入口引用计数回落


def test_write_failure_after_reuse_keeps_old_snapshot_mode(tmp_path: Path) -> None:
    data = tmp_path / "data"
    old_src = tmp_path / "old"
    new_src = tmp_path / "new"
    REUSE = "REUSE-FIRST-CONTENT\n"
    NEW = "NEW-THEN-INJECT-FAIL\n"

    # 旧基线只有一个 0644 单文件组。
    _write(old_src / "a-reuse.yaml", REUSE, 0o644)
    m1 = A.archive_snapshot(source_path=old_src, data_root=data, label="base")
    old_rep = data / "snapshots" / m1["id"] / "tree" / "a-reuse.yaml"
    old_before = store.snapshot_file_checksums(data, m1["id"])

    # 新源：a-reuse.yaml 路径/内容/权限不变（处理顺序最前，先成功复用），
    # z-new.yaml 是新内容，故障注入在第一个“写新内容”分组处触发 ENOSPC。
    _write(new_src / "a-reuse.yaml", REUSE, 0o644)
    _write(new_src / "z-new.yaml", NEW, 0o644)

    with pytest.raises(OSError) as excinfo:
        A.archive_snapshot(
            source_path=new_src,
            data_root=data,
            old_snapshot_id=m1["id"],
            label="inject-after-reuse",
            inject_failure=True,
        )
    assert excinfo.value.errno == errno.ENOSPC

    # 不发布新快照、无暂存残留。
    assert {p.name for p in (data / "snapshots").iterdir()} == {m1["id"]}
    assert list((data / "staging").glob("build-*")) == []
    # 旧快照内容 / 权限 / inode 全部原样（关键：失败清理不得 chmod 复用链接）。
    assert store.snapshot_file_checksums(data, m1["id"]) == old_before
    assert old_rep.stat().st_mode & 0o7777 == 0o644
