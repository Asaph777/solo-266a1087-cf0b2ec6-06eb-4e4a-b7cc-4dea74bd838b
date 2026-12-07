# 冷存录像热盘取回 API（Cold-to-Hot Retrieval）

事故排查场景：值班员把冷存（cold）中的录像临时取回到热盘（hot），供复核端下载。
本项目用 **FastAPI** 实现取回服务，附带本地冷存样例与「大小 + SHA-256 摘要」清单、
Docker Compose 启动方式和可运行的 API 示例，并对「到期时仍有下载」「共享空间不足」
「同一录像多人并发申请」三个关键事故场景做了自动化自测。

核心契约：

1. 申请时选择 `video_id` 和链接可下载时长 `ttl_seconds`；
2. 对冷存文件做**完整校验**（存在性、精确字节数、整文件 SHA-256）；
3. **同一录像在热盘只保留一份副本**：已校验且未开始删除的可用副本会被直接复用；
   冷存取回尚在进行时，并发申请**共用这一次取回**（一次校验、一次复制、一份配额），
   而不是各复制一份；
4. 校验通过后**每次申请各自签发一条下载链接并分别计时**；取回失败则向所有等待者
   返回同一错误，之后可重试（会发起新的取回）；
5. **链接在签发时刻开始计时**，有效期内可反复下载；到期或被主动释放后**立即拒绝
   该链接的新下载**（HTTP 410）；已经开始的下载可以读完，不会被到期切断；
6. 热盘副本在**所有链接失效且在途下载全部结束后**才删除，确认删除后才归还字节配额；
7. 并发取回共用一个字节上限，**按副本占额**：复制前按整文件预留，复制中的临时文件
   计入同一预留；
8. 新申请遇上同一录像的旧副本**已开始删除**：余量足够时立即另取一份，不足时等它
   删完再取（不返回 507）；等待期间其他录像的申请照常受理；
9. 空间不足或校验失败只清理本次请求的临时文件与预留，其他录像照常读取。

---

## 目录结构

```
.
├── app/                     # FastAPI 应用
│   ├── main.py              # 应用工厂、 lifespan（后台 reaper）、/healthz、异常处理
│   ├── api.py               # 路由：视频清单、取回申请、副本视图、状态、下载、释放、立即回收
│   ├── sessions.py          # 副本/链接双层生命周期、共享与等待、下载准入/计数、到期回收
│   ├── capacity.py          # 线程安全的共享字节配额台账（原子 reserve/release）
│   ├── manifest.py          # cold/manifest.json 模型、加载与完整校验
│   ├── storage.py            # 校验复制、原子改名、清理
│   ├── config.py            # 环境变量配置与目录安全校验
│   ├── schemas.py           # Pydantic 模型
│   └── errors.py             # 领域错误码 -> HTTP 状态
├── cold/                    # 本地冷存样例（已生成，随仓库提供）
│   ├── manifest.json        # 大小 + sha256 清单
│   └── videos/*.mp4         # 3 个确定性模拟录像（1 MiB / 4 MiB / 8 MiB）
├── scripts/make_samples.py  # 重新生成冷存样例与清单（确定性，可复现）
├── examples/
│   ├── api_example.py       # 纯标准库客户端：申请→两次下载校验→到期 410→回收
│   ├── shared_copy_example.py # 共享副本演示：两条链接只占一份热盘空间
│   ├── demo.sh              # curl + jq-free 脚本：慢下载跨到期 + 容量 507 + 共享副本
│   └── selfcheck.py         # 端到端验收：自建隔离冷存 + 真实 uvicorn，43 项断言
├── tests/                   # pytest 套件（20 个单元/集成用例 + 1 个 E2E 包装）
├── Dockerfile
├── docker-compose.yml
├── requirements.txt         # 运行时依赖（版本已锁定到验证过的组合）
└── requirements-dev.txt     # 测试依赖（httpx/pytest）
```

---

## 快速开始：Docker Compose

```bash
docker compose up --build
# 等待健康检查通过
docker compose ps
curl -s http://localhost:8000/healthz | python3 -m json.tool
```

Compose 配置：

- `./cold` 以**只读** bind mount 到容器 `/data/cold`（冷存 + 清单）；
- 命名卷 `cold-retrieval-hot-data` 挂载到 `/data/hot`（临时文件与热盘副本）；
- `HOT_CAPACITY_BYTES=12582912`（12 MiB 共享上限）。样例大小为 1 + 4 + 8 MiB，
  因此 8 + 4 恰好填满配额，第三个**不同录像**的并发取回会收到 **507**，便于演示
  共享上限；而**同一录像**的重复申请共享一份副本，始终只占一份配额；
- 服务自带 `HEALTHCHECK`，日志输出到容器 stdout。

运行可执行示例（在宿主机，无需安装额外 Python 包，仅用标准库）：

```bash
python3 examples/api_example.py                 # 默认 http://127.0.0.1:8000，TTL 12s
# 或自定义：
BASE_URL=http://127.0.0.1:8000 \
VIDEO_ID=cam-gate-03-20261206-1000 \
TTL_SECONDS=8 \
python3 examples/api_example.py
```

共享副本示例（**两条链接只占一份热盘空间**）：

```bash
python3 examples/shared_copy_example.py
# 输出节选：
#   link A: retrieval=f84c...  copy=0f96...  ttl=30s
#   link B: retrieval=42fd...  copy=0f96...  ttl=15s   <- 同一 copy_id
#   hot quota reserved = 1,048,576 B (one copy of 1,048,576 B, NOT 2,097,152 B)
#   ...
#   release link A -> A 立即 410，B 仍可下载，配额不变；release B -> 副本回收，配额归零
```

完整 curl 演示（慢下载跨 3 秒 TTL + 容量 507 + 共享副本三场景，约 35 秒）：

```bash
bash examples/demo.sh
# 目标地址可用 BASE_URL=http://host:port 覆盖
```

进入容器跑端到端自检（脚本会另起一个随机端口的隔离服务，不影响 8000）：

```bash
docker compose exec retrieval-api python examples/selfcheck.py
```

停止并保留热卷：`docker compose down`；连同热数据卷一起清除：`docker compose down -v`。

---

## 本地直接运行（无 Docker）

需要 Python 3.11+：

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt

# 冷存样例已随仓库提供；如需重新生成（内容确定性、摘要可复现）：
python3 scripts/make_samples.py

# 与 Compose 等价的环境变量（可选；不设则使用仓库内 cold/ 与 hot/、512 MiB 上限）
export COLD_DIR=$PWD/cold HOT_DIR=$PWD/hot HOT_CAPACITY_BYTES=12582912
uvicorn app.main:app --host 0.0.0.0 --port 8000
```

开发/测试：

```bash
pip install -r requirements-dev.txt
pytest -q                      # 单元/集成 + 会调用 examples/selfcheck.py 的 E2E
python3 examples/selfcheck.py  # 独立 E2E 验收（43 项断言，约 20 秒）
```

---

## 冷存样例与摘要清单

`cold/manifest.json` 是冷存的「大小、摘要清单」，每个录像条目包含：

| 字段 | 含义 |
| --- | --- |
| `video_id` | 申请时使用的唯一 ID |
| `path` / `filename` | 相对冷根目录的路径 / 文件名（路径逃逸会被拒绝） |
| `size_bytes` | 精确字节数 |
| `sha256` | 整文件 SHA-256 十六进制摘要 |
| `camera` / `location` / `recorded_at` / `duration_seconds` / `note` | 录像元数据 |

随仓库提供的样例（`scripts/make_samples.py` 以确定性 SHA-256 流生成，重复生成字节一致）：

| video_id | 大小 | sha256（前 24 位） |
| --- | ---: | --- |
| `cam-east-01-20261206-0800` | 1,048,576 (1 MiB) | `6b6214cf9685837ddbd07623` |
| `cam-west-02-20261206-0900` | 4,194,304 (4 MiB) | `4abde0dfca3ad21068f28dde` |
| `cam-gate-03-20261206-1000` | 8,388,608 (8 MiB) | `d195e5da782b7ba93b165da4` |

> 样例是带 `COLD-SAMPLE-VIDEO` 头的**确定性模拟字节**（扩展名 `.mp4`、按 `video/mp4`
> 下发），用于验证字节级取回链路；API 把冷存当作不可变字节源。接入真实录像时，替换
> `cold/videos/` 并重新生成/填写 `manifest.json` 即可（建议用
> `python3 scripts/make_samples.py` 的清单格式，或自行计算 `stat` 大小与 `sha256sum`）。

---

## API 参考

所有响应均为 JSON（下载接口除外）。交互式文档：服务启动后访问 `/docs`（OpenAPI）。

### `GET /healthz`

健康检查 + 容量台账：`capacity.{limit_bytes,reserved_bytes,available_bytes,reservation_count}`。

### `GET /api/videos` / `GET /api/videos/{video_id}`

列出 / 查询冷存清单（大小、摘要、元数据）。未知 ID 返回 `404 video_not_found`。

### `POST /api/retrievals` —— 申请取回

请求体：

```json
{ "video_id": "cam-gate-03-20261206-1000", "ttl_seconds": 60 }
```

- `ttl_seconds`：**下载链接可下载时长（秒）**，范围由 `TTL_MIN_SECONDS`（默认 1）
  与 `TTL_MAX_SECONDS`（默认 604800=7 天）约束；也接受别名
  `download_ttl_seconds` / `link_ttl_seconds`。
- **副本共享**：同一录像若已有「已校验且未开始删除」的可用副本，直接复用；
  若冷存取回尚在进行，本次申请共用这次取回（等待其完成）。两种情况下都不再
  占用新配额、不重复校验/复制。校验成功后**每条链接分别签发、各自计时**；
  取回失败时所有等待者收到同一错误（如 `422 checksum_mismatch`），之后可重试。
- 若同一录像的旧副本**已开始删除**：热盘余量足够时立即另取一份；不足时等待
  旧副本删除完成、配额归还后再取（等待期间其他录像的申请照常受理）。
- 成功返回 `201`，会话对象关键字段：

```json
{
  "retrieval_id": "9f3c...（32 位随机，即不可猜测的能力凭证）",
  "copy_id": "4eb0...（本条链接共享的热盘副本 ID）",
  "video_id": "cam-gate-03-20261206-1000",
  "filename": "cam-gate-03-20261206-1000.mp4",
  "size_bytes": 8388608,
  "sha256": "d195e5da...",
  "ttl_seconds": 60,
  "status": "ready",
  "copy_status": "ready",
  "links_on_copy": 2,
  "issued_at": "2026-12-06T20:21:39.287Z",
  "expires_at": "2026-12-06T20:22:39.287Z",
  "expires_in_seconds": 59.9,
  "expired": false,
  "active_downloads": 0,
  "download_count": 0,
  "download_url": "/api/retrievals/9f3c.../download",
  "download_url_absolute": "http://localhost:8000/api/retrievals/9f3c.../download"
}
```

计时从 `issued_at`（共享副本校验与发布完成、链接签发）开始；同一 `download_url`
在到期前可任意次重复使用。`copy_id` 相同即表示多条链接共用一份热盘副本；
`links_on_copy` 是该副本当前的链接数。

失败响应（统一 `{"error": code, "message": ..., "details": {...}}`）：

| HTTP | error code | 触发条件 |
| --- | --- | --- |
| 422 | `checksum_mismatch` | 冷存大小/摘要不符，或复制后流式摘要不符 |
| 422 | `invalid_ttl` / FastAPI 校验错误 | ttl 越界或参数非法 |
| 404 | `video_not_found` | 清单中无此录像 |
| 409 | `cold_file_missing` | 清单指向的冷文件不存在/非普通文件 |
| 507 | `insufficient_capacity` | 共享字节上限不足且无可共享/可等待的副本（details 含 cap/reserved/requested/available） |
| 500 | `manifest_invalid` / `internal_error` | 清单损坏等服务端问题 |

### `GET /api/retrievals` / `GET /api/retrievals/{id}`

列出全部链接 / 查询单条链接：状态（`copying|ready|deleting|deleted|failed`）、
所属副本 `copy_id` 与 `copy_status`、是否过期、剩余秒数、本链接的
`active_downloads`/`download_count` 与副本合计值、清理时间与释放字节数。

### `GET /api/copies` / `GET /api/copies/{copy_id}`

列出 / 查询**热盘副本**：状态（`copying|ready|deleting|deleted|failed`）、
`link_count`/`live_link_count`（链接总数 / 未失效链接数）、副本合计
`active_downloads`/`download_count`、复制进度、清理时间。一个副本被多少条
链接共享、占多少配额，在这里一目了然。

### `GET /api/retrievals/{id}/download` —— 下载热盘副本

- 仅在**该链接**未到期且副本可用时准入；响应带 `Content-Length`、
  `Content-Type: video/mp4`、`Content-Disposition`、`X-Content-SHA256`、
  `X-Copy-Id`（共享副本 ID）；
- 链接有效期内可反复下载；每次准入使本链接与副本的下载计数 +1，
  流结束（含客户端断连）后计数 -1；
- **到期或被释放后的新请求返回 `410 link_expired`**（副本已被回收的已签发链接
  同样返回 410；从未存在的 ID 才是 404）；同一副本上其他未到期链接不受影响；
- 在到期前已准入的流不受 TTL 影响，会把文件读完。

### `DELETE /api/retrievals/{id}`（或 `POST /api/retrievals/{id}/release`）

主动释放：令**该链接**立即到期并触发一次回收；副本在其他链接仍有效或仍有
下载进行时保留，待所有链接失效且在途下载结束后才删除。

### `POST /api/admin/reap`

立即执行一次到期回收，返回 `{deleted:[...], still_active:[...]}`（按副本报告，
含 `copy_id`）。后台 reaper 线程按 `REAP_INTERVAL_SECONDS`（默认 0.5s）周期执行，
此接口主要供运维与确定性自测使用。

---

## 关键实现与需求对照

**副本/链接双层模型。** `HotCopy` 是热盘上的一份物理副本（`copying → ready →
deleting → deleted`，或 `failed`），独占一份字节预留；`RetrievalSession` 是签发
给单次申请的下载**链接**，多条链接指向同一副本。`SessionManager` 用一把锁保护
两个注册表，所有状态迁移（挂接链接、签发、CAS 删除）都在锁内完成。

**共享与等待。** 申请到达时先在锁内查找同录像的可共享副本：`ready`（已校验、
未开始删除）直接挂接新链接并立即签发；`copying`（取回进行中）则挂接为等待者，
阻塞在副本的 `ready_event` 上——生产者线程完成「冷存完整校验 → 预留 → 复制 +
二次流式摘要 → 原子发布」后，在锁内**统一签发所有等待链接**（各自的 TTL 从此刻
起计时）并唤醒等待者。复制失败时副本置 `failed`，所有等待者收到同一错误码
（如 422），后续申请会发起全新取回（可重试）。等待不持锁，其他录像的申请
照常受理。冷存完整校验发生在「注册副本」之前，因此校验失败不会留下任何
副本/链接记录与文件。

**计时与到期。** 链接签发时写入 `expires_monotonic = monotonic() + ttl`（单调时钟，
不受墙钟回拨影响）。下载端点在返回响应前于管理器锁内完成「到期判断 + active
自增」（链接与副本各计一份），与 reaper 的「全部链接到期且副本 active=0 →
CAS 置 deleting」互斥，因此不存在「reaper 刚删除、下载才准入」的竞态；也不存在
「副本删除中、新链接挂上」的竞态（挂接前检查副本状态，删除是 CAS）。

**链接独立失效，副本最后才删。** 释放接口只把**该链接**的到期时间提前到现在；
reaper 仅当副本的**所有链接**到期（或被释放）且副本 `active_downloads == 0` 时
才 CAS 置 `deleting` 并删除。进行中的下载优先于清理：对「全部链接到期但仍有
下载」的副本只记录 `still_active`，绝不删除；流式生成器在 `finally` 中（用
`anyio.CancelScope(shield=True)` 包裹，防止客户端断连取消导致漏记账）关闭文件
并调用 `download_finished()`，后者立即触发一次回收；周期 reaper 作为兜底。删除用
`shutil.rmtree` 并确认目录消失后，才 `ledger.release(copy_id)` 归还配额、置
`deleted` 并放行等待中的新申请（`deleted_event` 在配额归还**之后**才置位，
等待者醒来一定能预留成功）。

**删除窗口中的新申请。** 同录像旧副本处于 `deleting` 时，新申请不可共享它：
先在锁内尝试为新副本预留整份字节——余量足够则立即另取一份（旧副本删它的，
新副本用它的）；不足则在该副本的 `deleted_event` 上等待（锁外），删除确认、
配额归还后重试预留。等待期间不持任何锁，其他录像的申请照常受理。

**共享字节上限与临时文件。** `CapacityLedger` 用一把锁保护
`{copy_id: 预留字节}`，`reserve` 的「求和 + 判定 + 插入」是原子的，并发申请不会
双双穿过上限。预留在创建临时文件**之前**按录像完整大小登记；预留一直持有到副本
删除，所以「复制中的 `.part` 临时文件」与最终热盘副本都在同一配额内，且**多条
链接只算一份**。测试 `tests/test_capacity.py::test_inflight_temp_file_counts_against_capacity`
用阻塞式慢复制证明：临时文件已存在但仅写入 4 KiB 时，4 MiB 预留已生效，且另一个
2 MiB 申请在 5 MiB 上限下被拒。

**失败隔离与清理。** 每个副本拥有独立目录 `hot/<copy_id>/`，临时文件为
`hot/<copy_id>/.<filename>.part`。复制/改名/IO 任一异常都会 `rmtree` 本副本目录
并释放本次预留，副本与等待链接标记 `failed`（保留错误信息供排查），不触碰其他
副本目录与冷存。容量不足在预留阶段即返回 507，不会创建任何文件。

**启动对账。** 会话与副本状态只在内存，进程重启后旧链接自然失效；启动时清空
`HOT_DIR` 中的孤儿缓存，使台账与磁盘一致。`Settings.validate()` 还会拒绝
`COLD_DIR` 与 `HOT_DIR` 相同或互为父子目录，防止启动清理误删冷存。

**并发模型。** 阻塞的校验/复制放在 FastAPI 同步端点（线程池）中执行，多个取回可
并行；等待共享副本的请求阻塞在 `threading.Event` 上（不占锁、不占连接以外的
资源）；下载流用异步生成器 + 线程池读文件，慢客户端通过 TCP/ASGI 背压自然限速，
不阻塞事件循环。

---

## 配置项（环境变量）

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `COLD_DIR` | `<repo>/cold` | 冷存根目录（含 `manifest.json` 与 `videos/`） |
| `COLD_MANIFEST` | `$COLD_DIR/manifest.json` | 清单路径 |
| `HOT_DIR` | `<repo>/hot` | 热盘工作目录（临时文件 + 已发布副本） |
| `HOT_CAPACITY_BYTES` | `536870912` (512 MiB) | 所有并发取回共享的字节上限 |
| `TTL_MIN_SECONDS` | `1` | 允许的最小链接时长 |
| `TTL_MAX_SECONDS` | `604800` (7 天) | 允许的最大链接时长 |
| `REAP_INTERVAL_SECONDS` | `0.5` | 后台回收扫描间隔 |
| `COPY_CHUNK_SIZE` | `1048576` | 冷→热复制/摘要块大小 |
| `DOWNLOAD_CHUNK_SIZE` | `262144` | 下载流式读取块大小 |
| `LOG_LEVEL` | `INFO` | 日志级别 |

---

## 自测与验收证据

本仓库在交付环境中实际执行过（Python 3.11，依赖按 `requirements.txt` 锁定版本安装）：

- `pytest -q`：**21 个测试全部通过**，覆盖健康检查、清单、申请、两次复用下载字节校验、
  TTL 别名/越界、未知录像、摘要失败清理、冷文件缺失、共享容量 507 与他路下载不受影响、
  预留原子性、复制中临时文件计入配额、后台 reaper 到期删除、到期 410 与活动下载保活、
  下载结束后删除并归还空间、`/admin/reap`，以及**共享副本专项**：
  同录像两次申请共享已校验副本（一次预留、`copy_id` 相同、两条链接各自计时）、
  并发申请共用进行中的取回（闸门阻塞复制，3 个请求 → 1 份副本 + 1 次冷校验 + 3 条链接）、
  取回失败广播给全部等待者且可重试、链接独立到期/释放而副本在最后一条链接失效后才删除、
  旧副本删除窗口中新申请「余量不足则等待删完、余量充足则另取一份」且等待期间他路照常受理，
  以及 E2E 脚本包装；
- `python3 examples/selfcheck.py`：**43/43 断言通过**。其中：
  - 篡改清单摘要 → `422 checksum_mismatch` 且热目录无残留；
  - 1 MiB 录像申请后同一链接下载两次，大小与 SHA-256 均与清单一致；
  - **共享副本**：同录像两次申请 → 两条链接同一 `copy_id`，`reserved_bytes` 恰为一份
    （`reservation_count == 1`），`/api/copies` 显示 1 副本 2 链接；两条链接下载字节均
    与清单一致；释放第一条 → 该链接立即 410、副本与第二条链接不受影响、配额不变；
    释放最后一条 → 副本删除、配额归零；
  - 12 MiB 上限下 3+6+3 MiB 占满：无可用副本的 8 MiB 录像 → `507`（details 正确），
    而同录像的再次申请**仍然共享成功**（不占新配额）；被拒期间 6 MiB 录像与共享链接
    均可完整下载；全部释放后配额归零且可重新申请；
  - 8 MiB 录像 TTL=2s：客户端读到首块后暂停 3 秒（跨到期），期间会话
    `expired=true, active_downloads=1`，`/admin/reap` 不删除、磁盘文件仍在，
    新下载得 `410`；随后慢下载读完且 SHA-256 正确；会话最终 `deleted`、目录消失、
    `reserved_bytes=0`；
  - **回收前后再申请**：TTL=1s 链接到期后立即重新申请同一录像 → 201（视时序复用未删
    副本、等待删除或另取新副本），始终只占一份配额，新链接下载正确，旧链接保持 410；
- `python3 examples/shared_copy_example.py`（对本地 uvicorn + 仓库真实冷样例）：
  两条链接同一 `copy_id`、配额恰为一份、各自下载校验 OK、释放第一条后另一条照常、
  释放最后一条后副本删除配额归零，退出码 0；
- `python3 examples/api_example.py`（同配置，TTL=4）：两次下载校验 OK → 到期下载
  `410 link_expired` → 轮询到 `deleted`、配额归零，退出码 0；
- `bash examples/demo.sh`（同配置本地服务）：三场景全部断言通过——慢下载的
  8,388,608 字节 SHA-256 与清单完全一致；容量场景 507 后 4 MiB 他路下载校验 OK；
  共享副本场景两条链接同一副本、配额 8,388,608（一份）、释放逐条生效；
- 并发实测：对同一 8 MiB 录像同时发出 3 个申请 → 3 条链接、1 份副本、
  `reserved_bytes=8388608`（`reservation_count=1`）、热盘仅 1 个副本目录，到期后全部回收；
- `docker compose config` 渲染成功（compose v2.40 插件），挂载与健康检查配置正确。

---

## 已实现 / 已验证 / 未完成项

**已实现**

- FastAPI 取回服务全套接口与 OpenAPI 文档；冷存清单模型、完整大小+SHA-256 校验；
- **副本/链接双层模型**：同一录像至多一份可用热盘副本；已校验副本直接复用，
  进行中的取回被并发申请共用（一次校验、一次复制、一份配额）；
- 每次申请独立签发 128-bit 随机下载链接、各自 TTL 计时；取回失败向所有等待者
  返回同一错误，之后可重试；
- 副本级临时文件 + 复制中二次摘要 + 原子发布；链接到期/释放立即拒绝新下载（410），
  进行中下载读完不中断，断连安全的 `finally` 记账；
- 副本在**所有链接失效且在途下载结束后**才删除，确认删除后归还配额；结束钩子 +
  周期 reaper 双机制；
- 删除窗口中的新申请：余量充足立即另取一份，不足则等待旧副本删完（锁外等待，
  其他录像照常受理）；
- 线程安全的并发共享字节台账（按副本整份预留，临时文件计入）、507 详情；
- 单请求失败的临时文件/预留清理与故障隔离；启动热缓存对账和冷/热目录防重叠；
- `GET /api/copies` 副本视图（链接数、合计下载数、清理状态）；
- Dockerfile（python:3.12-slim、锁定依赖、内置 HEALTHCHECK）与 `docker-compose.yml`
  （只读冷存挂载 + 热数据卷 + 健康检查）；
- 冷存样例与确定性生成器、纯标准库 API 示例（含**共享副本示例**）、curl 三场景演示、
  43 项 E2E 自检、pytest 套件。

**已验证**（在本交付沙箱内真实运行，命令与结果见上节）

- 21 个 pytest 用例全部通过；`selfcheck.py` 43/43；`shared_copy_example.py`、
  `api_example.py` 与 `demo.sh` 对真实 uvicorn + 仓库冷样例跑通，包括题目要求的
  「到期时仍有下载」「空间不足」「同一录像多人申请共享一份副本」「回收期间再次申请」
  场景的字节级/状态级断言；`docker compose config` 校验通过。

**未完成 / 环境限制与生产化建议**

- 本代理沙箱**没有 Docker 守护进程**（无 `docker`/`dockerd`、无 `/var/run/docker.sock`、
  非 root 且无 rootless 映射工具），因此未能在本机实际 `docker compose build/up`；
  镜像与 Compose 已按标准编写并通过配置渲染，应用行为是用**同一个 uvicorn 入口、
  同一套环境变量和锁定依赖版本**在本机 Python 3.11 上验证的。在装有 Docker 的环境执行
  `docker compose up --build` 即可复现；容器内还可直接
  `docker compose exec retrieval-api python examples/selfcheck.py` 复核。
- 等待共享副本/等待旧副本删除的请求会占用一个工作线程直至取回完成；取回耗时取决于
  冷存与热盘速度。生产环境可按需调大 ASGI 工作线程/进程数，或为等待增加超时与
  排队上限（当前与单请求模型一致：复制本身也是同步的）。
- 冷存样例是确定性模拟字节而非真实可播放 MP4（链路按字节校验，不影响取回逻辑验证）；
  接入真实录像只需替换冷文件与清单。
- 会话/副本/台账为**单进程内存态**：重启后旧链接失效并清空热缓存；当前 Compose 为单实例
  部署。多副本/高可用需要把链接、副本与配额放到共享存储/数据库，并对热盘做实际用量对账。
- 尚未实现 HTTP Range/断点续传、链接鉴权与审计落库；当前链接是不可猜测的 capability
  URL，生产部署建议前置值班网内的认证网关、HTTPS、访问审计，并按需增加 Range 支持、
  磁盘水位告警和冷存校验定时任务。
- Dockerfile 当前以 root 运行（slim 镜像默认）；如需加固可增加非特权用户并对
  `/data/hot` 授权（Compose 命名卷首次挂载会继承目录权限，需在镜像中 `chown`）。
