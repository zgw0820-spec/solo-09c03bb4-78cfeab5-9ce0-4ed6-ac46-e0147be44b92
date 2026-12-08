# 网关配置硬链接留档平台

每次网关配置上线前，把**已封版的源目录**留一份可独立读取的目录快照。备份卷放不下整树反复复制，
因此新快照通过硬链接复用旧快照中的 inode：

- 只处理**目录和普通文件**；符号链接 / socket / fifo / 设备文件跳过并在清单与网页中列出。
- 新快照的**硬链接分组与源目录严格一致**：源里同 inode 的路径在新快照里仍同 inode；
  源里不同的硬链接组不会因为复用而被合并。
- 对每种 **`(SHA-256(内容), 权限位)` 组合**，把源分组与旧快照中**不同的旧 inode 做 1:1 最大配对**：
  能复用多少个旧 inode 就复用多少个；**路径改名 / 移动不影响复用**。
- 旧快照只读使用：只对其 inode 增加新的硬链接入口，从不写入或改权限，
  旧快照的内容与权限保持原样（被复用 inode 的 `st_nlink` 会增加，这是硬链接复用的固有行为）。
- 先在 `staging/build-<id>/` 内构建、恢复权限并自检，最后同文件系统 `rename()` 原子发布；
  **任何写入/校验失败都清理暂存目录，不发布新快照**。

技术栈：FastAPI + 原生 JS 单页（无外部 CDN 依赖）+ Python 标准库归档引擎；Docker Compose 一键启动。

---

## 快速开始（Docker Compose，推荐）

```bash
docker compose up --build -d
# 首次启动会幂等创建演示样例（两个封版源 + 基线快照 + 拆分示例快照）
docker compose logs -f archive-web     # 看到 Uvicorn running 即可
```

打开 <http://localhost:8080> ：

1. 「① 生成新快照」中，源目录选择 **`gw-gateway-v2-split`**（已封版，含拆分硬链接场景），
   旧快照选择标签 **`baseline-v1`** 的基线快照；或直接点右侧
   **「一键运行拆分样例并生成快照」**。
2. 任务完成后下方「② 已发布快照」出现新卡片，点击卡片查看详情：
   - 顶部蓝色卡片即 **新增文件数据量（实际写入的内容字节）**；
   - 文件表展示每条路径的**实际 `st_ino`**、设备号、权限位、大小、SHA-256、硬链接分组与复用来源
     （可按「仅复用 / 仅新建 / 仅硬链接分组」和路径/inode/哈希过滤）；
   - 旧快照 ID 可点击跳转，对照两边 inode。
3. 勾选「故障注入」再生成一次，可看到任务失败、提示“未发布”，快照列表不增加、暂存目录无残留。

停止 / 清理：

```bash
docker compose down            # 停止，数据卷 gw-archive-data 保留
docker compose down -v         # 连同数据卷删除（下次启动重新生成样例）
```

> 所有数据在命名卷 `gw-archive-data` 挂载的 `/data` 下：
> `sources/`（封版源）、`snapshots/<id>/{snapshot.json,tree/}`（已发布快照）、
> `staging/`（暂存）、`registry/demo-preset.json`（样例预设）。
> 源、旧快照、暂存、新快照在同一卷 / 同一文件系统，保证 `link(2)` 不跨设备。

## 本地直接运行（无 Docker 时）

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -r requirements.txt
export ARCHIVE_DATA_ROOT=./.archive-data     # 不设时优先 /data，不可写则回退 ./.archive-data
python scripts/init_samples.py               # 生成样例（幂等）
uvicorn app.main:app --host 127.0.0.1 --port 8000
# 打开 http://127.0.0.1:8000
```

命令行同样可用：

```bash
python -m app.cli init-samples
python -m app.cli sources
python -m app.cli snapshots --format id
python -m app.cli archive --source gw-gateway-v2-split \
    --old <baseline-snapshot-id> --label my-split-run
bash scripts/demo_split.sh                   # 自动完成上面的拆分样例流程
```

## 内置样例：拆分硬链接后再留档

`scripts/init_samples.py`（容器启动时自动执行，幂等）生成：

| 目录 | 说明 |
| --- | --- |
| `sources/gw-gateway-v1/` | 封版 v1.0.0（`RELEASE.json` 中 `sealed:true`，目录置 0555）。含硬链接组 H1 `routes/ingress.yaml`↔`routes/ingress-alias.yaml`（0644）、H2 `secrets/token.yaml`↔`token-backup.yaml`（0600），另有网关主配置、上游、证书（私钥 0600）、`reload.sh`（0755）、手册和一个被跳过的符号链接。 |
| `snapshots/<S1>/` | 对 v1 的首次留档（无旧快照），标签 `baseline-v1`。 |
| `sources/gw-gateway-v2-split/` | 封版 v2.0.0-rc1：**H1 的两份相同内容被拆成两个独立 inode**（`routes/v2/ingress-main.yaml`、`routes/v2/ingress-copy.yaml`）且都改了路径；H2 仍为硬链接组但迁到 `secrets-v2/`；`gateway.yaml→config/`、`upstream→upstreams/`、`scripts→ops/`、手册改名；`svc-b.yaml` 内容变更；新增 `routes/v2/ratelimit.yaml`。 |
| `snapshots/<S2>/` | 用 S1 作旧快照对 v2 的预生成示例，标签 `split-demo-v2`，网页首屏自动展示。 |

该场景的**实测核对数字**（见 `scripts/e2e_check.py` 与测试）：

- 源 9 个目录、14 个普通文件路径、**13 个硬链接分组**、1 个被跳过符号链接；
- 新快照 13 个分组，与源分组一一对应、无合并；
- **9 个分组复用旧 inode，4 个分组新建 inode**；
- 内容总量 2813 B，复用 1797 B，**新增写入 1016 B**
  = v2 的 `RELEASE.json` 355 + 拆分后第二份 ingress 435 + 新限流 99 + 变更的 `svc-b.yaml` 127；
- 拆分的两份 ingress 中，`ingress-copy.yaml` 链接到 S1 的 H1 inode，
  `ingress-main.yaml` 得到全新 inode（同内容只多写一份）；
- 改路径的 `config/gateway.yaml`、`ops/reload.sh`、`upstreams/svc-a.yaml`、
  `docs/runbook-v2.md`、证书等均与 S1 同 inode；迁移后的 token 组两条路径同指 S1 的 H2 inode；
- S1 全部文件的 SHA-256、权限位、各路径 inode 在归档前后完全一致。

## HTTP API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查与数据根 |
| GET | `/api/demo/preset` | 拆分样例预设（源名 / 基线 ID / 示例快照 ID） |
| GET | `/api/sources` | 列出 `sources/` 下封版源及计数 |
| GET | `/api/snapshots` | 列出已发布快照摘要与统计 |
| GET | `/api/snapshots/{id}` | 快照清单 + 每条路径的**实时 stat inode/权限**与分组复用信息 |
| POST | `/api/archive` | 创建归档任务：`{source, old_snapshot?, label?, inject_failure?}` → `{job_id}` |
| GET | `/api/jobs/{id}` | 任务状态、进度、日志、结果或错误 |
| GET | `/api/jobs` | 最近任务 |

归档是后台线程任务，网页每 0.7s 轮询；任务结果持久化在快照清单中，服务重启不影响已发布快照。

## 目录结构

```
.
├── Dockerfile                     # python:3.12-slim + 依赖 + 启动初始化
├── docker-compose.yml             # 8080:8000，命名卷 gw-archive-data 挂 /data
├── requirements.txt
├── conftest.py                    # 测试默认数据根隔离
├── app/
│   ├── config.py                  # ARCHIVE_DATA_ROOT 与路径布局
│   ├── archive.py                 # 扫描 / 分组 / 匹配 / 硬链接构建 / 自检 / 原子发布
│   ├── store.py                   # 源与快照发现、清单、实时 inode 行、校验和
│   ├── jobs.py                    # 后台任务与进度
│   ├── samples.py                # 拆分硬链接演示样例生成
│   ├── cli.py                     # 命令行
│   ├── main.py                    # FastAPI 路由
│   └── web/index.html             # 留档页（内联 CSS/JS，无外部依赖）
├── scripts/
│   ├── init_samples.py            # 容器入口调用的样例初始化（幂等）
│   ├── e2e_check.py               # 对运行中服务的 28 项关键场景核对
│   ├── verify.sh                  # 一键核对：pytest + 样例 + uvicorn + E2E
│   └── demo_split.sh             # 命令行跑拆分样例
└── tests/test_archive.py          # 7 个测试：分组/复用/拆分/失败原子性/回退/API
```

## 验证

```bash
bash scripts/verify.sh
```

该脚本会：运行 `pytest tests/ -q`（7 个用例，含 FastAPI TestClient 全流程）→
在 `/tmp/gw-archive-verify` 初始化样例 → 用 uvicorn 起服务（127.0.0.1:18080）→
运行 `scripts/e2e_check.py`（28 项断言，覆盖上述全部关键场景与故障注入）。

单独运行测试：

```bash
pip install -r requirements.txt pytest httpx
PYTHONPATH=. pytest tests/ -q
```

## 关键设计与边界

- **为什么是 1:1 匹配而不是同键共用一个旧 inode？** 源的硬链接分组是严格的等价类。
  若把两个不同源分组（例如拆分后的两份独立文件）都链到同一个旧 inode，新快照里它们会被合并，
  分组结构就与源不一致。按键对「源分组 ↔ 旧 inode」做 1:1 最大配对，既保住分组等价类，
  又达到 `min(源组数, 旧 inode 数)` 的复用上界。
- **权限组合**：匹配键含 `st_mode & 0o7777`（含 setuid/setgid/sticky 位）；
  新 inode 先按源权限 `chmod` 再建硬链接，目录在填充期间用 0700、收尾时恢复源模式与 mtime。
  因此 0600 私钥与 0644 同内容文件不会错误复用。
- **原子发布**：构建目录 `staging/build-<id>/` 与 `snapshots/<id>/` 在同一数据卷；
  清单先写入构建目录，自检通过后一次 `rename` 到位。失败路径用 `force_rmtree` 清理
  （只读文件/目录先恢复写位）。
- **跨设备回退**：若硬链接返回 `EXDEV`（例如数据根被拆到不同文件系统），自动退化为复制写新 inode，
  清单中标记 `fallback:"cross-device-copy"`，分组仍保持一致。
- **不处理的类型**：符号链接（不跟随）、socket、FIFO、块/字符设备只记录到 `skipped`，
  不会在快照中创建。
- **独立性**：每个 `snapshots/<id>/tree/` 是完整目录树（清单在同级 `snapshot.json`），
  不依赖数据库或服务即可直接读取/恢复；复用旧 inode 只节省数据块，删除旧快照不会影响
  已发布快照中仍被引用的 inode（硬链接引用计数保证数据不丢）。
