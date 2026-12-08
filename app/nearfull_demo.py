"""近满 inode（EMLINK）演示样例：一大一小两个硬链接组遭遇链接上限。

场景（全部使用真实的 ``link(2)`` / 内核 ``EMLINK``，不是模拟开关）::

    sources/gw-gateway-nearfull-v1/          旧基线源（封版）
        nf-base/01-big-primary-{a,b}.yaml    同一内容+0644 的独立旧组 O_B1（近满）
        nf-base/02-big-backup-{a,b}.yaml      同内容同权限的另一个独立旧组 O_B2（充足）
        nf-base/03-small-{a,b}.yaml          小组旧 inode O_S（内容不同，0644）
        nf-base/04-tight-{a,b}.yaml          紧组旧 inode O_T（0600）
        nf-base/05-topology.yaml
    snapshots/<BN>/                          对 v1 的首次留档（nearfull-baseline-v1）
    link-fill/<tag>/f-00000…                 填充硬链接目录（在快照树之外），
                                             把 O_B1/O_S/O_T 的 st_nlink 顶到
                                             距 Linux 链接上限 65000 仅余
                                             3 / 2 / 1 个名额

    sources/gw-gateway-nearfull/             新演示源（封版）
        edge/big/node-01..08.yaml            大硬链接组（8 路径，同一源 inode）
        edge/small/svc{,-mirror}.yaml        小硬链接组（2 路径）
        edge/tight/key{,-mirror}.yaml        紧硬链接组（2 路径，0600）
        RELEASE.json、edge/ratelimit.yaml    无旧键的新内容（计入新增数据量）

对 BN 留档新源时，修复后的流程（首次运行、填充状态新鲜）：

* 大组首选顺序配对到 O_B1（旧 inode 按 ino 排序的第一个同键候选）：
  链上 3 条后第 4 条触发真实 EMLINK → 回滚本组 3 个链接 → 改试 O_B2，
  8 条整组成功（新快照中大组 8 路径的实际 inode 全部等于 O_B2）；
* 小组首选 O_S 仅剩 2 名额：2 条正好卡边全部复用，O_S 的 nlink 达到 65000；
* 紧组首选 O_T 仅剩 1 名额：第 1 条成功、第 2 条 EMLINK → 回滚 → 同键无其他
  旧 inode → 复制为新 inode（manifest ``fallback=link-capacity-copy``）。

重复演练会消耗卡边名额；``reset_nearfull_fill``（网页“重置近满名额”按钮 /
``POST /api/demo/nearfull/reset`` / nearfull_check.py）会清空填充目录并重新
顶到上限再回退指定名额，使演示可重复。
"""
from __future__ import annotations

import errno
import json
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import archive as archive_mod
from .config import Settings, get_settings
from .samples import _find_snapshot_by_label, _hardlink_pair, _seal, _write_file

NF_V1_NAME = "gw-gateway-nearfull-v1"
NF_V2_NAME = "gw-gateway-nearfull"
NF_BASELINE_LABEL = "nearfull-baseline-v1"
NF_FILL_DIRNAME = "link-fill"
FILL_MARKER = ".nearfull-fill.json"

# 大组 8 条路径；其首选旧 inode 只留 3 个名额 -> 必然在第 4 条 EMLINK。
BIG_GROUP_PATHS = 8
BIG_PRIMARY_FREE = 3
# 小组 2 条路径；旧 inode 正好留 2 个名额 -> 卡边整组复用成功。
SMALL_GROUP_PATHS = 2
SMALL_FREE = 2
# 紧组 2 条路径（0600）；旧 inode 只留 1 个名额 -> 第二条 EMLINK 后复制。
TIGHT_GROUP_PATHS = 2
TIGHT_FREE = 1

BIG_CONTENT = """# nearfull big group —— 8 条路径共享一个源 inode
# 内容与旧基线的 big-primary / big-backup 两个独立旧组完全一致（0644）
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: nearfull-big
  namespace: edge-nearfull
  annotations:
    archive-demo: emlink-big-group
    path-count: "8"
spec:
  hostnames:
    - big.nearfull.example.com
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /big
      backendRefs:
        - name: big-svc
          port: 8080
"""

SMALL_CONTENT = """# nearfull small group —— 2 条路径共享一个源 inode（0644）
kind: HTTPRoute
name: nearfull-small
paths: [/small, /small-healthz]
upstream: small-svc:8080
"""

TIGHT_CONTENT = """# nearfull tight group —— 2 条路径共享一个源 inode（权限 0600）
token: nearfull-tight-token-iiii-jjjj-kkkk
issuer: edge-gateway-nearfull
ttl_seconds: 600
"""

RATELIMIT_CONTENT = """# nearfull demo new file: rate limit for the near-full scenario
kind: RateLimit
name: nearfull-global
requests_per_minute: 1200
burst: 240
"""

RELEASE_NF_V1 = json.dumps(
    {
        "product": "edge-gateway",
        "version": "nf-v1.0.0",
        "sealed": True,
        "sealed_at": "2026-12-08T10:00:00Z",
        "scenario": "nearfull-inode-baseline",
        "note": "同一内容+权限的两个独立旧组 big-primary/big-backup；small 与 tight 卡近满",
    },
    ensure_ascii=False,
    indent=2,
) + "\n"

RELEASE_NF_V2 = json.dumps(
    {
        "product": "edge-gateway",
        "version": "nf-v2.0.0-demo",
        "sealed": True,
        "sealed_at": "2026-12-08T11:00:00Z",
        "scenario": "nearfull-emlink-recovery",
        "big_group_paths": BIG_GROUP_PATHS,
        "small_group_paths": SMALL_GROUP_PATHS,
        "tight_group_paths": TIGHT_GROUP_PATHS,
        "note": "大组首选近满 O_B1 触发 EMLINK 回滚后改链 O_B2；小组卡边复用；紧组复制",
    },
    ensure_ascii=False,
    indent=2,
) + "\n"

ProgressCb = Callable[[str], None]


@dataclass
class NearfullDemoInfo:
    data_root: str
    v1_source: str
    v2_source: str
    baseline_snapshot_id: str
    fill_dir: str
    old_inodes: dict[str, int] = field(default_factory=dict)
    old_rel_paths: dict[str, list[str]] = field(default_factory=dict)
    free_slots: dict[str, int] = field(default_factory=dict)
    group_paths: dict[str, int] = field(default_factory=dict)
    content_bytes: dict[str, int] = field(default_factory=dict)
    expected_new_bytes: int = 0
    fill_markers: dict[str, dict[str, Any]] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        # 给网页 / 核对脚本提供与其他预设一致的键名。
        data["source"] = self.v2_source
        data["old_snapshot"] = self.baseline_snapshot_id
        return data


# --------------------------------------------------------------------------- #
# 构建辅助
# --------------------------------------------------------------------------- #

def _log(progress: ProgressCb | None, msg: str) -> None:
    if progress is not None:
        progress(msg)


def _build_nf_v1(root: Path) -> Path:
    src = root / "sources" / NF_V1_NAME
    if (src / "RELEASE.json").is_file():
        return src

    _write_file(src / "RELEASE.json", RELEASE_NF_V1)

    # 同 (内容, 0644) 的两个独立硬链接组 -> 两个不同旧 inode。
    # 文件名数字前缀决定基线快照中分组的构建顺序与 inode 号大小，
    # 使复用匹配按 ino 排序时首选恰好是“近满”的 O_B1（EMLINK 演练主角）。
    _hardlink_pair(
        src / "nf-base" / "01-big-primary-a.yaml",
        src / "nf-base" / "01-big-primary-b.yaml",
        BIG_CONTENT,
        mode=0o644,
    )
    _hardlink_pair(
        src / "nf-base" / "02-big-backup-a.yaml",
        src / "nf-base" / "02-big-backup-b.yaml",
        BIG_CONTENT,
        mode=0o644,
    )
    _hardlink_pair(
        src / "nf-base" / "03-small-a.yaml",
        src / "nf-base" / "03-small-b.yaml",
        SMALL_CONTENT,
        mode=0o644,
    )
    _hardlink_pair(
        src / "nf-base" / "04-tight-a.yaml",
        src / "nf-base" / "04-tight-b.yaml",
        TIGHT_CONTENT,
        mode=0o600,
    )
    _write_file(src / "nf-base" / "05-topology.yaml", "# nearfull baseline topology\nnodes: 4\n", 0o644)

    _seal(src)
    return src


def _build_nf_v2(root: Path) -> Path:
    src = root / "sources" / NF_V2_NAME
    if (src / "RELEASE.json").is_file():
        return src

    _write_file(src / "RELEASE.json", RELEASE_NF_V2)

    # 大硬链接组：先写 node-00，再把其余 7 条路径 link 到同一 inode。
    big_first = src / "edge" / "big" / "node-01.yaml"
    _write_file(big_first, BIG_CONTENT, mode=0o644)
    for i in range(2, BIG_GROUP_PATHS + 1):
        target = src / "edge" / "big" / f"node-{i:02d}.yaml"
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            target.unlink()
        os.link(big_first, target)

    _hardlink_pair(
        src / "edge" / "small" / "svc.yaml",
        src / "edge" / "small" / "svc-mirror.yaml",
        SMALL_CONTENT,
        mode=0o644,
    )
    _hardlink_pair(
        src / "edge" / "tight" / "key.yaml",
        src / "edge" / "tight" / "key-mirror.yaml",
        TIGHT_CONTENT,
        mode=0o600,
    )
    _write_file(src / "edge" / "ratelimit.yaml", RATELIMIT_CONTENT, mode=0o644)

    _seal(src)
    return src


def _fill_near_full(
    rep: Path, tag: str, free_slots: int, fill_root: Path, *, force: bool,
    progress: ProgressCb | None = None,
) -> dict[str, Any]:
    """把 ``rep`` 的 inode 用填充硬链接顶到内核 EMLINK 上限，再删掉
    ``free_slots`` 个填充入口，使该 inode 恰好还能接收 ``free_slots`` 个链接。

    填充目录位于数据根下（与快照同一文件系统），且在快照树之外；填充链接
    只是额外目录项，不复制任何内容数据。返回写入 marker 的状态 dict。
    """
    fill_dir = fill_root / tag
    marker_path = fill_dir / FILL_MARKER
    if marker_path.is_file() and not force:
        try:
            marker = json.loads(marker_path.read_text(encoding="utf-8"))
            if rep.stat().st_ino == marker.get("ino") and rep.stat().st_nlink == marker.get("final_nlink"):
                _log(progress, f"近满填充 {tag} 已就绪（ino {marker.get('ino')}，余 {free_slots} 名额），跳过")
                return marker
        except (json.JSONDecodeError, OSError):
            pass

    # 清掉旧填充目录（只含我们创建的填充入口；删除会把 inode nlink 回落）。
    archive_mod.force_rmtree(fill_dir)
    fill_dir.mkdir(parents=True, exist_ok=True)

    created: list[Path] = []
    i = 0
    cap_nlink: int | None = None
    while True:
        dst = fill_dir / f"f-{i:06d}"
        try:
            os.link(rep, dst)
        except OSError as exc:
            if exc.errno != errno.EMLINK:
                raise
            cap_nlink = rep.stat().st_nlink
            break
        created.append(dst)
        i += 1
        if i % 10000 == 0:
            _log(progress, f"  {tag}: 已创建 {i} 个填充链接…")

    if cap_nlink is None:  # 理论不可达：循环必然以 EMLINK 结束
        cap_nlink = rep.stat().st_nlink

    # 回退最后 free_slots 个填充入口 -> 正好留出 free_slots 个整组名额。
    for dst in created[-free_slots:]:
        dst.unlink()

    final_nlink = rep.stat().st_nlink
    marker = {
        "tag": tag,
        "ino": rep.stat().st_ino,
        "path": str(rep),
        "link_cap": cap_nlink,
        "free_slots": free_slots,
        "final_nlink": final_nlink,
        "filler_entries": len(created) - free_slots,
    }
    marker_path.write_text(json.dumps(marker, ensure_ascii=False, indent=2), encoding="utf-8")
    _log(
        progress,
        f"近满填充 {tag}: ino {marker['ino']} 上限 nlink={cap_nlink}，"
        f"回退后 nlink={final_nlink}（预留 {free_slots} 名额，填充入口 {marker['filler_entries']} 个）",
    )
    return marker


def build_nearfull_demo(
    data_root: str | Path | Settings | None = None,
    *,
    progress: ProgressCb | None = None,
    force_fill: bool = False,
) -> NearfullDemoInfo:
    """创建近满 inode 演示的全部数据：两个封版源 + 基线快照 + 三处近满填充。

    幂等：源与基线快照已存在则复用；填充按 marker / 实时 nlink 决定是否重建，
    ``force_fill=True`` 时无条件重建填充（网页“重置近满名额”使用）。
    """
    settings = get_settings(data_root) if not isinstance(data_root, Settings) else data_root
    settings.ensure_layout()
    root = settings.data_root

    _log(progress, f"创建近满演示旧源 {NF_V1_NAME} …")
    v1 = _build_nf_v1(root)
    _log(progress, f"创建近满演示新源 {NF_V2_NAME} …")
    v2 = _build_nf_v2(root)

    baseline_id = _find_snapshot_by_label(root, NF_BASELINE_LABEL, NF_V1_NAME)
    if baseline_id is None:
        _log(progress, "对近满旧源生成基线快照（无旧快照，全量新建）…")
        s1 = archive_mod.archive_snapshot(
            source_path=v1,
            data_root=root,
            old_snapshot_id=None,
            label=NF_BASELINE_LABEL,
            source_name=NF_V1_NAME,
            on_progress=lambda stage, msg, **_k: _log(progress, f"  [{stage}] {msg}"),
        )
        baseline_id = s1["id"]
    else:
        _log(progress, f"复用已有近满基线快照 {baseline_id}")

    base_tree = root / "snapshots" / baseline_id / archive_mod.TREE_DIRNAME
    targets = {
        "big_primary": (base_tree / "nf-base" / "01-big-primary-a.yaml", BIG_PRIMARY_FREE),
        "big_backup": (base_tree / "nf-base" / "02-big-backup-a.yaml", 0),  # 不填充，名额充足
        "small": (base_tree / "nf-base" / "03-small-a.yaml", SMALL_FREE),
        "tight": (base_tree / "nf-base" / "04-tight-a.yaml", TIGHT_FREE),
    }
    for name, (rep, _free) in targets.items():
        if not rep.is_file():
            raise archive_mod.ArchiveError(f"近满基线缺少预期文件: {rep}")

    # 复用匹配在同键内按 ino 升序取首选；确认近满主角 O_B1 的 inode 小于
    # 备用 O_B2（数字前缀已保证基线分组按路径顺序构建），否则演练的首选
    # 会落到充足候选上，无法在网页日志中展示真实 EMLINK 回滚改链。
    if targets["big_primary"][0].stat().st_ino > targets["big_backup"][0].stat().st_ino:
        raise archive_mod.ArchiveError(
            "近满演示布局异常：big_primary inode 大于 big_backup，"
            "顺序配对不会首选近满 inode，请清理数据根后重新初始化"
        )

    fill_root = root / NF_FILL_DIRNAME
    markers: dict[str, dict[str, Any]] = {}
    # big_backup 不做近满填充；其余三个顶到近满并预留整组名额。
    for tag in ("big_primary", "small", "tight"):
        rep, free = targets[tag]
        markers[tag] = _fill_near_full(
            rep, tag, free, fill_root, force=force_fill, progress=progress
        )

    old_inodes = {name: rep.stat().st_ino for name, (rep, _f) in targets.items()}
    old_rel_paths = {
        "big_primary": ["nf-base/01-big-primary-a.yaml", "nf-base/01-big-primary-b.yaml"],
        "big_backup": ["nf-base/02-big-backup-a.yaml", "nf-base/02-big-backup-b.yaml"],
        "small": ["nf-base/03-small-a.yaml", "nf-base/03-small-b.yaml"],
        "tight": ["nf-base/04-tight-a.yaml", "nf-base/04-tight-b.yaml"],
    }
    free_slots = {
        "big_primary": BIG_PRIMARY_FREE,
        "big_backup": archive_mod.LINUX_LINK_MAX
        - (targets["big_backup"][0].stat().st_nlink),
        "small": SMALL_FREE,
        "tight": TIGHT_FREE,
    }
    group_paths = {
        "big": BIG_GROUP_PATHS,
        "small": SMALL_GROUP_PATHS,
        "tight": TIGHT_GROUP_PATHS,
    }
    content_bytes = {
        "big": len(BIG_CONTENT.encode("utf-8")),
        "small": len(SMALL_CONTENT.encode("utf-8")),
        "tight": len(TIGHT_CONTENT.encode("utf-8")),
        "release_v2": len(RELEASE_NF_V2.encode("utf-8")),
        "ratelimit": len(RATELIMIT_CONTENT.encode("utf-8")),
    }
    # 首次新鲜状态下的演练结果：BIG 复用 O_B2、SMALL 卡边复用 O_S；
    # TIGHT 无候选复制，外加 RELEASE_V2 与 ratelimit 两个全新文件 -> 新增字节。
    expected_new_bytes = (
        content_bytes["tight"] + content_bytes["release_v2"] + content_bytes["ratelimit"]
    )

    info = NearfullDemoInfo(
        data_root=str(root),
        v1_source=NF_V1_NAME,
        v2_source=NF_V2_NAME,
        baseline_snapshot_id=baseline_id,
        fill_dir=str(fill_root),
        old_inodes=old_inodes,
        old_rel_paths=old_rel_paths,
        free_slots=free_slots,
        group_paths=group_paths,
        content_bytes=content_bytes,
        expected_new_bytes=expected_new_bytes,
        fill_markers=markers,
    )
    _log(
        progress,
        f"近满演示就绪：基线 {baseline_id}，旧 inode "
        f"O_B1={old_inodes['big_primary']}(余{BIG_PRIMARY_FREE}) / "
        f"O_B2={old_inodes['big_backup']}(充足) / "
        f"O_S={old_inodes['small']}(余{SMALL_FREE}) / "
        f"O_T={old_inodes['tight']}(余{TIGHT_FREE})；"
        f"预期新增数据 {expected_new_bytes} B",
    )
    return info


def reset_nearfull_fill(
    data_root: str | Path | Settings | None = None, *, progress: ProgressCb | None = None
) -> NearfullDemoInfo:
    """重建三处近满填充，把名额恢复到演示设计值（网页重置按钮 / 核对脚本使用）。"""
    return build_nearfull_demo(data_root, progress=progress, force_fill=True)
