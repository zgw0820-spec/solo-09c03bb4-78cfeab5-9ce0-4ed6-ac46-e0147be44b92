"""命令行入口：初始化样例 / 列出源与快照 / 执行归档。

用法示例::

    python -m app.cli init-samples
    python -m app.cli sources
    python -m app.cli snapshots
    python -m app.cli archive --source gw-gateway-v2-split --old <snapshot-id> \\
        --label split-demo --inject-failure
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from . import archive as archive_mod
from .config import get_settings
from . import samples as samples_mod
from . import store


def _print_json(obj: Any) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=2))


def cmd_init_samples(args: argparse.Namespace) -> int:
    result = samples_mod.build_demo_samples(
        args.data_root,
        build_example_snapshot=not args.no_example,
        progress=lambda msg: print(f"[init] {msg}", file=sys.stderr),
    )
    _print_json(result.to_dict())
    return 0


def cmd_sources(args: argparse.Namespace) -> int:
    settings = get_settings(args.data_root)
    _print_json({"sources": store.list_sources(settings.data_root)})
    return 0


def cmd_snapshots(args: argparse.Namespace) -> int:
    settings = get_settings(args.data_root)
    items = store.list_snapshots(settings.data_root)
    if args.source:
        items = [s for s in items if s.get("source_name") == args.source]
    if args.label:
        items = [s for s in items if s.get("label") == args.label]
    if args.format == "id":
        for s in items:
            print(s["id"])
    else:
        _print_json({"snapshots": items})
    return 0


def cmd_archive(args: argparse.Namespace) -> int:
    settings = get_settings(args.data_root)
    try:
        source_path, source_name = store.resolve_source_ref(settings.data_root, args.source)
        manifest = archive_mod.archive_snapshot(
            source_path=source_path,
            data_root=settings.data_root,
            old_snapshot_id=args.old or None,
            label=args.label or None,
            snapshot_id=args.snapshot_id,
            inject_failure=args.inject_failure,
            source_name=source_name,
            on_progress=lambda stage, message, **extra: print(
                f"[{stage}] {message}", file=sys.stderr
            ),
        )
    except Exception as exc:  # noqa: BLE001
        print(f"归档失败（未发布新快照）: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    if args.format == "id":
        print(manifest["id"])
    else:
        _print_json(
            {
                "id": manifest["id"],
                "created_at": manifest["created_at"],
                "label": manifest["label"],
                "source": manifest["source"],
                "old_snapshot_id": manifest["old_snapshot_id"],
                "stats": manifest["stats"],
            }
        )
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="app.cli",
        description="网关配置硬链接留档工具",
    )
    parser.add_argument(
        "--data-root",
        default=None,
        help="数据根目录（默认读 ARCHIVE_DATA_ROOT，再默认 /data）",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init-samples", help="创建拆分硬链接演示样例与基线快照")
    p_init.add_argument("--no-example", action="store_true", help="不预生成拆分示例快照")
    p_init.set_defaults(func=cmd_init_samples)

    p_src = sub.add_parser("sources", help="列出已封版源目录")
    p_src.set_defaults(func=cmd_sources)

    p_snaps = sub.add_parser("snapshots", help="列出已发布快照")
    p_snaps.add_argument("--source", default=None, help="按源目录名过滤")
    p_snaps.add_argument("--label", default=None, help="按标签过滤")
    p_snaps.add_argument("--format", choices=("json", "id"), default="json")
    p_snaps.set_defaults(func=cmd_snapshots)

    p_arch = sub.add_parser("archive", help="执行一次留档")
    p_arch.add_argument("--source", required=True, help="源目录名（sources/ 下）或绝对路径")
    p_arch.add_argument("--old", default=None, help="可复用旧快照 ID")
    p_arch.add_argument("--label", default=None, help="新快照标签")
    p_arch.add_argument("--snapshot-id", default=None, help="指定快照 ID（测试用）")
    p_arch.add_argument(
        "--inject-failure",
        action="store_true",
        help="故障注入：在首次写新数据时模拟 ENOSPC，验证不发布",
    )
    p_arch.add_argument("--format", choices=("json", "id"), default="json")
    p_arch.set_defaults(func=cmd_archive)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
