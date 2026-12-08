#!/usr/bin/env python3
"""对正在运行的 FastAPI 服务做关键场景端到端核对（标准库 + 磁盘直查）。

环境变量：
  BASE_URL          服务地址，默认 http://127.0.0.1:18080
  ARCHIVE_DATA_ROOT 数据根目录（与服务一致），默认 /data

核对项：
  1. 健康检查 / 样例预设 / 源与快照列表；
  2. 经网页同款 POST /api/archive 跑「v2-split + baseline-v1」并轮询成功；
  3. 详情 API 的统计与实时 inode；
  4. 磁盘上硬链接分组与复用关系（拆分后一份复用旧 H1、一份新 inode 等）；
  5. 故障注入任务失败且快照集合不变；
  6. 旧快照内容/权限/路径 inode 全程不变；
  7. 首页包含关键文案。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

BASE = os.environ.get("BASE_URL", "http://127.0.0.1:18080").rstrip("/")
DATA = Path(os.environ.get("ARCHIVE_DATA_ROOT", "/data"))

failures: list[str] = []


def check(cond: bool, label: str, detail: str = "") -> None:
    mark = "PASS" if cond else "FAIL"
    print(f"[{mark}] {label}" + (f" -- {detail}" if detail and not cond else ""))
    if not cond:
        failures.append(label + (f" ({detail})" if detail else ""))


def request(method: str, path: str, body: dict | None = None, *, raw: bool = False):
    data = None
    headers = {}
    if body is not None:
        data = json.dumps(body).encode("utf-8")
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            payload = resp.read()
            if raw:
                return resp.status, payload.decode("utf-8")
            return json.loads(payload.decode("utf-8"))
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")
        if raw:
            return exc.code, text
        raise AssertionError(f"{method} {path} -> HTTP {exc.code}: {text}") from exc


def wait_health(timeout: float = 40.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            return request("GET", "/api/health")
        except Exception as exc:  # noqa: BLE001
            last = exc
            time.sleep(0.5)
    raise RuntimeError(f"服务健康检查超时: {last}")


def wait_job(job_id: str, timeout: float = 60.0) -> dict:
    deadline = time.time() + timeout
    while time.time() < deadline:
        job = request("GET", f"/api/jobs/{job_id}")
        if job["status"] in ("succeeded", "failed"):
            return job
        time.sleep(0.4)
    raise RuntimeError(f"任务 {job_id} 轮询超时")


def checksum_tree(tree: Path) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for current, _dirs, files in os.walk(tree):
        for name in files:
            p = Path(current) / name
            st = os.lstat(p)
            if not __import__("stat").S_ISREG(st.st_mode):
                continue
            h = hashlib.sha256()
            with open(p, "rb") as fh:
                for chunk in iter(lambda: fh.read(1 << 20), b""):
                    h.update(chunk)
            rel = p.relative_to(tree).as_posix()
            out[rel] = {"sha256": h.hexdigest(), "mode": st.st_mode & 0o7777, "inode": st.st_ino}
    return out


def main() -> int:
    print(f"== E2E  against {BASE}  data={DATA} ==")
    health = wait_health()
    check(health.get("ok") is True, "健康检查", json.dumps(health, ensure_ascii=False))

    preset = request("GET", "/api/demo/preset")
    check(preset.get("source") == "gw-gateway-v2-split", "样例预设指向 v2-split", str(preset))
    baseline_id = preset.get("old_snapshot")
    check(bool(baseline_id), "样例预设含基线旧快照 ID", str(preset))

    sources = request("GET", "/api/sources")["sources"]
    names = {s["name"] for s in sources}
    check({"gw-gateway-v1", "gw-gateway-v2-split"} <= names, "网页列出两个封版样例源", str(names))
    v2 = next((s for s in sources if s["name"] == "gw-gateway-v2-split"), None)
    check(bool(v2 and v2.get("sealed")), "v2 源标记为已封版", str(v2))

    snapshots_before = request("GET", "/api/snapshots")["snapshots"]
    before_ids = {s["id"] for s in snapshots_before}
    check(baseline_id in before_ids, "基线快照在列表中", baseline_id)

    base_tree = DATA / "snapshots" / baseline_id / "tree"
    old_before = checksum_tree(base_tree)
    check(len(old_before) >= 12, "旧快照树文件数 >= 12", str(len(old_before)))

    # ---- 经网页 API 生成新快照 ----
    label = "e2e-web-" + time.strftime("%H%M%S")
    created = request(
        "POST",
        "/api/archive",
        {"source": "gw-gateway-v2-split", "old_snapshot": baseline_id, "label": label},
    )
    job = wait_job(created["job_id"])
    check(job["status"] == "succeeded", "网页归档任务成功", job.get("error") or job["status"])
    if job["status"] != "succeeded":
        print("\n".join(l["message"] for l in job.get("logs", [])))
        return _finish(1)

    sid = job["result"]["id"]
    detail = request("GET", f"/api/snapshots/{sid}")
    m = detail["manifest"]
    st = m["stats"]
    print("\n== 新快照统计 ==")
    print(json.dumps(st, ensure_ascii=False, indent=2))

    check(st["source_groups"] == 13 and st["snapshot_groups"] == 13,
          "硬链接分组数 13 -> 13（与源一致）", json.dumps(st))
    check(st["reused_groups"] == 9 and st["new_groups"] == 4,
          "复用 9 组 / 新建 4 组", json.dumps(st))
    check(st["bytes_new_written"] == 1016, "新增文件数据量恰为 1016 B", str(st["bytes_new_written"]))
    check(st["bytes_reused"] == 1797, "复用内容数据量 1797 B", str(st["bytes_reused"]))
    check(st["skipped_other"] == 1, "跳过 1 个符号链接", str(st["skipped_other"]))

    # API 实时行 inode 与磁盘一致
    tree = DATA / "snapshots" / sid / "tree"
    api_inos = {f["path"]: f["inode"] for f in detail["files"]}
    disk_mismatch = [p for p, ino in api_inos.items() if os.stat(tree / p).st_ino != ino]
    check(not disk_mismatch, "详情 API 的 inode 与磁盘实时一致", str(disk_mismatch[:5]))

    # ---- 磁盘级 inode / 分组核对 ----
    h1_old = os.stat(base_tree / "routes" / "ingress.yaml").st_ino
    im = os.stat(tree / "routes" / "v2" / "ingress-main.yaml").st_ino
    ic = os.stat(tree / "routes" / "v2" / "ingress-copy.yaml").st_ino
    check(im != ic, "拆分后的两份 ingress 在新快照中仍是不同 inode", f"{im} vs {ic}")
    check(len({im, ic} & {h1_old}) == 1, "拆分两份中恰有一份复用旧 H1 inode",
          f"old_h1={h1_old}, main={im}, copy={ic}")
    check(os.stat(tree / "config" / "gateway.yaml").st_ino
          == os.stat(base_tree / "gateway" / "gateway.yaml").st_ino,
          "改名后的 gateway.yaml 复用旧 inode（跨路径复用）")
    tok_new = os.stat(tree / "secrets-v2" / "api-token.yaml").st_ino
    tok_new_m = os.stat(tree / "secrets-v2" / "api-token-mirror.yaml").st_ino
    tok_old = os.stat(base_tree / "secrets" / "token.yaml").st_ino
    check(tok_new == tok_new_m == tok_old, "迁移路径的 token 硬链接组保持分组并复用旧 inode",
          f"{tok_new}/{tok_new_m}/{tok_old}")
    check(os.stat(tree / "ops" / "reload.sh").st_mode & 0o7777 == 0o755,
          "脚本权限 0755 保留")
    check(os.stat(tree / "certs" / "tls.key").st_mode & 0o7777 == 0o600,
          "私钥权限 0600 保留（权限维度参与复用匹配）")
    check(not (tree / "config" / "current.yaml").exists(), "符号链接未进入快照树")

    # 新快照可独立读取：直接从磁盘读回关键文件内容
    check((tree / "RELEASE.json").is_file() and "v2.0.0-rc1" in (tree / "RELEASE.json").read_text(),
          "快照树可独立读取且内容正确")

    # ---- 旧快照原样 ----
    old_after = checksum_tree(base_tree)
    check(old_after == old_before, "旧快照所有文件的内容/权限/路径 inode 保持原样")

    # ---- 故障注入：不发布 ----
    fail_created = request(
        "POST", "/api/archive",
        {"source": "gw-gateway-v2-split", "old_snapshot": baseline_id, "inject_failure": True},
    )
    fj = wait_job(fail_created["job_id"])
    check(fj["status"] == "failed", "故障注入任务状态为 failed", fj.get("error") or "")
    snapshots_after_fail = request("GET", "/api/snapshots")["snapshots"]
    after_fail_ids = {s["id"] for s in snapshots_after_fail}
    check(after_fail_ids == before_ids | {sid},
          "失败任务未发布新快照（成功的那次仍在）",
          f"extra={after_fail_ids - (before_ids | {sid})}")
    staging_left = list((DATA / "staging").glob("build-*"))
    check(not staging_left, "暂存目录已清理，无 build-* 残留", str(staging_left[:3]))
    old_after2 = checksum_tree(base_tree)
    check(old_after2 == old_before, "故障回滚后旧快照仍原样")

    # ---- 首页 ----
    status, html = request("GET", "/", raw=True)
    check(status == 200 and "新增文件数据量" in html and "inode" in html,
          "留档网页可访问且包含 inode / 新增数据量文案")

    return _finish(0 if not failures else 1)


def _finish(code: int) -> int:
    if failures:
        print(f"\nE2E FAILED: {len(failures)} 项 -> " + "; ".join(failures))
    else:
        print("\nE2E ALL CHECKS PASSED ✅")
    return code


if __name__ == "__main__":
    sys.exit(main())
