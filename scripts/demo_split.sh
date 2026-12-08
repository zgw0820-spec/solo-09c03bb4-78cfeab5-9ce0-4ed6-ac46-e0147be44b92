#!/usr/bin/env bash
# 命令行演示「拆分硬链接后再留档」：初始化样例 -> 取基线快照 ID -> 用 v2-split 留档。
# 用法： bash scripts/demo_split.sh
# 环境变量： PYTHON、ARCHIVE_DATA_ROOT（容器内为 /data）
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-python3}"
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export ARCHIVE_DATA_ROOT="${ARCHIVE_DATA_ROOT:-/data}"

"$PY" "$ROOT/scripts/init_samples.py"

BASE_ID="$("$PY" -m app.cli --data-root "$ARCHIVE_DATA_ROOT" snapshots \
  --source gw-gateway-v1 --label baseline-v1 --format id | head -n 1)"
echo "基线旧快照: $BASE_ID"

NEW_ID="$("$PY" -m app.cli --data-root "$ARCHIVE_DATA_ROOT" archive \
  --source gw-gateway-v2-split --old "$BASE_ID" \
  --label "split-demo-cli-$(date +%Y%m%d%H%M%S)" --format id)"
echo "新快照: $NEW_ID"
echo "查看清单: $ARCHIVE_DATA_ROOT/snapshots/$NEW_ID/snapshot.json"
echo "网页详情: http://localhost:8000/ （或 Compose 映射的 8080 端口）"
