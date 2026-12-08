#!/usr/bin/env bash
# 交付前核对脚本：pytest 单元/集成测试 -> 初始化样例（含近满 inode 演示）
# -> 启动 uvicorn -> 跑拆分样例 E2E 与近满 EMLINK 专项 E2E。
# 用法： bash scripts/verify.sh
# 可用环境变量： PYTHON（解释器）、ARCHIVE_DATA_ROOT、PORT
set -euo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
PY="${PYTHON:-}"
if [ -z "$PY" ]; then
  if [ -x /tmp/archvenv/bin/python ]; then PY=/tmp/archvenv/bin/python; else PY=python3; fi
fi
export PYTHONPATH="$ROOT${PYTHONPATH:+:$PYTHONPATH}"
export ARCHIVE_DATA_ROOT="${ARCHIVE_DATA_ROOT:-/tmp/gw-archive-verify}"
PORT="${PORT:-18080}"
BASE_URL="http://127.0.0.1:${PORT}"

echo "== Python: $PY =="
"$PY" --version

echo "== [1/5] pytest 测试套件（含 EMLINK 回滚/改配/并发/真实近满场景） =="
"$PY" -m pytest "$ROOT/tests" -q

echo "== [2/5] 初始化拆分硬链接样例 + 近满 inode 演示（约十余秒填充） =="
# 样例源与快照树含 0555 只读目录，普通 rm 无法删除其中条目，先恢复属主写位。
chmod -R u+w "$ARCHIVE_DATA_ROOT" 2>/dev/null || true
rm -rf "$ARCHIVE_DATA_ROOT"
mkdir -p "$ARCHIVE_DATA_ROOT"
"$PY" "$ROOT/scripts/init_samples.py" --nearfull

echo "== [3/5] 启动 FastAPI/uvicorn (${BASE_URL}) =="
"$PY" -m uvicorn app.main:app --host 127.0.0.1 --port "$PORT" \
  >"$ARCHIVE_DATA_ROOT/uvicorn.log" 2>&1 &
SRV_PID=$!
cleanup() { kill "$SRV_PID" 2>/dev/null || true; wait "$SRV_PID" 2>/dev/null || true; }
trap cleanup EXIT

"$PY" - <<PY
import os, time, urllib.request, sys
base = os.environ.get("BASE_URL", "$BASE_URL")
for i in range(90):
    try:
        with urllib.request.urlopen(base + "/api/health", timeout=3) as r:
            if r.status == 200:
                print("server healthy after", i * 0.5, "s")
                sys.exit(0)
    except Exception:
        time.sleep(0.5)
print("server did not become healthy")
sys.exit(1)
PY

echo "== [4/5] 拆分硬链接关键场景 E2E =="
BASE_URL="$BASE_URL" ARCHIVE_DATA_ROOT="$ARCHIVE_DATA_ROOT" "$PY" "$ROOT/scripts/e2e_check.py"

echo "== [5/5] 近满 inode / EMLINK 恢复专项 E2E =="
BASE_URL="$BASE_URL" ARCHIVE_DATA_ROOT="$ARCHIVE_DATA_ROOT" "$PY" "$ROOT/scripts/nearfull_check.py"

echo
echo "ALL VERIFY CHECKS PASSED"
