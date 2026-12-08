"""内置演示样例：网关配置封版目录 + “拆分硬链接后再留档”场景。

生成内容（幂等：已存在的源/快照不会重复创建）::

    sources/gw-gateway-v1/          封版 v1.0.0
        routes/ingress.yaml 与 routes/ingress-alias.yaml  硬链接组 H1 (0644)
        secrets/token.yaml 与 secrets/token-backup.yaml    硬链接组 H2 (0600)
        另有普通配置、证书、脚本(0755)、手册与一个被跳过的符号链接
    snapshots/<S1>/                 对 v1 的首次留档（无旧快照，全量新建）
    sources/gw-gateway-v2-split/    封版 v2.0.0-rc1（拆分硬链接后的源）
        H1 的两份相同内容被拆成两个独立 inode：
            routes/v2/ingress-main.yaml
            routes/v2/ingress-copy.yaml
        H2 仍为硬链接组，但路径迁移到 secrets-v2/
        多个文件仅改路径/改名，内容与权限不变
        upstreams/svc-b.yaml 内容变更；新增 routes/v2/ratelimit.yaml
    snapshots/<S2>/                 用 S1 作旧快照留档 v2（网页可复现）
    registry/demo-preset.json       网页“一键载入拆分样例”的预设
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, asdict
from pathlib import Path
from typing import Any

from . import archive as archive_mod
from .config import Settings, get_settings
from .store import write_demo_preset

V1_NAME = "gw-gateway-v1"
V2_NAME = "gw-gateway-v2-split"
BASELINE_LABEL = "baseline-v1"
SPLIT_LABEL = "split-demo-v2"
PRESET_FILE = "demo-preset.json"

# --------------------------------------------------------------------------- #
# 固定内容（字节级一致才能命中 (sha256, mode) 复用）
# --------------------------------------------------------------------------- #

RELEASE_V1 = json.dumps(
    {
        "product": "edge-gateway",
        "version": "v1.0.0",
        "sealed": True,
        "sealed_at": "2026-12-01T09:00:00Z",
        "channel": "stable",
        "note": "首次封版：routes/ingress 硬链接组与 secrets/token 硬链接组",
    },
    ensure_ascii=False,
    indent=2,
) + "\n"

GATEWAY_YAML = """# edge-gateway main config (v1.0.0)
gateway:
  name: edge-gw-01
  listen: 0.0.0.0:443
  admin_listen: 127.0.0.1:9090
  log_level: info
  config_version: 1
"""

INGRESS_YAML = """# HTTPRoute ingress (v1) —— 本文件与 ingress-alias.yaml 是同一个 inode
apiVersion: gateway.networking.k8s.io/v1
kind: HTTPRoute
metadata:
  name: ingress-main
  namespace: edge
  annotations:
    archive-demo: hardlink-group-h1
spec:
  hostnames:
    - api.example.com
  rules:
    - matches:
        - path:
            type: PathPrefix
            value: /v1
      backendRefs:
        - name: svc-a
          port: 8080
"""

API_YAML = """# api route (v1)
kind: HTTPRoute
name: api-v1
paths: [/api, /healthz]
upstream: svc-a:8080
timeout_ms: 3000
"""

SVC_A_YAML = """upstream:
  name: svc-a
  endpoints:
    - 10.0.1.11:8080
    - 10.0.1.12:8080
  healthy: true
"""

SVC_B_V1_YAML = """upstream:
  name: svc-b
  endpoints:
    - 10.0.2.21:9000
  circuit_breaker:
    threshold: 5
"""

SVC_B_V2_YAML = """upstream:
  name: svc-b
  endpoints:
    - 10.0.2.21:9000
    - 10.0.2.22:9000
  circuit_breaker:
    threshold: 10
  retry: 2
"""

TLS_CRT = """-----BEGIN CERTIFICATE-----
FAKE-CERT-BODY-v1-LINE-0001-AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA
FAKE-CERT-BODY-v1-LINE-0002-BBBBBBBBBBBBBBBBBBBBBBBBBBBBBBBB
FAKE-CERT-BODY-v1-LINE-0003-CCCCCCCCCCCCCCCCCCCCCCCCCCCCCCCC
-----END CERTIFICATE-----
"""

TLS_KEY = """-----BEGIN PRIVATE KEY-----
FAKE-PRIVATE-KEY-v1-gw-token-key-DO-NOT-USE-IN-PRODUCTION
-----END PRIVATE KEY-----
"""

TOKEN_YAML = """# gateway auth token (v1) —— token.yaml 与 token-backup.yaml 硬链接
token: gw-token-v1-aaaaaaaa-bbbb-cccc-dddd
issuer: edge-gateway
ttl_seconds: 3600
"""

RELOAD_SH = """#!/usr/bin/env bash
set -euo pipefail
# reload edge-gateway configuration (v1)
exec gatewayctl reload --config /etc/gateway/gateway.yaml
"""

RUNBOOK_MD = """# 网关配置运行手册 v1

## 发布流程
1. 确认源目录已封版（RELEASE.json sealed=true，目录只读）。
2. 在留档页选择源目录与可复用旧快照，生成硬链接快照。
3. 核对网页中的实际 inode 与新增数据量后灰度上线。

## 回滚
快照目录可独立读取，直接用 snapshots/<id>/tree 恢复配置。
"""

RATELIMIT_YAML = """# new in v2: global rate limiting
kind: RateLimit
name: global
requests_per_minute: 600
burst: 120
"""

RELEASE_V2 = json.dumps(
    {
        "product": "edge-gateway",
        "version": "v2.0.0-rc1",
        "sealed": True,
        "sealed_at": "2026-12-08T08:30:00Z",
        "channel": "release-candidate",
        "note": "拆分 v1 的 ingress 硬链接为两个独立 inode；目录重组/改名；svc-b 扩容；新增限流",
        "split_hardlinks": ["routes/ingress.yaml", "routes/ingress-alias.yaml"],
    },
    ensure_ascii=False,
    indent=2,
) + "\n"


@dataclass
class DemoResult:
    data_root: str
    v1_source: str
    v2_source: str
    baseline_snapshot_id: str
    split_example_snapshot_id: str
    preset_path: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


# --------------------------------------------------------------------------- #
# 构建辅助
# --------------------------------------------------------------------------- #

def _write_file(path: Path, content: str, mode: int = 0o644) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    os.chmod(path, mode)
    return path


def _hardlink_pair(first: Path, second: Path, content: str, mode: int = 0o644) -> None:
    _write_file(first, content, mode)
    second.parent.mkdir(parents=True, exist_ok=True)
    if second.exists() or second.is_symlink():
        second.unlink()
    os.link(first, second)  # 第二个入口与第一个同一 inode，权限随 inode


def _seal(source: Path) -> None:
    """模拟封版：目录置为只读 0555（文件在写入时已设置目标权限）。

    os.walk 在产出每个目录前已完成扫描，因此在循环中把当前目录改成 0555
    不影响本次遍历继续进入子目录。
    """
    for current, _dirnames, _filenames in os.walk(source):
        os.chmod(current, 0o555)


def _build_v1(root: Path) -> Path:
    src = root / "sources" / V1_NAME
    if (src / "RELEASE.json").is_file():
        return src

    _write_file(src / "RELEASE.json", RELEASE_V1)
    _write_file(src / "gateway" / "gateway.yaml", GATEWAY_YAML)

    _hardlink_pair(
        src / "routes" / "ingress.yaml",
        src / "routes" / "ingress-alias.yaml",
        INGRESS_YAML,
        mode=0o644,
    )
    _write_file(src / "routes" / "api.yaml", API_YAML)

    _write_file(src / "upstream" / "svc-a.yaml", SVC_A_YAML)
    _write_file(src / "upstream" / "svc-b.yaml", SVC_B_V1_YAML)

    _write_file(src / "certs" / "tls.crt", TLS_CRT)
    _write_file(src / "certs" / "tls.key", TLS_KEY, mode=0o600)

    _hardlink_pair(
        src / "secrets" / "token.yaml",
        src / "secrets" / "token-backup.yaml",
        TOKEN_YAML,
        mode=0o600,
    )

    _write_file(src / "scripts" / "reload.sh", RELOAD_SH, mode=0o755)
    _write_file(src / "docs" / "runbook.md", RUNBOOK_MD)

    # 符号链接不属于“目录/普通文件”，归档时应被跳过并出现在 skipped 列表。
    link = src / "gateway" / "current-config.yaml"
    if not link.exists():
        os.symlink("gateway.yaml", link)

    _seal(src)
    return src


def _build_v2(root: Path) -> Path:
    src = root / "sources" / V2_NAME
    if (src / "RELEASE.json").is_file():
        return src

    _write_file(src / "RELEASE.json", RELEASE_V2)

    # 仅改路径：gateway/gateway.yaml -> config/gateway.yaml，内容权限不变
    _write_file(src / "config" / "gateway.yaml", GATEWAY_YAML, mode=0o644)

    # 关键场景：v1 的硬链接组 H1 在此被“拆分”为两个独立普通文件（不同 inode，
    # 内容完全相同），并且都换了路径。
    _write_file(src / "routes" / "v2" / "ingress-main.yaml", INGRESS_YAML, mode=0o644)
    _write_file(src / "routes" / "v2" / "ingress-copy.yaml", INGRESS_YAML, mode=0o644)

    # 未变内容（路径保持）
    _write_file(src / "routes" / "api.yaml", API_YAML)

    # 目录改名 upstream -> upstreams，内容不变
    _write_file(src / "upstreams" / "svc-a.yaml", SVC_A_YAML)
    # 内容变更 -> 无法命中旧键，必须写新数据
    _write_file(src / "upstreams" / "svc-b.yaml", SVC_B_V2_YAML)

    _write_file(src / "certs" / "tls.crt", TLS_CRT)
    _write_file(src / "certs" / "tls.key", TLS_KEY, mode=0o600)

    # H2 仍是硬链接组，但整体迁移到 secrets-v2/（路径变、分组不变、权限 0600）
    _hardlink_pair(
        src / "secrets-v2" / "api-token.yaml",
        src / "secrets-v2" / "api-token-mirror.yaml",
        TOKEN_YAML,
        mode=0o600,
    )

    # 脚本改目录 scripts -> ops，权限 0755 不变
    _write_file(src / "ops" / "reload.sh", RELOAD_SH, mode=0o755)
    # 手册改名
    _write_file(src / "docs" / "runbook-v2.md", RUNBOOK_MD)

    # 全新文件
    _write_file(src / "routes" / "v2" / "ratelimit.yaml", RATELIMIT_YAML)

    link = src / "config" / "current.yaml"
    if not link.exists():
        os.symlink("gateway.yaml", link)

    _seal(src)
    return src


def _find_snapshot_by_label(root: Path, label: str, source_name: str) -> str | None:
    snaps = root / "snapshots"
    if not snaps.is_dir():
        return None
    for child in sorted(snaps.iterdir(), reverse=True):
        mf = child / archive_mod.MANIFEST_NAME
        if not mf.is_file():
            continue
        try:
            m = json.loads(mf.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            continue
        if m.get("label") == label and (m.get("source") or {}).get("name") == source_name:
            return m["id"]
    return None


def build_demo_samples(
    data_root: str | Path | Settings | None = None,
    *,
    build_example_snapshot: bool = True,
    build_nearfull: bool = False,
    progress: Any = None,
) -> DemoResult:
    """创建整套样例（源 + 基线快照 + 拆分示例快照 + 网页预设）。

    ``build_nearfull=True`` 时额外创建“近满 inode / EMLINK 恢复”演示数据
    （含约 3×65000 个填充硬链接，耗时约十余秒）；测试默认关闭以保持套件快速。
    """
    settings = get_settings(data_root) if not isinstance(data_root, Settings) else data_root
    settings.ensure_layout()
    root = settings.data_root

    def log(msg: str) -> None:
        if progress:
            progress(msg)

    log(f"创建封版源 {V1_NAME} …")
    v1 = _build_v1(root)
    log(f"创建拆分硬链接源 {V2_NAME} …")
    v2 = _build_v2(root)

    baseline_id = _find_snapshot_by_label(root, BASELINE_LABEL, V1_NAME)
    if baseline_id is None:
        log("对 v1 生成基线快照（无旧快照，全量新建）…")
        s1 = archive_mod.archive_snapshot(
            source_path=v1,
            data_root=root,
            old_snapshot_id=None,
            label=BASELINE_LABEL,
            source_name=V1_NAME,
        )
        baseline_id = s1["id"]
    else:
        log(f"复用已有基线快照 {baseline_id}")

    example_id = _find_snapshot_by_label(root, SPLIT_LABEL, V2_NAME)
    if build_example_snapshot and example_id is None:
        log("用基线快照留档拆分后的 v2（演示 inode 复用）…")
        s2 = archive_mod.archive_snapshot(
            source_path=v2,
            data_root=root,
            old_snapshot_id=baseline_id,
            label=SPLIT_LABEL,
            source_name=V2_NAME,
        )
        example_id = s2["id"]
    elif example_id is None:
        example_id = ""

    preset = {
        "scenario": "split-hardlinks",
        "source": V2_NAME,
        "old_snapshot": baseline_id,
        "v1_source": V1_NAME,
        "v2_split_source": V2_NAME,
        "baseline_snapshot_id": baseline_id,
        "example_snapshot_id": example_id or None,
        "description": "v1 的 ingress 硬链接组在 v2 中被拆成两个独立 inode，"
        "同时多个文件改路径；选择 v2-split 源与 baseline-v1 旧快照生成留档。",
    }

    nearfull_info: dict[str, Any] | None = None
    if build_nearfull:
        # 延迟导入，避免测试只构建拆分样例时承担近满填充成本与循环导入。
        from .nearfull_demo import build_nearfull_demo

        nf = build_nearfull_demo(root, progress=lambda msg: log(f"[nearfull] {msg}"))
        nearfull_info = nf.to_dict()
        preset["nearfull"] = nearfull_info
        log(
            f"近满 inode 演示就绪：源 {nf.v2_source}，基线 {nf.baseline_snapshot_id}，"
            f"预期新增 {nf.expected_new_bytes} B"
        )

    write_demo_preset(root, preset)
    return DemoResult(
        data_root=str(root),
        v1_source=V1_NAME,
        v2_source=V2_NAME,
        baseline_snapshot_id=baseline_id,
        split_example_snapshot_id=example_id or "",
        preset_path=str(root / "registry" / PRESET_FILE),
    )
