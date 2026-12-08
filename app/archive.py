"""归档核心引擎（仅依赖 Python 标准库）。

设计要点
--------
1. 只处理目录与普通文件；符号链接 / socket / fifo / 设备文件一律跳过并记录。
2. 源目录中按 ``(st_dev, st_ino)`` 识别硬链接分组。新快照中每个源分组恰好
   对应一个新 inode，且不同源分组绝不合并 —— 硬链接分组与源目录严格一致。
3. 复用旧快照时，匹配键为 ``(sha256(内容), 权限位)``。同一键下，源分组与旧
   快照中**不同的旧 inode** 做 1:1 最大配对：能复用多少个旧 inode 就复用
   多少个；路径改名 / 移动不影响匹配。配对成功的分组直接 ``link()`` 到旧
   inode，不写文件数据；未配对的分组才写一次新内容。
4. 旧快照树只读使用：只对其文件创建新的硬链接入口，从不写入 / chmod /
   chown 旧 inode，因此旧快照的内容与权限保持原样。
5. 先在 ``staging/build-<id>/`` 内构建并自检，最后同文件系统
   ``rename()`` 原子发布到 ``snapshots/<id>/``；任何异常都清理暂存目录，
   不会出现半发布的新快照。
"""
from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import stat
import tempfile
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

MANIFEST_NAME = "snapshot.json"
TREE_DIRNAME = "tree"
FORMAT_VERSION = "gw-hardlink-snapshot/1"
_COPY_CHUNK = 1 << 20  # 1 MiB

ProgressCb = Callable[..., None]


class ArchiveError(Exception):
    """归档过程中的可预期错误。"""


# --------------------------------------------------------------------------- #
# 工具函数
# --------------------------------------------------------------------------- #

def utc_now_iso() -> str:
    now = datetime.now(timezone.utc)
    return now.strftime("%Y-%m-%dT%H:%M:%S.") + f"{now.microsecond // 1000:03d}Z"


def new_snapshot_id() -> str:
    return (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-"
        + uuid.uuid4().hex[:8]
    )


def mode_octal(mode: int) -> str:
    return format(mode & 0o7777, "04o")


def human_bytes(num: int) -> str:
    value = float(num)
    units = ["B", "KiB", "MiB", "GiB", "TiB"]
    for unit in units:
        if abs(value) < 1024.0 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} B"
            return f"{value:.2f} {unit}"
        value /= 1024.0
    return f"{num} B"


def sha256_file(path: Path) -> tuple[str, int]:
    digest = hashlib.sha256()
    size = 0
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(_COPY_CHUNK)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def force_rmtree(path: Path) -> None:
    """删除目录树；对只读文件/目录先恢复写位，避免清理残留。"""
    if path.is_symlink() or not path.exists():
        return
    # 自底向上：先删文件（含只读文件），再删目录（含只读目录）。
    for current, dirnames, filenames in os.walk(path, topdown=False):
        current_path = Path(current)
        for name in filenames:
            fp = current_path / name
            try:
                os.chmod(fp, stat.S_IWUSR | stat.S_IRUSR)
                fp.unlink()
            except OSError:
                pass
        for name in dirnames:
            dp = current_path / name
            if dp.is_symlink():
                try:
                    dp.unlink()
                except OSError:
                    pass
                continue
            try:
                os.chmod(dp, stat.S_IWUSR | stat.S_IRUSR | stat.S_IXUSR)
                os.rmdir(dp)
            except OSError:
                shutil.rmtree(dp, ignore_errors=True)
    try:
        os.rmdir(path)
    except OSError:
        shutil.rmtree(path, ignore_errors=True)


# --------------------------------------------------------------------------- #
# 扫描
# --------------------------------------------------------------------------- #

@dataclass
class DirInfo:
    rel: str
    mode: int
    mtime_ns: int
    uid: int
    gid: int


@dataclass
class FileInfo:
    rel: str
    path: Path
    dev: int
    ino: int
    mode: int
    size: int
    mtime_ns: int
    uid: int
    gid: int


@dataclass
class SkippedInfo:
    rel: str
    kind: str
    detail: str = ""


@dataclass
class ScanResult:
    root: Path
    dirs: list[DirInfo] = field(default_factory=list)
    files: list[FileInfo] = field(default_factory=list)
    skipped: list[SkippedInfo] = field(default_factory=list)


def _classify_non_regular(mode: int) -> str:
    if stat.S_ISLNK(mode):
        return "symlink"
    if stat.S_ISSOCK(mode):
        return "socket"
    if stat.S_ISFIFO(mode):
        return "fifo"
    if stat.S_ISBLK(mode):
        return "block-device"
    if stat.S_ISCHR(mode):
        return "char-device"
    return "other"


def scan_tree(root: Path) -> ScanResult:
    """递归扫描目录，不跟随符号链接；只收集目录与普通文件。"""
    root = Path(root)
    if not root.exists():
        raise ArchiveError(f"目录不存在: {root}")
    if not root.is_dir():
        raise ArchiveError(f"不是目录: {root}")

    result = ScanResult(root=root)

    def walk(abs_dir: Path, rel: str) -> None:
        try:
            dir_st = os.lstat(abs_dir)
        except OSError as exc:
            raise ArchiveError(f"无法 stat 目录 {rel or '.'}: {exc}") from exc
        result.dirs.append(
            DirInfo(
                rel=rel,
                mode=dir_st.st_mode & 0o7777,
                mtime_ns=dir_st.st_mtime_ns,
                uid=dir_st.st_uid,
                gid=dir_st.st_gid,
            )
        )
        try:
            entries = list(os.scandir(abs_dir))
        except OSError as exc:
            raise ArchiveError(f"无法读取目录 {rel or '.'}: {exc}") from exc

        for entry in sorted(entries, key=lambda e: e.name):
            child_rel = f"{rel}/{entry.name}" if rel else entry.name
            try:
                st = entry.stat(follow_symlinks=False)
            except OSError as exc:
                result.skipped.append(
                    SkippedInfo(child_rel, "stat-error", str(exc))
                )
                continue
            mode = st.st_mode
            if stat.S_ISDIR(mode):
                walk(Path(entry.path), child_rel)
            elif stat.S_ISREG(mode):
                result.files.append(
                    FileInfo(
                        rel=child_rel,
                        path=Path(entry.path),
                        dev=st.st_dev,
                        ino=st.st_ino,
                        mode=mode & 0o7777,
                        size=st.st_size,
                        mtime_ns=st.st_mtime_ns,
                        uid=st.st_uid,
                        gid=st.st_gid,
                    )
                )
            else:
                detail = ""
                if stat.S_ISLNK(mode):
                    try:
                        detail = os.readlink(entry.path)
                    except OSError:
                        detail = ""
                result.skipped.append(
                    SkippedInfo(child_rel, _classify_non_regular(mode), detail)
                )

    walk(root, "")
    return result


# --------------------------------------------------------------------------- #
# 硬链接分组与旧快照索引
# --------------------------------------------------------------------------- #

@dataclass
class Group:
    gid: int
    sha: str
    mode: int
    size: int
    dev: int
    ino: int
    members: list[FileInfo]

    @property
    def key(self) -> tuple[str, int]:
        return (self.sha, self.mode)

    def min_rel(self) -> str:
        return min(m.rel for m in self.members)


@dataclass
class OldGroup:
    """旧快照中的一个 inode（即一个硬链接分组）。"""
    dev: int
    ino: int
    sha: str
    mode: int
    size: int
    representative: Path
    paths: list[str]

    @property
    def key(self) -> tuple[str, int]:
        return (self.sha, self.mode)


def build_source_groups(scan: ScanResult) -> list[Group]:
    """按 (dev, ino) 把源普通文件聚成硬链接分组，并计算内容哈希。"""
    by_inode: dict[tuple[int, int], list[FileInfo]] = {}
    for f in scan.files:
        by_inode.setdefault((f.dev, f.ino), []).append(f)

    groups: list[Group] = []
    for (dev, ino), members in by_inode.items():
        members.sort(key=lambda m: m.rel)
        sha, size = sha256_file(members[0].path)
        modes = {m.mode for m in members}
        if len(modes) != 1:
            # 同一 inode 的权限必然一致；不一致说明 stat 异常或竞态。
            raise ArchiveError(
                f"源硬链接组权限不一致: {[m.rel for m in members]} -> {modes}"
            )
        groups.append(
            Group(
                gid=0,
                sha=sha,
                mode=members[0].mode,
                size=size,
                dev=dev,
                ino=ino,
                members=members,
            )
        )
    groups.sort(key=lambda g: g.min_rel())
    for idx, g in enumerate(groups):
        g.gid = idx
    return groups


def build_old_groups(old_tree: Path) -> list[OldGroup]:
    """扫描旧快照树，按 inode 聚合，得到可复用的旧 inode 清单。"""
    scan = scan_tree(old_tree)
    by_inode: dict[tuple[int, int], list[FileInfo]] = {}
    for f in scan.files:
        by_inode.setdefault((f.dev, f.ino), []).append(f)

    old_groups: list[OldGroup] = []
    for (dev, ino), members in by_inode.items():
        members.sort(key=lambda m: m.rel)
        sha, size = sha256_file(members[0].path)
        old_groups.append(
            OldGroup(
                dev=dev,
                ino=ino,
                sha=sha,
                mode=members[0].mode,
                size=size,
                representative=members[0].path,
                paths=[m.rel for m in members],
            )
        )
    old_groups.sort(key=lambda g: (g.key, g.ino, g.paths[0]))
    return old_groups


def match_reuse(
    src_groups: list[Group], old_groups: list[OldGroup]
) -> dict[int, OldGroup]:
    """按 (sha256, mode) 做 1:1 最大配对。

    每个源分组最多占用一个旧 inode，每个旧 inode 最多分配给一个源分组 ——
    这样新快照里不同源分组不会因为复用同一旧 inode 而被合并，分组结构与源
    目录严格一致；同时配对数达到该键下 ``min(源组数, 旧 inode 数)`` 的
    上界，即尽可能多地复用旧快照 inode。
    """
    old_by_key: dict[tuple[str, int], list[OldGroup]] = {}
    for og in old_groups:
        old_by_key.setdefault(og.key, []).append(og)
    for key in old_by_key:
        old_by_key[key].sort(key=lambda g: (g.ino, g.paths[0]))

    src_by_key: dict[tuple[str, int], list[Group]] = {}
    for g in src_groups:  # src_groups 已按路径排序
        src_by_key.setdefault(g.key, []).append(g)

    assignment: dict[int, OldGroup] = {}
    for key, sgs in src_by_key.items():
        ogs = old_by_key.get(key, [])
        for i, sg in enumerate(sgs):
            if i < len(ogs):
                assignment[id(sg)] = ogs[i]
    return assignment


# --------------------------------------------------------------------------- #
# 构建单个分组
# --------------------------------------------------------------------------- #

def _copy_content(src: Path, dst: Path, *, inject_failure: bool) -> None:
    with open(src, "rb") as fin, open(dst, "wb") as fout:
        copied = 0
        while True:
            chunk = fin.read(_COPY_CHUNK)
            if not chunk:
                break
            if inject_failure and copied == 0:
                # 模拟写入途中空间不足 / IO 错误。
                raise OSError(errno.ENOSPC, "injected write failure (simulated ENOSPC)")
            fout.write(chunk)
            copied += len(chunk)


def _write_new_inode(
    group: Group,
    target_paths: list[Path],
    build_dir: Path,
    *,
    inject_failure: bool,
    on_progress: ProgressCb | None,
) -> dict[str, Any]:
    """写一份新内容，设置权限后链接到该分组的全部目标路径。"""
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(prefix=".blob-", dir=str(build_dir))
        os.close(fd)
        tmp_path = Path(tmp_name)
        _copy_content(group.members[0].path, tmp_path, inject_failure=inject_failure)

        # 尽量保留属主（非 root 时 chown 会失败，忽略；权限位必须保留）。
        try:
            os.chown(tmp_path, group.members[0].uid, group.members[0].gid)
        except (PermissionError, OSError):
            pass
        os.chmod(tmp_path, group.mode)

        for target in target_paths:
            os.link(tmp_path, target)

        st = os.stat(target_paths[0])
        if on_progress:
            on_progress(
                "group-new",
                f"新建 inode {st.st_ino}：{group.min_rel()}（{human_bytes(group.size)}）",
            )
        return {
            "reused": False,
            "dev": st.st_dev,
            "inode": st.st_ino,
            "fallback": None,
        }
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except FileNotFoundError:
                pass


def _reuse_old_inode(
    group: Group,
    old: OldGroup,
    target_paths: list[Path],
    *,
    build_dir: Path,
    inject_failure: bool,
    on_progress: ProgressCb | None,
) -> dict[str, Any]:
    """把该源分组的全部路径硬链接到旧快照 inode；跨设备时回退为复制。"""
    try:
        for target in target_paths:
            os.link(old.representative, target)
    except OSError as exc:
        if exc.errno != errno.EXDEV:
            raise ArchiveError(
                f"复用旧快照 inode 失败 {old.representative} -> {target_paths[0]}: {exc}"
            ) from exc
        # 旧快照与暂存不在同一文件系统：无法硬链接，退化为写新 inode。
        info = _write_new_inode(
            group,
            target_paths,
            build_dir,
            inject_failure=inject_failure,
            on_progress=on_progress,
        )
        info["fallback"] = "cross-device-copy"
        return info

    st = os.stat(target_paths[0])
    if on_progress:
        on_progress(
            "group-reuse",
            f"复用旧 inode {old.ino} -> 新 inode 号 {st.st_ino}：{group.min_rel()}",
        )
    return {
        "reused": True,
        "dev": st.st_dev,
        "inode": st.st_ino,
        "fallback": None,
    }


# --------------------------------------------------------------------------- #
# 自检与发布
# --------------------------------------------------------------------------- #

def _verify_build(
    src_scan: ScanResult,
    tree: Path,
    groups: list[Group],
    build_infos: list[dict[str, Any]],
    assignment: dict[int, OldGroup],
) -> None:
    # 1) 目录齐全且权限一致（发布前已把目录权限恢复为源权限）。
    for d in src_scan.dirs:
        target = tree / d.rel if d.rel else tree
        if not target.is_dir():
            raise ArchiveError(f"自检失败：快照缺少目录 {d.rel or '.'}")
        actual_mode = os.stat(target).st_mode & 0o7777
        if actual_mode != d.mode:
            raise ArchiveError(
                f"自检失败：目录权限不一致 {d.rel or '.'}: "
                f"{mode_octal(actual_mode)} != {mode_octal(d.mode)}"
            )

    # 2) 每个源分组在快照中仍是一个 inode；不同源分组不得合并。
    inode_owner: dict[tuple[int, int], int] = {}
    for g, info in zip(groups, build_infos):
        target_inodes: set[tuple[int, int]] = set()
        for member in g.members:
            tp = tree / member.rel
            try:
                st = os.lstat(tp)
            except FileNotFoundError as exc:
                raise ArchiveError(f"自检失败：快照缺少文件 {member.rel}") from exc
            if not stat.S_ISREG(st.st_mode):
                raise ArchiveError(f"自检失败：{member.rel} 不是普通文件")
            if (st.st_mode & 0o7777) != g.mode:
                raise ArchiveError(
                    f"自检失败：文件权限不一致 {member.rel}: "
                    f"{mode_octal(st.st_mode & 0o7777)} != {mode_octal(g.mode)}"
                )
            target_inodes.add((st.st_dev, st.st_ino))

        if len(target_inodes) != 1:
            raise ArchiveError(
                f"自检失败：源硬链接组 {g.min_rel()} 在新快照中被拆成多个 inode"
            )
        ino_key = target_inodes.pop()
        owner = inode_owner.get(ino_key)
        if owner is not None and owner != g.gid:
            raise ArchiveError(
                f"自检失败：不同源硬链接组在快照中合并到同一 inode {ino_key}"
            )
        inode_owner[ino_key] = g.gid

        # 3) 标记复用的分组必须确实指向旧 inode。
        old = assignment.get(id(g))
        if old is not None and not info.get("fallback"):
            if ino_key != (old.dev, old.ino):
                raise ArchiveError(
                    "自检失败：复用分组的实际 inode 与旧快照 inode 不一致 "
                    f"{g.min_rel()}: {ino_key} != {(old.dev, old.ino)}"
                )


# --------------------------------------------------------------------------- #
# 主入口
# --------------------------------------------------------------------------- #

def archive_snapshot(
    *,
    source_path: str | Path,
    data_root: str | Path,
    old_snapshot_id: str | None = None,
    label: str | None = None,
    snapshot_id: str | None = None,
    inject_failure: bool = False,
    source_name: str | None = None,
    on_progress: ProgressCb | None = None,
) -> dict[str, Any]:
    """构建并发布一个新快照，返回写入 ``snapshot.json`` 的清单 dict。

    任何失败都会抛出异常且不发布新快照。
    """
    source_path = Path(source_path)
    data_root = Path(data_root)
    snapshots_dir = data_root / "snapshots"
    staging_dir = data_root / "staging"
    snapshots_dir.mkdir(parents=True, exist_ok=True)
    staging_dir.mkdir(parents=True, exist_ok=True)

    sid = snapshot_id or new_snapshot_id()
    if not sid or any(ch in sid for ch in ("..", "/", "\\")):
        raise ArchiveError(f"非法快照 ID: {sid!r}")

    build_dir = staging_dir / f"build-{sid}"
    if build_dir.exists():
        force_rmtree(build_dir)
    tree = build_dir / TREE_DIRNAME
    tree.mkdir(parents=True)

    def emit(stage: str, message: str, **extra: Any) -> None:
        if on_progress is not None:
            on_progress(stage, message, **extra)

    try:
        emit("scan-source", f"扫描源目录 {source_path}")
        src_scan = scan_tree(source_path)
        src_groups = build_source_groups(src_scan)
        emit(
            "scan-source",
            f"源目录：{len(src_scan.dirs)} 个目录，{len(src_scan.files)} 个普通文件路径，"
            f"{len(src_groups)} 个硬链接分组，跳过 {len(src_scan.skipped)} 个非普通条目",
            percent=15,
        )

        old_manifest: dict[str, Any] | None = None
        old_groups: list[OldGroup] = []
        old_snapshot_dir: Path | None = None
        if old_snapshot_id:
            old_snapshot_dir = snapshots_dir / old_snapshot_id
            old_manifest_path = old_snapshot_dir / MANIFEST_NAME
            if not old_manifest_path.is_file():
                raise ArchiveError(f"旧快照不存在或缺少 {MANIFEST_NAME}: {old_snapshot_id}")
            try:
                old_manifest = json.loads(old_manifest_path.read_text(encoding="utf-8"))
            except (json.JSONDecodeError, OSError) as exc:
                raise ArchiveError(f"旧快照清单无法读取: {exc}") from exc
            old_tree = old_snapshot_dir / TREE_DIRNAME
            if not old_tree.is_dir():
                raise ArchiveError(f"旧快照树缺失: {old_tree}")
            emit("scan-old", f"索引旧快照 {old_snapshot_id} 的 inode 与内容", percent=30)
            old_groups = build_old_groups(old_tree)
            emit(
                "scan-old",
                f"旧快照：{len(old_groups)} 个不同 inode（硬链接分组）可复用",
                percent=40,
            )

        assignment = match_reuse(src_groups, old_groups) if old_groups else {}
        reuse_possible = sum(1 for g in src_groups if id(g) in assignment)
        emit(
            "match",
            f"按 (SHA-256, 权限) 匹配完成：{reuse_possible}/{len(src_groups)} 个源分组可复用旧 inode",
            percent=45,
        )

        # 先以可写权限创建全部目录；文件落盘后再恢复源目录权限，
        # 避免源目录为只读（封版 0555）时无法写入。
        for d in src_scan.dirs:
            target = tree / d.rel if d.rel else tree
            target.mkdir(parents=True, exist_ok=True)
            os.chmod(target, 0o700)

        build_infos: list[dict[str, Any]] = []
        reused_count = 0
        new_count = 0
        reused_bytes = 0
        new_bytes = 0
        total_bytes = 0

        total_groups = max(1, len(src_groups))
        for idx, group in enumerate(src_groups):
            target_paths = [tree / m.rel for m in group.members]
            old = assignment.get(id(group))

            # 故障注入在第一个“需要写新内容”的分组处触发真实写错误。
            if inject_failure and old is None and new_count == 0:
                # 直接走写新 inode 路径，由 _copy_content 抛出 ENOSPC。
                info = _write_new_inode(
                    group,
                    target_paths,
                    build_dir,
                    inject_failure=True,
                    on_progress=on_progress,
                )
            elif old is not None:
                info = _reuse_old_inode(
                    group,
                    old,
                    target_paths,
                    build_dir=build_dir,
                    inject_failure=False,
                    on_progress=on_progress,
                )
            else:
                info = _write_new_inode(
                    group,
                    target_paths,
                    build_dir,
                    inject_failure=False,
                    on_progress=on_progress,
                )

            build_infos.append(info)
            total_bytes += group.size
            if info["reused"] and not info.get("fallback"):
                reused_count += 1
                reused_bytes += group.size
            else:
                new_count += 1
                new_bytes += group.size

            pct = 45 + int(40 * (idx + 1) / total_groups)
            emit("build-group", f"已处理 {idx + 1}/{len(src_groups)} 个分组", percent=pct)

        # 恢复目录权限与修改时间（权限是“权限组合”的一部分，必须逐位一致）。
        for d in src_scan.dirs:
            target = tree / d.rel if d.rel else tree
            os.chmod(target, d.mode)
            try:
                os.utime(target, ns=(d.mtime_ns, d.mtime_ns))
            except OSError:
                pass

        emit("verify", "自检硬链接分组、权限与 inode 复用关系", percent=88)
        _verify_build(src_scan, tree, src_groups, build_infos, assignment)

        now = utc_now_iso()
        group_records: list[dict[str, Any]] = []
        for g, info in zip(src_groups, build_infos):
            old = assignment.get(id(g))
            group_records.append(
                {
                    "gid": g.gid,
                    "sha256": g.sha,
                    "mode": g.mode,
                    "mode_octal": mode_octal(g.mode),
                    "size": g.size,
                    "link_count": len(g.members),
                    "paths": [m.rel for m in sorted(g.members, key=lambda m: m.rel)],
                    "source_dev": g.dev,
                    "source_inode": g.ino,
                    "snapshot_dev": info["dev"],
                    "snapshot_inode": info["inode"],
                    "reused": bool(info["reused"] and not info.get("fallback")),
                    "fallback": info.get("fallback"),
                    "old_snapshot_id": old_snapshot_id if old is not None else None,
                    "old_dev": old.dev if old is not None else None,
                    "old_inode": old.ino if old is not None else None,
                    "old_paths": old.paths if old is not None else [],
                }
            )

        manifest: dict[str, Any] = {
            "format": FORMAT_VERSION,
            "id": sid,
            "created_at": now,
            "label": label or "",
            "source": {
                "name": source_name or source_path.name,
                "path": str(source_path),
                "resolved_path": str(source_path.resolve()),
            },
            "old_snapshot_id": old_snapshot_id,
            "old_snapshot_label": (old_manifest or {}).get("label", "") if old_manifest else "",
            "engine": "fastapi-hardlink-archive",
            "stats": {
                "dirs": len(src_scan.dirs),
                "file_paths": len(src_scan.files),
                "source_groups": len(src_groups),
                "snapshot_groups": len({(i["dev"], i["inode"]) for i in build_infos}),
                "hardlink_path_extra": sum(len(g.members) - 1 for g in src_groups),
                "reused_groups": reused_count,
                "new_groups": new_count,
                "reused_inodes": reused_count,
                "new_inodes": new_count,
                "skipped_other": len(src_scan.skipped),
                "bytes_content_total": total_bytes,
                "bytes_reused": reused_bytes,
                "bytes_new_written": new_bytes,
                "bytes_new_written_human": human_bytes(new_bytes),
                "bytes_reused_human": human_bytes(reused_bytes),
                "bytes_total_human": human_bytes(total_bytes),
            },
            "groups": group_records,
            "dirs": [
                {"rel": d.rel, "mode": d.mode, "mode_octal": mode_octal(d.mode)}
                for d in src_scan.dirs
            ],
            "skipped": [
                {"rel": s.rel, "kind": s.kind, "detail": s.detail}
                for s in src_scan.skipped
            ],
        }

        manifest_path = build_dir / MANIFEST_NAME
        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2, sort_keys=False),
            encoding="utf-8",
        )

        emit("publish", "原子发布快照", percent=96)
        final_dir = snapshots_dir / sid
        try:
            os.rename(build_dir, final_dir)
        except OSError as exc:
            raise ArchiveError(f"发布失败（rename 暂存目录）: {exc}") from exc

        emit(
            "done",
            f"快照 {sid} 已发布：新增数据 {human_bytes(new_bytes)}，"
            f"复用旧 inode {reused_count} 个分组",
            percent=100,
            snapshot_id=sid,
        )
        return manifest

    except Exception:
        # 任何失败（含写入错误、自检失败、发布失败）都清理暂存目录；
        # snapshots/ 下不会出现该 ID 的目录，即“不发布新快照”。
        force_rmtree(build_dir)
        raise
