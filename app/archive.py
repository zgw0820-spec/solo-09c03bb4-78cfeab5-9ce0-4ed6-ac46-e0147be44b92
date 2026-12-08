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
   配对还必须满足“旧 inode 能容纳整组路径”（剩余 ``st_nlink`` 名额 >=
   本组路径数）。链接过程中若遇到 ``EMLINK``（近满 inode，或两个归档单
   并发争用同一名额），立即**撤掉本组本次已加到暂存树的全部链接**，再按
   容量最佳适配顺序改试同键的其他旧 inode；所有旧 inode 都无法整组容纳时
   才退化为复制写新 inode。任何情况下一个源分组在新快照中仍只占一个 inode，
   不同源分组（含内容与权限完全相同的独立组）绝不合并。
4. 旧快照树只读使用：只对其文件创建新的硬链接入口，从不写入 / chmod /
   chown 旧 inode，因此旧快照的内容与权限保持原样（被复用 inode 的
   ``st_nlink`` 增加是硬链接复用的固有行为）。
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

# Linux 主流本地文件系统（ext4 / overlay / tmpfs 等）单个 inode 的 st_nlink
# 上限（link(2) 达到后返回 EMLINK）。仅用作容量规划提示；真正的上限一律以
# link(2) 的 EMLINK 为准（见 _link_group_to_candidate 的回滚/改试流程）。
LINUX_LINK_MAX = 65000

ProgressCb = Callable[..., None]


class ArchiveError(Exception):
    """归档过程中的可预期错误。"""


def fs_link_max(path: Path) -> int:
    """返回 ``path`` 所在文件系统的单 inode 链接数上限（规划提示值）。

    优先采用 ``pathconf(_PC_LINK_MAX)``。实测在个别 overlay/沙箱环境上该值
    会返回未被内核强制执行的旧 POSIX 默认值（127），而真实 EMLINK 阈值仍是
    Linux 的 65000，因此对小于 Linux 标准上限的报告值按 65000 兜底。
    若文件系统确实强制更小的上限（如 minix），运行时 EMLINK 恢复流程仍会
    正确回滚并改试 / 复制。
    """
    try:
        reported = os.pathconf(path, "PC_LINK_MAX")
    except (OSError, ValueError):
        reported = None
    if isinstance(reported, int) and reported >= LINUX_LINK_MAX:
        return reported
    return LINUX_LINK_MAX


def old_inode_free_slots(og: "OldGroup", *, live: bool = False) -> int:
    """旧 inode 还能再容纳多少个硬链接入口（``link_max - st_nlink``）。

    ``live=True`` 时重新 stat 代表路径，用于链接前的实时名额预检（并发归档
    可能已经消耗了部分名额）；否则使用扫描旧快照时记录的 nlink。
    """
    if live:
        try:
            nlink = os.stat(og.representative).st_nlink
        except OSError:
            nlink = og.nlink
        limit = fs_link_max(og.representative)
    else:
        nlink = og.nlink if og.nlink > 0 else os.stat(og.representative).st_nlink
        limit = og.link_max or LINUX_LINK_MAX
    return max(0, limit - nlink)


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
    """删除目录树；对只读目录先恢复写/执行位，避免清理残留。

    关键约束：**绝不 ``chmod`` 普通文件**。构建暂存树 / 链接填充目录中的
    文件可能是指向旧快照 inode 的硬链接（EMLINK 回滚后的失败清理、近满
    填充目录都是如此），对硬链接入口 ``chmod`` 会经由共享 inode 改写旧快照
    的权限位，破坏“旧快照内容和权限保持原样”。删除目录项只需要父目录的
    写位，与文件自身权限无关；目录 inode 不可能被硬链接，可安全恢复权限。
    """
    if path.is_symlink() or not path.exists():
        return
    path = Path(path)

    # 自顶向下把所有真实目录恢复为 0700，确保后续能删除其中的条目。
    for current, dirnames, _filenames in os.walk(path, topdown=True):
        try:
            os.chmod(current, stat.S_IRWXU)
        except OSError:
            pass
        for name in dirnames:
            child = Path(current) / name
            if child.is_symlink():
                try:
                    child.unlink()
                except OSError:
                    pass

    # 自底向上删除文件与子目录；文件直接 unlink（不 chmod，保护共享 inode 权限）。
    for current, dirnames, filenames in os.walk(path, topdown=False):
        current_path = Path(current)
        for name in filenames:
            fp = current_path / name
            try:
                fp.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                # 单个条目删除失败时忽略；父目录 rmdir 失败后由
                # shutil.rmtree 兜底整棵子树（同样只 unlink，不 chmod 文件）。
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
                os.chmod(dp, stat.S_IRWXU)
                os.rmdir(dp)
            except OSError:
                shutil.rmtree(dp, ignore_errors=True)
    try:
        os.chmod(path, stat.S_IRWXU)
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
    # 扫描时刻该 inode 的真实 st_nlink（含旧树路径、填充链接、其他快照的
    # 复用入口等所有目录项）与文件系统链接上限，用于“能否容纳整组”的判断。
    nlink: int = 0
    link_max: int = LINUX_LINK_MAX

    @property
    def key(self) -> tuple[str, int]:
        return (self.sha, self.mode)

    @property
    def path_count(self) -> int:
        return len(self.paths)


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
        try:
            nlink = os.stat(members[0].path).st_nlink
        except OSError:
            nlink = len(members)
        old_groups.append(
            OldGroup(
                dev=dev,
                ino=ino,
                sha=sha,
                mode=members[0].mode,
                size=size,
                representative=members[0].path,
                paths=[m.rel for m in members],
                nlink=nlink,
                link_max=fs_link_max(members[0].path),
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


@dataclass
class ReusePlan:
    """单个源分组的复用计划：首选旧 inode + EMLINK/竞用时的有序备选。"""
    group_id: int
    primary: OldGroup | None
    legacy_primary: OldGroup | None
    candidates: list[OldGroup]


def _sort_backup_candidates(group: Group, olds: list[OldGroup]) -> list[OldGroup]:
    """备选旧 inode 的确定性顺序：能容纳整组者按“最佳适配”（剩余名额越
    贴近本组路径数越优先，避免浪费宽裕 inode），再按 ino / 首条旧路径排序。"""
    need = len(group.members)

    def sort_key(o: OldGroup) -> tuple[Any, ...]:
        free = old_inode_free_slots(o)
        fits = free >= need
        # 可行：(0, 剩余名额升序)；不可行：(1, 剩余名额降序)，仅作兜底尝试顺序。
        return (0 if fits else 1, free if fits else -free, o.ino, o.paths[0])

    return sorted(olds, key=sort_key)


def plan_reuse_candidates(
    src_groups: list[Group], old_groups: list[OldGroup], assignment: dict[int, OldGroup]
) -> dict[int, ReusePlan]:
    """为每个源分组生成复用候选序列。

    首选沿用 ``match_reuse`` 的确定性 1:1 顺序配对（常规无上限压力场景下
    配对与历史行为完全一致）。首选在链接时遭遇 EMLINK 后，才按最佳适配
    顺序尝试同键的其他旧 inode —— 候选只在“本组首选失败”后启用，因此同一
    归档单内不同源分组绝不会被分配到同一个旧 inode（另有 ``claimed_old``
    占用表与自检双重保证）。
    """
    old_by_key: dict[tuple[str, int], list[OldGroup]] = {}
    for og in old_groups:
        old_by_key.setdefault(og.key, []).append(og)
    for ogs in old_by_key.values():
        ogs.sort(key=lambda g: (g.ino, g.paths[0]))

    plans: dict[int, ReusePlan] = {}
    for g in src_groups:
        legacy = assignment.get(id(g))
        same_key = old_by_key.get(g.key, [])
        if legacy is None:
            # 旧版 1:1 配对中没有分到旧 inode（同键旧 inode 数少于源组数）：
            # 不主动复用，保持“未配对分组写新 inode”的既有语义与分组严格 1:1。
            plans[id(g)] = ReusePlan(
                group_id=g.gid, primary=None, legacy_primary=None, candidates=[]
            )
            continue
        backups = _sort_backup_candidates(
            g, [o for o in same_key if (o.dev, o.ino) != (legacy.dev, legacy.ino)]
        )
        plans[id(g)] = ReusePlan(
            group_id=g.gid,
            primary=legacy,
            legacy_primary=legacy,
            candidates=[legacy, *backups],
        )
    return plans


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


def _rollback_group_links(created: list[Path]) -> int:
    """撤掉本组本次已成功加到暂存树的硬链接入口。

    只删除 ``created`` 中记录的、位于本单 ``build_dir`` 内的目标路径；
    旧快照树与其他归档单的链接绝不在此列。删除这些入口会把旧 inode 的
    ``st_nlink`` 回退到本组链接之前的水平（硬链接引用计数由内核维护）。
    """
    rolled = 0
    for target in reversed(created):
        try:
            target.unlink()
        except FileNotFoundError:
            continue
        rolled += 1
    return rolled


def _link_group_to_candidate(
    group: Group,
    old: OldGroup,
    target_paths: list[Path],
    *,
    on_progress: ProgressCb | None,
) -> tuple[str, dict[str, Any] | None, int]:
    """把整组路径依次链接到一个旧 inode。

    返回 ``(status, info, rolled_back)``：
    - ``"ok"``：整组全部链接成功，``info`` 为构建信息；
    - ``"emlink"``：中途撞到链接上限，已回滚本组本次已加的全部链接；
    - ``"exdev"``：旧 inode 与暂存不在同一文件系统（尚未产生本组链接）。
    其他 OSError（EACCES / EROFS / ENOSPC 等）不属于“换一个旧 inode 能
    解决”的情形，包装成 ``ArchiveError`` 向上抛出，由主流程清理暂存且不发布。
    """
    created: list[Path] = []
    try:
        for target in target_paths:
            try:
                os.link(old.representative, target)
            except OSError as exc:
                if exc.errno == errno.EMLINK:
                    rolled = _rollback_group_links(created)
                    if on_progress:
                        on_progress(
                            "group-emlink",
                            f"旧 inode {old.ino} 链接数达上限（EMLINK）："
                            f"{group.min_rel()} 本组 {len(target_paths)} 条路径"
                            f"只链上 {len(created)} 条，已回滚 {rolled} 个临时链接",
                        )
                    return "emlink", None, rolled
                if exc.errno == errno.EXDEV:
                    return "exdev", None, 0
                raise ArchiveError(
                    f"复用旧快照 inode 失败 {old.representative} -> {target}: {exc}"
                ) from exc
            created.append(target)

        st = os.stat(target_paths[0])
        if on_progress:
            on_progress(
                "group-reuse",
                f"整组 {len(target_paths)} 条路径已复用旧 inode {old.ino}"
                f"（快照内实际 inode {st.st_ino}）：{group.min_rel()}",
            )
        return (
            "ok",
            {
                "reused": True,
                "dev": st.st_dev,
                "inode": st.st_ino,
                "fallback": None,
            },
            0,
        )
    except ArchiveError:
        # 链接过程中发生非 EMLINK 错误时，也尽量撤掉本组成品链接，
        # 随后外层 force_rmtree 会清理整个暂存目录。
        _rollback_group_links(created)
        raise


def build_group_with_reuse(
    group: Group,
    target_paths: list[Path],
    plan: ReusePlan | None,
    *,
    claimed_old: set[tuple[int, int]],
    dead_old: set[tuple[int, int]],
    build_dir: Path,
    inject_failure: bool,
    on_progress: ProgressCb | None,
) -> tuple[dict[str, Any], OldGroup | None, list[dict[str, Any]]]:
    """构建一个源分组：按候选序列复用旧 inode，EMLINK 整组回滚后改试，
    所有能容纳整组的旧 inode 都不可用时才复制为新 inode。

    ``claimed_old`` / ``dead_old`` 是本归档单内跨分组共享的占用表：
    一个旧 inode 在本单中最多被一个源分组成功占用；EMLINK 失败的候选
    在本单中不再重试（名额只会被并发任务进一步消耗，不会自行恢复）。

    返回 ``(build_info, actually_used_old, reuse_events)``；
    ``actually_used_old`` 为 ``None`` 表示该分组最终写了新 inode。
    """
    events: list[dict[str, Any]] = []
    need = len(group.members)

    def event(old: OldGroup, kind: str, **extra: Any) -> dict[str, Any]:
        return {"old_inode": old.ino, "old_dev": old.dev, "event": kind, **extra}

    # 没有分到任何旧 inode（同键旧 inode 数不足的独立组）：直接写新内容。
    if plan is None or plan.primary is None:
        info = _write_new_inode(
            group,
            target_paths,
            build_dir,
            inject_failure=inject_failure,
            on_progress=on_progress,
        )
        return info, None, events

    candidates = plan.candidates
    primary = plan.primary

    for position, old in enumerate(candidates):
        okey = (old.dev, old.ino)
        is_primary = position == 0 and okey == (primary.dev, primary.ino)

        if okey in claimed_old:
            # 首选旧 inode 已被本单更早的分组（经回滚改试）占用：
            # 本分组不能与之合并，直接改试后续候选。
            if is_primary:
                events.append(event(old, "primary-claimed"))
            continue
        if okey in dead_old:
            continue

        # 备选候选先做实时名额预检，只尝试“能容纳整组”的旧 inode；
        # 首选不做预检——以内核 link(2) 的结果为准，覆盖并发争用竞态。
        if not is_primary:
            free = old_inode_free_slots(old, live=True)
            if free < need:
                dead_old.add(okey)
                events.append(event(old, "capacity-skip", free_slots=free, need=need))
                if on_progress:
                    on_progress(
                        "group-emlink",
                        f"旧 inode {old.ino} 剩余链接名额 {free} < 本组路径数 {need}，"
                        f"跳过该候选：{group.min_rel()}",
                    )
                continue

        status, info, rolled = _link_group_to_candidate(
            group, old, target_paths, on_progress=on_progress
        )

        if status == "ok" and info is not None:
            claimed_old.add(okey)
            switched = okey != (primary.dev, primary.ino)
            events.append(
                event(
                    old,
                    "linked-switched" if switched else "linked",
                    paths=need,
                    switched=switched,
                )
            )
            if switched and on_progress:
                on_progress(
                    "group-reuse",
                    f"已改用另一旧 inode {old.ino} 整组复用 {need} 条路径"
                    f"（首选 {primary.ino} 未能容纳整组）：{group.min_rel()}",
                )
            return info, old, events

        if status == "emlink":
            dead_old.add(okey)
            events.append(
                event(
                    old,
                    "emlink-rollback",
                    links_rolled_back=rolled,
                    links_attempted=need,
                    need=need,
                )
            )
            continue

        if status == "exdev":
            # 旧快照与暂存跨文件系统：所有同键旧 inode 都在同一旧树，
            # 无需再试，按既有语义退化为复制并标记 cross-device-copy。
            events.append(event(old, "exdev-copy"))
            info = _write_new_inode(
                group,
                target_paths,
                build_dir,
                inject_failure=inject_failure,
                on_progress=on_progress,
            )
            info["fallback"] = "cross-device-copy"
            return info, None, events

    # 所有同键旧 inode 都无法整组复用（EMLINK 回滚 / 名额不足）：
    # 按需求“找不到才复制”，写一份新内容并把整组链到新 inode。
    if on_progress:
        on_progress(
            "group-copy",
            f"同 (SHA-256, 权限) 的旧 inode 均无法容纳整组 {need} 条路径，"
            f"改为写入新 inode：{group.min_rel()}",
        )
    info = _write_new_inode(
        group,
        target_paths,
        build_dir,
        inject_failure=inject_failure,
        on_progress=on_progress,
    )
    info["fallback"] = "link-capacity-copy"
    return info, None, events


# --------------------------------------------------------------------------- #
# 自检与发布
# --------------------------------------------------------------------------- #

def _verify_build(
    src_scan: ScanResult,
    tree: Path,
    groups: list[Group],
    build_infos: list[dict[str, Any]],
    used_olds: list[OldGroup | None],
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
    for g, info, used_old in zip(groups, build_infos, used_olds):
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

        # 3) 标记复用的分组必须确实指向“本次实际使用”的旧 inode
        #    （EMLINK 回滚后可能改配了另一个旧 inode）。
        if used_old is not None and info.get("reused") and not info.get("fallback"):
            if ino_key != (used_old.dev, used_old.ino):
                raise ArchiveError(
                    "自检失败：复用分组的实际 inode 与旧快照 inode 不一致 "
                    f"{g.min_rel()}: {ino_key} != {(used_old.dev, used_old.ino)}"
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
        plans = plan_reuse_candidates(src_groups, old_groups, assignment) if old_groups else {}
        reuse_possible = sum(1 for g in src_groups if plans.get(id(g)) and plans[id(g)].primary is not None)
        # 容量压力提示：顺序首选装不下整组的分组数（实际 EMLINK 恢复在构建期进行）。
        capacity_tight = 0
        for g in src_groups:
            plan = plans.get(id(g))
            if plan is not None and plan.primary is not None:
                if old_inode_free_slots(plan.primary) < len(g.members):
                    capacity_tight += 1
        emit(
            "match",
            f"按 (SHA-256, 权限) 匹配完成：{reuse_possible}/{len(src_groups)} 个源分组可复用旧 inode"
            + (f"；其中 {capacity_tight} 个首选旧 inode 名额不足，将在链接时回滚并改试能容纳整组的旧 inode"
               if capacity_tight else ""),
            percent=45,
        )

        # 先以可写权限创建全部目录；文件落盘后再恢复源目录权限，
        # 避免源目录为只读（封版 0555）时无法写入。
        for d in src_scan.dirs:
            target = tree / d.rel if d.rel else tree
            target.mkdir(parents=True, exist_ok=True)
            os.chmod(target, 0o700)

        build_infos: list[dict[str, Any]] = []
        used_olds: list[OldGroup | None] = []
        group_events: list[list[dict[str, Any]]] = []
        # 本单内旧 inode 占用 / EMLINK 失效表：保证不同源分组不合并到同一旧 inode，
        # 且并发争用导致的 EMLINK 候选不会被本组重复尝试。
        claimed_old: set[tuple[int, int]] = set()
        dead_old: set[tuple[int, int]] = set()
        reused_count = 0
        new_count = 0
        reused_bytes = 0
        new_bytes = 0
        total_bytes = 0
        emlink_group_count = 0
        emlink_recovered_count = 0
        switched_count = 0
        capacity_copy_count = 0

        total_groups = max(1, len(src_groups))
        for idx, group in enumerate(src_groups):
            target_paths = [tree / m.rel for m in group.members]

            # 故障注入在第一个“需要写新内容”的分组处触发真实写错误。
            # 复用成功的分组不写数据；任何最终退化为写新 inode 的分组都可能触发。
            write_inject = bool(inject_failure and new_count == 0)
            info, used_old, events = build_group_with_reuse(
                group,
                target_paths,
                plans.get(id(group)),
                claimed_old=claimed_old,
                dead_old=dead_old,
                build_dir=build_dir,
                inject_failure=write_inject,
                on_progress=on_progress,
            )

            build_infos.append(info)
            used_olds.append(used_old)
            group_events.append(events)
            total_bytes += group.size
            if info["reused"] and not info.get("fallback"):
                reused_count += 1
                reused_bytes += group.size
                if any(e.get("event") == "emlink-rollback" for e in events):
                    emlink_recovered_count += 1
                if used_old is not None and assignment.get(id(group)) is not None and (
                    (used_old.dev, used_old.ino)
                    != (assignment[id(group)].dev, assignment[id(group)].ino)
                ):
                    switched_count += 1
            else:
                new_count += 1
                new_bytes += group.size
                if info.get("fallback") == "link-capacity-copy":
                    capacity_copy_count += 1
            if any(e.get("event") == "emlink-rollback" for e in events):
                emlink_group_count += 1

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
        _verify_build(src_scan, tree, src_groups, build_infos, used_olds)

        now = utc_now_iso()
        group_records: list[dict[str, Any]] = []
        for g, info, used_old, events in zip(src_groups, build_infos, used_olds, group_events):
            primary = assignment.get(id(g))
            record_old = used_old if used_old is not None else primary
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
                    # 实际复用的旧 inode（EMLINK 回滚后可能是另一个旧 inode）；
                    # 跨设备复制时记录首选旧 inode 作为来源说明。
                    "old_snapshot_id": old_snapshot_id if record_old is not None else None,
                    "old_dev": record_old.dev if record_old is not None else None,
                    "old_inode": record_old.ino if record_old is not None else None,
                    "old_paths": record_old.paths if record_old is not None else [],
                    # 顺序配对的首选旧 inode（可能因 EMLINK/名额不足而改配）。
                    "primary_old_inode": primary.ino if primary is not None else None,
                    "reuse_switched": bool(
                        used_old is not None
                        and primary is not None
                        and (used_old.dev, used_old.ino) != (primary.dev, primary.ino)
                    ),
                    "emlink_recovered": any(
                        e.get("event") == "emlink-rollback" and info["reused"]
                        and not info.get("fallback")
                        for e in events
                    ),
                    "reuse_events": events,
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
                "emlink_groups": emlink_group_count,
                "emlink_recovered_groups": emlink_recovered_count,
                "reuse_switched_groups": switched_count,
                "link_capacity_copy_groups": capacity_copy_count,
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
            f"复用旧 inode {reused_count} 个分组"
            + (f"；EMLINK 回滚后改配成功 {emlink_recovered_count} 组"
               if emlink_recovered_count else ""),
            percent=100,
            snapshot_id=sid,
        )
        return manifest

    except Exception:
        # 任何失败（含写入错误、自检失败、发布失败）都清理暂存目录；
        # snapshots/ 下不会出现该 ID 的目录，即“不发布新快照”。
        force_rmtree(build_dir)
        raise
