#!/usr/bin/env python3
"""对运行中的 FastAPI 服务核对「近满 inode / EMLINK 恢复」专项演示。

环境变量：
  BASE_URL          服务地址，默认 http://127.0.0.1:18080
  ARCHIVE_DATA_ROOT 数据根目录（与服务一致），默认 /data

核对流程：
  1. 健康检查 + /api/demo/preset 的 nearfull 段；
  2. POST /api/demo/nearfull/reset 重建填充名额（同时验证重置接口）；
  3. 经网页同款 POST /api/archive 跑 gw-gateway-nearfull + nearfull 基线；
  4. 统计：5 组 / 14 路径，复用 2、新建 3，EMLINK 2 组、回滚改配 1 组、
     名额不足复制 1 组，新增数据恰为预设 expected_new_bytes（655 B）；
  5. 磁盘级 inode：大组 8 路径全部 == big_backup 旧 inode（≠ 近满 big_primary），
     小组 == small 旧 inode 且其 nlink 达到 65000，紧组为同一新 inode；
  6. 详情 API 实时 inode 与磁盘一致；旧基线内容/权限/旧路径 inode 不变；
  7. 无 staging 残留；首页包含近满演练文案。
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

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.nearfull_demo import (  # noqa: E402
    BIG_CONTENT,
    SMALL_CONTENT,
)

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
        with urllib.request.urlopen(req, timeout=120) as resp:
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


def wait_job(job_id: str, timeout: float = 120.0) -> dict:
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
    print(f"== NEARFULL E2E against {BASE}  data={DATA} ==")
    health = wait_health()
    check(health.get("ok") is True, "健康检查", json.dumps(health, ensure_ascii=False))

    preset = request("GET", "/api/demo/preset")
    nf = preset.get("nearfull")
    check(isinstance(nf, dict) and nf.get("source") == "gw-gateway-nearfull",
          "预设含 nearfull 段且指向 gw-gateway-nearfull", str(preset.get("nearfull"))[:300])
    if not nf:
        return _finish(1)

    print("== 重置近满名额（POST /api/demo/nearfull/reset，约十余秒） ==")
    reset = request("POST", "/api/demo/nearfull/reset", {})
    check(reset.get("ok") is True and isinstance(reset.get("nearfull"), dict),
          "重置接口返回 ok 与近满信息", str(reset)[:300])
    nf = reset.get("nearfull") or nf
    oi = nf["old_inodes"]
    baseline_id = nf["baseline_snapshot_id"]
    base_tree = DATA / "snapshots" / baseline_id / "tree"
    check(base_tree.is_dir(), "磁盘上存在近满基线树", str(base_tree))

    old_before = checksum_tree(base_tree)

    label = "nearfull-e2e-" + time.strftime("%H%M%S")
    print(f"== 通过网页 API 提交近满演练（label={label}） ==")
    created = request(
        "POST", "/api/archive",
        {"source": nf["source"], "old_snapshot": baseline_id, "label": label},
    )
    job = wait_job(created["job_id"])
    check(job["status"] == "succeeded", "近满演练任务成功（EMLINK 恢复后整单不失败）",
          job.get("error") or job["status"])
    if job["status"] != "succeeded":
        print("\n".join(l["message"] for l in job.get("logs", [])))
        return _finish(1)

    sid = job["result"]["id"]
    detail = request("GET", f"/api/snapshots/{sid}")
    m = detail["manifest"]
    st = m["stats"]
    print("\n== 近满演练统计 ==")
    print(json.dumps(st, ensure_ascii=False, indent=2))

    check(st["source_groups"] == 5 and st["snapshot_groups"] == 5,
          "分组数 5 -> 5（大8/小2/紧2 + RELEASE + 限流）", json.dumps(st))
    check(st["file_paths"] == 14, "普通文件路径 14（8+2+2+1+1）", str(st["file_paths"]))
    check(st["reused_groups"] == 2 and st["new_groups"] == 3,
          "复用 2 组（大改配 O_B2、小卡边 O_S）/ 新建 3 组（紧组复制 + RELEASE + 限流）",
          json.dumps({k: st[k] for k in ("reused_groups", "new_groups")}))
    check(st["emlink_groups"] == 2, "真实 EMLINK 命中 2 组（大组、紧组）", str(st["emlink_groups"]))
    check(st["emlink_recovered_groups"] == 1, "EMLINK 回滚后改配成功 1 组（大组）",
          str(st["emlink_recovered_groups"]))
    check(st["reuse_switched_groups"] == 1, "改用另一旧 inode 1 组", str(st["reuse_switched_groups"]))
    check(st["link_capacity_copy_groups"] == 1, "名额不足复制回退 1 组（紧组）",
          str(st["link_capacity_copy_groups"]))
    check(st["bytes_new_written"] == nf["expected_new_bytes"] == 655,
          "新增数据量恰为 655 B（紧组170+RELEASE346+限流139）",
          f"stats={st['bytes_new_written']} preset={nf['expected_new_bytes']}")
    expected_reused = len(BIG_CONTENT.encode("utf-8")) + len(SMALL_CONTENT.encode("utf-8"))
    check(st["bytes_reused"] == expected_reused,
          f"复用数据量 {expected_reused} B（大组+小组内容，按分组计一次）",
          f"stats={st['bytes_reused']} expected={expected_reused}")

    tree = DATA / "snapshots" / sid / "tree"
    bg = next(g for g in m["groups"] if g["paths"][0].startswith("edge/big/"))
    sg = next(g for g in m["groups"] if g["paths"][0].startswith("edge/small/"))
    tg = next(g for g in m["groups"] if g["paths"][0].startswith("edge/tight/"))

    big_disk = {os.stat(tree / p).st_ino for p in bg["paths"]}
    check(len(bg["paths"]) == 8 and len(big_disk) == 1, "大组 8 路径在新快照中仍是同一个 inode",
          str(big_disk))
    check(big_disk == {oi["big_backup"]}, "大组 8 路径实际 inode 全部等于备用旧 inode O_B2",
          f"disk={big_disk} O_B2={oi['big_backup']} O_B1={oi['big_primary']}")
    check(oi["big_backup"] != oi["big_primary"], "两个同内容旧 inode 互不相同（独立组未合并）",
          f"{oi['big_primary']} vs {oi['big_backup']}")
    check(bg["primary_old_inode"] == oi["big_primary"] and bg["old_inode"] == oi["big_backup"]
          and bg["reuse_switched"] and bg["emlink_recovered"],
          "清单记录：首选近满 O_B1，EMLINK 回滚后实际改用 O_B2",
          json.dumps({k: bg.get(k) for k in ("primary_old_inode", "old_inode", "reuse_switched", "emlink_recovered")}, ensure_ascii=False))

    small_disk = {os.stat(tree / p).st_ino for p in sg["paths"]}
    check(len(small_disk) == 1 and small_disk == {oi["small"]},
          "小组 2 路径卡边复用 O_S（同一 inode）", f"disk={small_disk} O_S={oi['small']}")
    small_rep = base_tree / nf["old_rel_paths"]["small"][0]
    check(small_rep.stat().st_nlink == 65000, "小组复用后 O_S 的 st_nlink 恰好达到内核上限 65000",
          f"nlink={small_rep.stat().st_nlink}")

    tight_disk = {os.stat(tree / p).st_ino for p in tg["paths"]}
    check(len(tight_disk) == 1 and tight_disk != {oi["tight"]},
          "紧组 2 路径复制为同一个新 inode（≠ 近满 O_T）", f"disk={tight_disk} O_T={oi['tight']}")
    check(tg["reused"] is False and tg["fallback"] == "link-capacity-copy",
          "紧组清单标记 link-capacity-copy", str(tg.get("fallback")))

    # API 实时行 inode 与磁盘一致。
    api_inos = {f["path"]: f["inode"] for f in detail["files"]}
    mismatch = [p for p, ino in api_inos.items() if os.stat(tree / p).st_ino != ino]
    check(not mismatch, "详情 API 的实时 inode 与磁盘一致", str(mismatch[:5]))
    nf_rows = [f for f in detail["files"] if f["path"].startswith("edge/big/")]
    check(len(nf_rows) == 8 and len({f["inode"] for f in nf_rows}) == 1
          and all(f["reused"] and f["reuse_switched"] for f in nf_rows),
          "网页大组 8 行均显示复用改配标签数据", f"rows={len(nf_rows)}")

    # 旧基线原样：内容哈希 / 权限 / 各旧路径 inode 全部不变。
    old_after = checksum_tree(base_tree)
    check(old_after == old_before, "旧近满基线所有文件的内容/权限/路径 inode 保持原样")

    staging_left = list((DATA / "staging").glob("build-*"))
    check(not staging_left, "暂存目录无 build-* 残留", str(staging_left[:3]))

    status, html = request("GET", "/", raw=True)
    check(status == 200 and "近满 inode" in html and "EMLINK" in html
          and "新增文件数据量" in html,
          "原网页包含近满 EMLINK 演练卡片与 inode/新增数据量文案")

    return _finish(0 if not failures else 1)


def _finish(code: int) -> int:
    if failures:
        print(f"\nNEARFULL E2E FAILED: {len(failures)} 项 -> " + "; ".join(failures))
    else:
        print("\nNEARFULL E2E ALL CHECKS PASSED ✅")
    return code


if __name__ == "__main__":
    sys.exit(main())
