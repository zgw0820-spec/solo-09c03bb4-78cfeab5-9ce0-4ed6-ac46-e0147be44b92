#!/usr/bin/env python3
"""初始化 Docker Compose / 本地运行所需的演示样例。

可直接运行：``python scripts/init_samples.py``
数据根目录由环境变量 ``ARCHIVE_DATA_ROOT`` 控制（容器内为 /data）。
"""
from __future__ import annotations

import sys
from pathlib import Path

# 允许在未安装为包、且以 scripts/ 为脚本目录运行时找到 /workspace 下的 app 包。
ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.samples import build_demo_samples  # noqa: E402


def main() -> int:
    result = build_demo_samples(progress=lambda msg: print(f"[init-samples] {msg}"))
    print(
        f"[init-samples] 完成：v1={result.v1_source}，v2={result.v2_source}，"
        f"baseline={result.baseline_snapshot_id}，example={result.split_example_snapshot_id}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
