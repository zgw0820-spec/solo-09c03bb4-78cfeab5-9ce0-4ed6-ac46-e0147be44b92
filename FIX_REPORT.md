# 网关配置归档 · EMLINK 复用修复报告

日期：2026-12-08
范围：`app/archive.py` 复用流程、近满 inode 演示数据与网页、Docker Compose 启动链路、测试与核对脚本。

---

## 1. 问题与根因

原流程在 `app/archive.py::_reuse_old_inode` 中把一个源硬链接组的全部目标路径
**依次 `os.link()` 到匹配的旧 inode**，但：

1. 匹配（`match_reuse`）只按 `(SHA-256, 权限位)` 做 1:1 配对，**不考虑旧 inode 的剩余链接名额**
   （`PC_LINK_MAX - st_nlink`）。当旧 inode 接近 `st_nlink` 上限（Linux 本地文件系统为 65000）时，
   一组 K 条路径可能只链上 j < K 条就收到 `EMLINK`。
2. 旧代码对非 `EXDEV` 的链接错误直接 `raise ArchiveError`，主入口 `except` 只做整单
   `force_rmtree(build_dir)` 后抛出 —— **整单失败、不发布**；本组已链上的部分入口虽然随暂存目录
   被删，但没有“撤掉本组链接 → 换一个能容纳整组的旧 inode → 再不行才复制”的恢复流程。
3. 排查中还发现一个会破坏“旧快照权限保持原样”的连带缺陷：`force_rmtree` 对目录树里的**每个文件**
   执行 `os.chmod(fp, 0o600)` 再删除。当被删文件是指向旧快照 inode 的硬链接时
   （EMLINK 失败后的暂存树、近满演示的填充目录都是这种情况），`chmod` 会经由共享 inode
   **把旧快照文件的权限位改成 0600**，导致后续按 `(内容, 权限)` 匹配错位。
   （在近满 E2E 首轮复现中，重置接口的清理把本应 0644 的 `big-primary`/`small` 旧 inode
   改成了 0600，正是这个缺陷的实测表现。）

环境实测：本机 `/workspace`（ext4）`pathconf(PC_LINK_MAX)=65000`；overlay `/tmp` 上
`pathconf` 误报 127，但内核真实 `EMLINK` 阈值仍是 65000（填充到 nlink=65000 后第 3 次链接
返回 `Errno 31 Too many links`）；创建 65000 个填充硬链接约 2.2 s、占目录项约 1.9 MB。

## 2. 修复内容

### 2.1 核心引擎 `app/archive.py`

- 新增 `fs_link_max(path)` 与 `old_inode_free_slots(og, live=...)`：以 `pathconf(_PC_LINK_MAX)`
  为提示，对 overlay/沙箱误报的小值按 Linux 标准上限 65000 兜底；链接前可重新 `stat` 取实时
  `st_nlink`（覆盖并发争用）。**容量只作规划/预检，最终以 `link(2)` 的 EMLINK 为准。**
- `OldGroup` 增加 `nlink` / `link_max` 字段，`build_old_groups` 扫描时记录真实链接数与上限。
- 保留 `match_reuse` 的确定性 1:1 顺序配对作为每组的**首选**（常规场景配对与历史行为完全一致，
  原有 7 个测试与既有实测数字不变）；新增 `plan_reuse_candidates` 为每个已配对源组生成候选序列
  `[首选, 同键其他旧 inode（最佳适配排序：能容纳整组者按剩余名额越贴近需求越优先，再按 ino）]`。
- 用 `_link_group_to_candidate()` 替换原 `_reuse_old_inode()`：
  - 整组逐条链接；**遇到 `EMLINK` 立即 `_rollback_group_links()` 只 unlink 本组在暂存树中
    已成功的目标入口**（旧 inode 的 nlink 回落到尝试前），返回 `emlink`；
  - `EXDEV` 维持原跨设备复制回退（`fallback="cross-device-copy"`）；
  - 其余错误（EACCES/EROFS/ENOSPC 等）包装为 `ArchiveError` 上抛，整单清理不发布
    （保留 `test_real_link_failure_rolls_back_and_keeps_old` 的语义）。
- 新增 `build_group_with_reuse()` 编排：本单共享 `claimed_old`（成功占用表）与 `dead_old`
  （EMLINK/名额不足失效表）——同一旧 inode 在一个归档单内最多服务一个源分组；首选被更早分组的
  改配占用时自动转备选；备选先做实时整组名额预检；所有同键旧 inode 都无法整组复用时
  **才写新 inode**，标记 `fallback="link-capacity-copy"`。
- `_verify_build` 改为按“本次实际使用的旧 inode”校验复用关系；既有的“每组快照内恰好一个 inode、
  不同源组不得合并”自检保留并继续兜底。
- 清单每组新增 `primary_old_inode`、`reuse_switched`、`emlink_recovered`、`reuse_events`
  （含 `emlink-rollback` 的回滚条数、`capacity-skip` 名额等）；`stats` 新增
  `emlink_groups / emlink_recovered_groups / reuse_switched_groups / link_capacity_copy_groups`。
- **重写 `force_rmtree`**：自顶向下只 `chmod` 目录（恢复 0700，目录 inode 不可能被硬链接），
  删除文件时只 `unlink`、**不再 chmod 文件**，从根上保证失败清理/填充清理不会改写与旧快照
  共享的 inode 权限。

不变的 invariants：每个源硬链接组在新快照中恰好一个 inode；内容+权限相同的独立组仍 1:1 分到
不同旧 inode（数量受限时未配对组写新 inode，绝不合并）；旧快照内容/权限/旧路径 inode 不变
（被复用 inode 的 nlink 增长是固有行为）；任何写入/自检/发布失败仍清理暂存、不发布新快照。

### 2.2 近满 inode 演示 `app/nearfull_demo.py`（新文件）

- 构造两套封版源与基线：旧源 `gw-gateway-nearfull-v1` 中同一 `(BIG_CONTENT,0644)` 有
  **两个独立旧组 O_B1（`01-big-primary`）/ O_B2（`02-big-backup`）**；另有小组 O_S（0644，2 路径）
  与紧组 O_T（0600，2 路径）。基线快照 `nearfull-baseline-v1`。
- `_fill_near_full()` 在快照树外的 `/data/link-fill/<tag>/` 用真实 `os.link` 把目标 inode
  填到内核 EMLINK（约 65000 条），再删除指定数量填充入口，使 O_B1/O_S/O_T 分别仅剩
  **3 / 2 / 1** 个名额；写 marker 幂等；`reset_nearfull_fill()` 强制重建供重复演练。
  路径数字前缀保证基线分组按路径顺序构建、O_B1 的 inode 小于 O_B2（匹配按 ino 升序首选 O_B1），
  构建时有顺序守卫。
- 新源 `gw-gateway-nearfull`：大组 8 路径、小组 2 路径、紧组 2 路径（0600）+ RELEASE + 限流文件，
  共 5 组 / 14 路径；新鲜状态预期新增 **655 B**（紧组 170 + RELEASE 346 + 限流 139）。
- `samples.build_demo_samples(..., build_nearfull=False)` 默认不构建近满数据（保持既有测试快速）；
  `scripts/init_samples.py` 增加 `--nearfull/--no-nearfull`，**默认开启**；
  预设 `registry/demo-preset.json` 增加 `nearfull` 段（含源名、基线 ID、四个真实旧 inode、名额、
  预期字节数），`to_dict()` 同时给出与其他预设一致的 `source/old_snapshot` 键。

### 2.3 Web / API / Compose

- `app/main.py` 新增 `POST /api/demo/nearfull/reset`（线程池同步执行重建填充，返回最新预设）。
- `app/store.py` 详情行透传 `primary_old_inode / reuse_switched / emlink_recovered / reuse_events`。
- `app/web/index.html`（原页面增量扩展，无外部依赖）：新增
  **「近满 inode（EMLINK）复用修复 · 专项演练」** 卡片，含场景说明、预设 inode/名额展示、
  「一键运行（自动重置名额→提交归档→轮询→打开详情）」「仅重置名额」「并发双单争用」三个按钮
  与独立日志框；详情统计新增「EMLINK 回滚改配」卡；文件表复用标签支持
  「EMLINK 回滚后改链（首选 inode）」与「名额不足→复制新 inode」；“仅新建”筛选包含复制回退行。
  原有拆分样例卡片、表单、轮询、筛选等全部保留。
- `Dockerfile` 启动命令改为 `python scripts/init_samples.py --nearfull && exec uvicorn ...`；
  `docker-compose.yml` 健康检查 `start_period` 20s → 90s（容纳首次约 3×65000 填充）；
  卷、端口、同文件系统约束不变。
- 新增 `scripts/nearfull_check.py`（30+ 项 HTTP+磁盘核对，自动调重置接口）；
  `scripts/verify.sh` 升级为 5 步：pytest（14 用例）→ 初始化（含近满）→ uvicorn →
  `e2e_check.py` → `nearfull_check.py`，并 `export ARCHIVE_DATA_ROOT`。
- README 增补 EMLINK 设计、近满演练章节、新 API、新测试与核对方式。

## 3. 实测结果（本沙箱）

环境：Python 3.11.2 + 临时 venv（安装 requirements + pytest + httpx；FastAPI 0.165 /
pytest 9.2）；数据根分别用 `/tmp/gw-fix/*`、`/tmp/gw-verify-data`、`/tmp/gw-verify-final`、
`/tmp/gw-verify-green`（overlay/ext4，真实 EMLINK 上限 65000）。**本沙箱无 docker/podman
二进制也无 docker.sock，无法在此执行 `docker compose up`**；改用与容器 CMD 完全相同的命令序列
（`init_samples.py --nearfull` → `uvicorn app.main:app` → 两套 E2E）在本地等价验证。

### 3.1 自动化测试：14 passed

`PYTHONPATH=. pytest tests/ -q` → **14 passed**（原 `tests/test_archive.py` 7 个全部原样通过；
新增 `tests/test_emlink_reuse.py` 7 个）：

1. `test_emlink_mid_group_rolls_back_and_switches_old_inode`：monkeypatch 让 O1 在 2 条真链后
   抛 EMLINK（5 路径大组）→ 断言回滚 2 个链接、整组 5 路径全部落到 O2、
   `reuse_switched/emlink_recovered`、O1 nlink 回到 2、O2 nlink=2+5=7、无暂存残留。
2. `test_identical_content_independent_groups_stay_separate`：同内容同权限的两个独立旧组与两个
   独立新组 → 两个新 inode 恰好等于两个不同旧 inode。
3. `test_nearfull_real_emlink_demo_outcomes`：真实 65000 上限填充跑完整近满模块 + 归档，
   断言大组真实 EMLINK（链上 3 条）后改链 O_B2、小组卡边复用且 O_S nlink=65000、
   紧组 `link-capacity-copy`、`bytes_new_written=655`。
4. `test_concurrent_archives_contend_near_full_inode`：两个线程同时归档同一 2 路径源、争用
   仅剩 2 名额的唯一旧 inode → 两单都成功、每组严格一个 inode、至多一单复用、其余容量复制、
   旧快照校验和不变、无残留。
5. `test_reset_nearfull_fill_restores_slots`：消耗卡边名额后重置，nlink 恢复 C-2，
   且 0644 旧 inode 权限不被重置清理改写。
6. `test_force_rmtree_never_chmods_hardlinked_inode`：只读目录中的硬链接被清理后，
   旧文件模式仍 0644、nlink 回落为 1。
7. `test_write_failure_after_reuse_keeps_old_snapshot_mode`：先成功复用一个旧组、
   再在后续新组注入 ENOSPC → 任务失败不发布、旧快照校验和（含 mode/inode）完全不变。

### 3.2 一键核对 `bash scripts/verify.sh`（最终干净运行，数据根 `/tmp/gw-verify-green`，端口 18081）

日志 `/tmp/gw-fix/verify-green.log`，结尾：

```
14 passed, 1 warning in 41.84s
[拆分样例 E2E] E2E ALL CHECKS PASSED ✅   （28 项，含复用 9/新建 4、新增 1016 B、故障注入不发布）
[近满专项 E2E] NEARFULL E2E ALL CHECKS PASSED ✅
ALL VERIFY CHECKS PASSED
VERIFY GREEN EXIT=0
```

近满 E2E 关键实测行（全部 PASS）：

```
[PASS] 预设含 nearfull 段且指向 gw-gateway-nearfull
[PASS] 重置接口返回 ok 与近满信息
[PASS] 近满演练任务成功（EMLINK 恢复后整单不失败）
[PASS] 分组数 5 -> 5（大8/小2/紧2 + RELEASE + 限流）
[PASS] 复用 2 组（大改配 O_B2、小卡边 O_S）/ 新建 3 组（紧组复制 + RELEASE + 限流）
[PASS] 真实 EMLINK 命中 2 组（大组、紧组）
[PASS] EMLINK 回滚后改配成功 1 组（大组）
[PASS] 改用另一旧 inode 1 组
[PASS] 名额不足复制回退 1 组（紧组）
[PASS] 新增数据量恰为 655 B（紧组170+RELEASE346+限流139）
[PASS] 复用数据量 710 B（大组+小组内容，按分组计一次）
[PASS] 大组 8 路径实际 inode 全部等于备用旧 inode O_B2
[PASS] 清单记录：首选近满 O_B1，EMLINK 回滚后实际改用 O_B2
[PASS] 小组 2 路径卡边复用 O_S（同一 inode）
[PASS] 小组复用后 O_S 的 st_nlink 恰好达到内核上限 65000
[PASS] 紧组 2 路径复制为同一个新 inode（≠ 近满 O_T）
[PASS] 旧近满基线所有文件的内容/权限/路径 inode 保持原样
[PASS] 暂存目录无 build-* 残留
[PASS] 原网页包含近满 EMLINK 演练卡片与 inode/新增数据量文案
```

该次运行后磁盘直查（HTTP 重置→归档全链路，且使用修复后的清理）：

```
01-big-primary-a.yaml ino=5770985 nlink=64997 mode=644   # 余 3；大组尝试后已回滚
02-big-backup-a.yaml  ino=5770986 nlink=10    mode=644   # 旧 2 入口 + 大组 8 入口
03-small-a.yaml       ino=5770989 nlink=65000 mode=644   # 小组卡边用满
04-tight-a.yaml       ino=5770990 nlink=64999 mode=600   # 紧组 1 条成功后回滚
```

发布的 `nearfull-e2e-131148` 清单：`big primary=5770985 -> old=5770986 switch=True emlink=True`；
`small old=5770989`；`tight fallback=link-capacity-copy`；`bytes_new_written=655`。

### 3.3 题目要求的三类试跑（均已实际执行并留证）

- **改用另一旧 inode**：上面的近满 HTTP 演练（真实 EMLINK，大组 O_B1→O_B2）；
  另有注入式确定性脚本 `/tmp/gw-fix/repro_emlink.py` 输出
  `[group-emlink] ... 只链上 2 条，已回滚 2 个临时链接` →
  `[group-reuse] 已改用另一旧 inode 5943765 整组复用 5 条路径`，
  断言 `disk inodes of 5 paths: {5943765}`、`O1 nlink after: 2`、`SCRATCH EMLINK-SWITCH OK`。
- **复制回退**：近满紧组真实 EMLINK 后 `fallback=link-capacity-copy`（E2E + pytest）；
  原有的跨设备 `EXDEV` 回退测试 `test_cross_device_link_falls_back_to_copy` 在全套件中继续通过
  （3 组 `cross-device-copy`、分组结构不变）。
- **写入失败**：`scripts/e2e_check.py` 的故障注入任务在绿色 verify 中
  `[PASS] 故障注入任务状态为 failed / 失败任务未发布新快照 / 暂存目录已清理 / 故障回滚后旧快照仍原样`；
  `tests/test_archive.py::test_injected_write_failure_atomic_no_publish`
  与新增 `test_write_failure_after_reuse_keeps_old_snapshot_mode` 均通过。
- 网页 JS 经 `node --check` 语法校验通过；`docker-compose.yml` 经 YAML 解析与结构断言
  （build `.`、`8080:8000`、`ARCHIVE_DATA_ROOT=/data`、卷 `archive-data:/data`、
  healthcheck `start_period: 90s`）；全部 Python 文件 `py_compile` 通过。

## 4. 改动文件清单

新增：

- `app/nearfull_demo.py` —— 近满 EMLINK 演示数据/真实填充/重置。
- `tests/test_emlink_reuse.py` —— 7 个 EMLINK/并发/清理回归用例。
- `scripts/nearfull_check.py` —— 近满专项 HTTP+磁盘 E2E。
- `FIX_REPORT.md` —— 本报告。

修改：

- `app/archive.py` —— 容量提示、候选规划、EMLINK 回滚改试编排、容量复制回退、
  清单/统计扩展、`force_rmtree` 不再 chmod 硬链接文件。
- `app/store.py` —— 详情行透传恢复标记/事件。
- `app/main.py` —— `POST /api/demo/nearfull/reset`。
- `app/samples.py` —— 可选构建近满数据并写入预设 `nearfull` 段。
- `app/web/index.html` —— 近满演练卡片、控制器、标签/统计/筛选增强。
- `scripts/init_samples.py` —— `--nearfull` 默认开启。
- `scripts/verify.sh` —— 14 测试 + 双 E2E、导出数据根。
- `Dockerfile` —— 启动初始化带 `--nearfull`。
- `docker-compose.yml` —— 健康检查宽限 90s。
- `README.md` —— 修复设计、近满演练、API、验证与目录说明。

未做 git commit（按约定仅在用户要求时提交）；工作区保留全部改动供核对。

## 5. 余项与注意

1. **未能在本沙箱实际执行 `docker compose up --build`**：环境无 docker/podman 运行时与
   docker.sock。已用容器同款命令序列（同一份 `Dockerfile` CMD 的两步、同一 requirements 安装的
   依赖、同一数据根布局）完成本地等价启动与两套 E2E 全绿。请在有 Docker 的环境执行
   `docker compose up --build -d` 做最终确认；首次启动初始化近满填充约十余秒（健康检查已给 90s
   宽限），`docker compose logs -f archive-web` 看到 `Uvicorn running` 后打开 <http://localhost:8080>
   即可点「一键运行近满 EMLINK 演练」。
2. 命名卷 `gw-archive-data` 会持久化；若卷中已有**旧版代码生成的近满数据**（本次开发过程中
   `/tmp` 下的临时数据不在 Compose 卷内，不影响），点网页「重置近满名额」或调用
   `POST /api/demo/nearfull/reset` 即可把填充与名额恢复到设计值；`docker compose down -v`
   可彻底重建。
3. 容量规划对非 Linux 标准上限文件系统（如 minix 250）采用乐观提示，运行时 EMLINK 恢复路径
   仍保证正确（可能多走一次回滚/改试）；演示目标环境为 Docker 命名卷常见的 ext4/overlay。
4. 并发改配在**单进程 JobManager 线程**与**多进程/多容器**下都由内核 EMLINK + 每组独立回滚
   兜底；本报告的双线程测试覆盖进程内争用，跨容器争用未在无 Docker 的沙箱中实测。
