#!/usr/bin/env python3
"""初始化 Docker Compose / 本地运行所需的演示样例。

可直接运行：``python scripts/init_samples.py``
数据根目录由环境变量 ``ARCHIVE_DATA_ROOT`` 控制（容器内为 /data）。

默认同时构建「近满 inode / EMLINK 恢复」演示数据（会创建约 3×65000 个
填充硬链接，首次约十余秒）；只想要拆分硬链接样例时用 ``--no-nearfull``。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

# 允许在未安装为包、且以 scripts/ 为脚本目录运行时找到 /workspace 下的 app 包。
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.samples import build_demo_samples  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description="初始化网关硬链接归档演示样例")
    parser.add_argument(
        "--nearfull",
        dest="nearfull",
        action="store_true",
        default=True,
        help="构建近满 inode（EMLINK）演示数据（默认开启）",
    )
    parser.add_argument(
        "--no-nearfull",
        dest="nearfull",
        action="store_false",
        help="只构建拆分硬链接样例，跳过近满填充",
    )
    args = parser.parse_args()

    result = build_demo_samples(
        build_nearfull=args.nearfull,
        progress=lambda msg: print(f"[init-samples] {msg}"),
    )
    print(
        f"[init-samples] 完成：v1={result.v1_source}，v2={result.v2_source}，"
        f"baseline={result.baseline_snapshot_id}，example={result.split_example_snapshot_id}"
        + ("，近满演示已就绪（见 registry/demo-preset.json 的 nearfull 段）"
           if args.nearfull else "")
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
