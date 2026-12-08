# HLS 高码率晚到 · FastAPI 分发演练台

直播场景里，高码率分片有时比低码率分片晚到。本仓库用 **FastAPI + Docker Compose**
搭了一个可反复演练的 HLS 分发控制面：

- 一个**本地 HTTP 源站**（纯标准库实现，独立 Compose 服务），提供两档**按节目时间对齐**
  的 TS 样例（各 12 片、每片 2 s，同 index 的低/高片 PTS/PCR 完全一致），并带故障注入
  管理接口（指定高档分片**延迟**或**读取失败**）。
- 一个 **FastAPI 演练服务**：在 `/docs`（Swagger）里逐片推进低档清单；高档预取器提前
  取片；只有当高档**完整覆盖低档最近三片的时间窗**时，主清单 `master.m3u8` 才列入高档；
  高档缺片时从主清单**退出**（`high.m3u8` 返回 503），清故障**补齐**或继续推进**错过缺口**
  后自动**恢复**；`/api/state` 返回高档**实际取片次数** `high_fetch_count` 与**恢复时刻**
  `recovered_at` / `recovery`。
- **高档正文两级缓存（内存紧张也能发高档）**：留存的高档 TS 正文按字节合计受可配置内存上限
  `DRILL_HIGH_CACHE_MEMORY_BYTES` 约束，**并发预取共享同一额度**；超额度的正文（含**单片超过
  整额**）溢写到本地临时文件但仍缓存；**分片收齐并存妥后**才进入高档清单发布。重置清空本轮
  缓存，迟到的旧片连同临时文件一起丢弃。
- 附带无依赖可视化控制台 `/console`、56 项端到端验收 + 24 项缓存专项验收、引导式 curl 演练
  脚本和单元测试。

> 所有掉档/恢复结论都由真实 HTTP 取片 + 真实源站故障产生，不是模拟状态。

---

## 1. 演练模型（与题目逐条对应）

| 题目要求 | 本实现的确定语义 |
| --- | --- |
| 两档按节目时间对齐的 TS 样例 | 低/高各 12 片，统一时间网格 `segment i ↔ [2i, 2i+2)s`；生成的 TS 携带相同 PTS/PCR，清单用相同 `#EXT-X-PROGRAM-DATE-TIME` 与 `MEDIA-SEQUENCE` |
| 在 /docs 逐片推进低档清单 | `POST /api/low/advance {"count":1}` 每调用一次低档边沿 +1；低档始终成功，是整个演练的主时钟 |
| 可让指定高档分片延迟或读取失败 | `POST /api/faults` 把规则武装到**源站**：`kind:"delay"` 时源站真实 `sleep(delay_seconds)` 再响应；`kind:"error"` 时源站对该片真实返回 `HTTP 500`。支持 `segment` 或 `segment_time` 定位、单次/持续、删除/清空 |
| 低档照常推进 | 低档窗口与清单不受高档故障影响；低档分片由演练服务实时回源代理，始终可下载 |
| 高档可提前取片 | 高档预取线程持续把 `[0, edge+prefetch_ahead]` 内未就绪的高档片拉到边缘缓存（默认超前 2 片；重置后在 edge=0 就先取 0–2） |
| 只有完整覆盖低档最近三片的时间窗才列入主清单 | 当前窗口 `W=[max(0,edge-3), edge)`（不足 3 片时钳到 `[0,edge)`）。仅当 W 内**每一个**高档片都 `ready` 时 `phase=healthy`，`master.m3u8` 才含 `high.m3u8`；否则 `phase=dropped`，主清单只保留低档行并写 `# Drill: high variant EXITED ...` |
| 从同一份主清单打开两档清单，时间窗须一致，所列分片都能下载 | `low.m3u8` 与 `high.m3u8` 由同一 `edge`/同一时长/同一节目纪元渲染，`MEDIA-SEQUENCE`、分片序号、`EXTINF`、PDT 完全一致；片 URI 为相对路径，经 `/hls/segments/{rendition}/seg_NNN.ts` 下载，验收脚本逐片做字节比对 |
| 高档缺片时退出 | dropped 时主清单移除 `#EXT-X-STREAM-INF ... high`；`GET /hls/high.m3u8` 返回 **503 + JSON 详情**（窗口/缺片/提示） |
| 补齐或错过缺口后可以恢复 | ① **补齐 `gap_filled`**：删除故障/清空/手动重试后，缺片被真实重取成功，窗口重新完整；② **错过缺口 `gap_aged_out`**：故障持续时继续推进，当缺片序号滑出最近三片窗口（如缺 7，edge=11 时窗口为 `[8,11)`），其余三片齐备即自动恢复 |
| 返回高档实际取片次数和恢复时刻 | `GET /api/state` 顶层与 `counters` 内均有 `high_fetch_count`（高档摄入路径对源站的**真实 GET 尝试次数**，含重试与失败）；`recovered_at`（UTC ISO8601）与 `recovery={recovered_at,recovery_step,reason,filled_index,drop_duration_s,...}`；`/api/events` 保留完整事件流 |

计数口径说明：`high_fetch_count` 在每次高档预取 GET 发出前 +1，因此一次失败后的重试、
注入故障导致的多次 500 都会计入“实际取片次数”；另有 `high_fetch_success/failure`、
`high_distinct_segments_ready`、`low_proxy_requests`（HLS 客户端下载低档片触发的回源次数）、
`high_client_serves`（从边缘缓存发给 HLS 客户端的高档片次数）可区分。

---

## 2. 仓库结构

```
/workspace
├── docker-compose.yml          # 两个服务：origin(源站) + drill(FastAPI)
├── Dockerfile                  # drill 镜像：python:3.12-slim + requirements
├── requirements.txt            # fastapi==0.115.6 / uvicorn[standard]==0.34.0
├── .dockerignore / .gitignore
├── app/
│   ├── main.py                 # FastAPI 路由：/docs、/console、/api/*、/hls/*
│   ├── schemas.py              # Pydantic 请求模型（带 /docs 示例）
│   ├── engine.py               # 演练状态机 + 高档预取器 + 掉档/恢复计时（纯 stdlib）
│   ├── cache.py                # 高档正文两级缓存：内存上限 + 本地临时文件溢盘（纯 stdlib）
│   ├── playlists.py            # master / variant m3u8 渲染与小解析器
│   ├── media.py                # 时间网格、档位参数、窗口数学（无第三方依赖）
│   ├── console.html            # 无依赖可视化控制台（vanilla JS，含缓存占用卡）
│   └── static/swagger/         # 内置 Swagger UI 5.36 资源（/docs 离线可用）
├── origin/
│   ├── origin_server.py        # stdlib HTTP 源站 + /admin/faults 故障注入
│   └── Dockerfile              # origin 镜像（只拷脚本与 media）
├── media/                      # 已生成并提交的 TS 样例（12 对，约 8.6 MiB）
│   ├── manifest.json
│   ├── low/seg_000..011.ts    # 149,836 B/片（≈600 kbps）
│   └── high/seg_000..011.ts    # 599,908 B/片（≈2.4 Mbps）
├── tools/
│   ├── generate_media.py       # 纯 stdlib MPEG-TS 复用器（PAT/PMT+CRC、PCR/PTS）
│   ├── http_scenario.py        # 56 项 HTTP 端到端验收（对任意运行栈）
│   ├── cache_scenario.py       # 24 项两级缓存专项验收（溢盘/写失败/重置/迟到丢弃）
│   ├── verify_local.py         # 无 Docker 时拉起真实 origin+uvicorn 并跑 56 项验收
│   └── verify_local_cache.py   # 同上，用小内存额度拉起栈并跑缓存专项验收
├── scripts/
│   ├── drill_demo.sh           # 引导式 curl 演练（与 /docs 的 Try-it-out 等价）
│   ├── cache_demo.sh           # 小额度缓存引导演练（推进/查清单/下载/写失败/重置）
│   └── verify_compose.sh       # docker compose up --build + 56 项 + 24 项验收
├── tests/test_playlists.py     # 窗口/清单一致性单元测试（5 项）
├── tests/test_cache.py         # HighCache 两级缓存单元测试（10 项）
└── docs/verification/          # 本次实测证据（报告、日志、compose 渲染结果）
```

---

## 3. 用 Docker Compose 启动（推荐交付方式）

前置：Docker Engine + Docker Compose v2（本仓库已用真实 Compose CLI 做过
`docker compose config` 校验，见 `docs/verification/compose-config.rendered.yml`）。

```bash
cd /workspace
docker compose up --build
```

启动后：

| 入口 | 地址 | 说明 |
| --- | --- | --- |
| Swagger 文档（题目指定） | http://localhost:8000/docs | 所有控制接口可直接 “Try it out”；Swagger 静态资源已内置在镜像中，离线可用 |
| 可视化控制台（离线可用） | http://localhost:8000/console | 按钮推进/注入/清除，实时状态、清单预览、事件流 |
| OpenAPI 描述 | http://localhost:8000/openapi.json | 离线/脚本可用 |
| 主清单 | http://localhost:8000/hls/master.m3u8 | 两档唯一入口 |
| 低档清单 | http://localhost:8000/hls/low.m3u8 | 始终 200 |
| 高档清单 | http://localhost:8000/hls/high.m3u8 | 健康 200；缺片退出时 503 |
| 源站（直连检查） | http://localhost:8081/ | `/healthz`、`/admin/stats`、`/low|high/seg_NNN.ts` |

端口可在 `docker-compose.yml` 改；两个服务都带 healthcheck，drill 等待 origin
`service_healthy` 后启动。停止：`docker compose down`（媒体是宿主机只读 bind mount
`./media`，`down` 不会删除样例；重新生成样例后重启即可，无需重建镜像）。

一键自动化实测（会构建、起栈、跑 56 项验收并打印 compose 日志）：

```bash
bash scripts/verify_compose.sh            # 验收后保留栈，便于打开 /docs
bash scripts/verify_compose.sh --down-after
```

---

## 4. 在 /docs 逐片演练（三个标准剧本）

打开 http://localhost:8000/docs ，按下面顺序操作即可；每条 curl 与 Swagger 的
“Try it out”发出的请求完全一致（也可直接运行 `bash scripts/drill_demo.sh` 看全流程）。

### 剧本 A：指定高档片读取失败 → 掉档 → 删故障补齐恢复

```bash
B=http://localhost:8000
curl -X POST $B/api/reset -H 'Content-Type: application/json' -d '{}'

# 先逐片推进 3 次，建立第一个“最近三片”窗口 [0,3)
for i in 1 2 3; do
  curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}' \
    | python3 -c 'import json,sys;s=json.load(sys.stdin);print(s["edge"],s["phase"],s["window"]["indices"])'
done
# 3 healthy [0,1,2]

# 让高档 seg_004 在源站读取失败（持续 500）
curl -X POST $B/api/faults -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":4,"kind":"error"}'

# 推进到 edge=5：窗口变成 [2,5)=片 2,3,4，seg4 缺 → 高档退出
curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}'  # edge 4，窗口[1,4)不含4
curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}'  # edge 5，掉档
curl -s $B/hls/master.m3u8        # 只有 low.m3u8 + “high variant EXITED (missing=[4])”
curl -i $B/hls/high.m3u8          # HTTP/1.1 503，detail.missing=[4]

# 补齐：删除该故障规则（引擎会立即把 seg4 重新排队取片）
FID=$(curl -s $B/api/faults | python3 -c 'import json,sys;print(next(f["id"] for f in json.load(sys.stdin)["faults"] if f["segment"]==4))')
curl -X DELETE $B/api/faults/$FID
curl -s $B/api/state | python3 -m json.tool   # phase=healthy, recovery.reason=gap_filled,
                                              # recovery_step=5, recovered_at=...
```

### 剧本 B：故障一直不清除 → 推进错过缺口 → 自动恢复

```bash
curl -X POST $B/api/faults -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":7,"kind":"error"}'
# 从 edge=5 继续：6→7（窗口[4,7)不含7，仍健康）→8（窗口[5,8)含7，掉档）
#   9（[6,9)）、10（[7,10)）持续掉档；到 11 时窗口 [8,11)，7 已滑出 → 自动恢复
for e in 6 7 8 9 10 11; do curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null; done
curl -s $B/api/state | python3 -c 'import json,sys;s=json.load(sys.stdin);print(s["phase"],s["recovery"])'
# healthy {'reason':'gap_aged_out','recovery_step':11,'window':[8,11], ...}
```

### 剧本 C：延迟（晚到）→ 掉档 → 分片到达后自动补齐

```bash
curl -X POST $B/api/reset -H 'Content-Type: application/json' -d '{}'
# 一次性延迟 3 秒作用于 high seg4；随后立刻连推 5 次到 edge=5
curl -X POST $B/api/faults -H 'Content-Type: application/json' \
  -d '{"rendition":"high","segment":4,"kind":"delay","delay_seconds":3,"once":true}'
for _ in 1 2 3 4 5; do curl -X POST $B/api/low/advance -H 'Content-Type: application/json' -d '{"count":1}' >/dev/null; done
# 此刻 seg4 仍在源站延迟响应中，窗口 [2,5) 不完整 → dropped
# 约 3 秒后响应到达、入库 → gap_filled 恢复；事件里 high_fetch_ok.elapsed_ms ≈ 3000
curl -s $B/api/events?limit=50 | python3 -m json.tool
```

### 读取题目要的两个返回值

```bash
curl -s $B/api/state | python3 -c '
import json,sys; s=json.load(sys.stdin)
print("high_fetch_count =", s["high_fetch_count"])   # 高档实际取片次数（真实 GET 尝试）
print("recovered_at     =", s["recovered_at"])       # 最近一次恢复时刻（UTC）
print("recovery         =", json.dumps(s["recovery"], ensure_ascii=False))'
```

`/console` 页面顶部的“关键结果”卡片直接展示这两个值与恢复方式/步骤，并用标签列出
每个高档片 `ready/pending/fetching/failed` 状态；事件流高亮掉档与恢复行。

---

## 5. HTTP 接口一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| GET | `/` | 重定向到 `/docs` |
| GET | `/docs` | FastAPI Swagger UI（题目指定操作台） |
| GET | `/console` | 自带的无依赖控制控制台 |
| GET | `/healthz` | 健康检查（compose healthcheck 使用） |
| POST | `/api/low/advance` | 推进低档清单，body `{"count":1}`（1–12） |
| POST | `/api/faults` | 武装源站故障（201），body 见 `FaultIn`（segment/segment_time、kind、delay_seconds、once、note） |
| GET | `/api/faults` | 列出当前活动故障（与源站同步，单次延迟命中后自动消失） |
| DELETE | `/api/faults/{fid}` | 删除故障并立即重取该片 |
| POST | `/api/faults/clear` | 清空源站全部故障与计数，重排所有未就绪高档片 |
| POST | `/api/high/retry` | 手动重取，body `{"segment":4}` 或 `{}`（全部缺片） |
| POST | `/api/cache/write-fault` | 注入本地临时文件写盘失败 `{"count":N}`（N=0 解除），验证写盘失败重试 |
| GET | `/api/cache/write-fault` | 查看剩余强制写失败次数与累计写失败计数 |
| POST | `/api/reset` | 重置整场演练（边沿、两级缓存与临时文件、计数、掉档/恢复、故障、事件） |
| GET | `/api/state` | 完整状态：窗口、相位、取片计数、各片状态、**两级缓存占用与临时文件读写字节（`cache` 段）**、故障、掉档与恢复 |
| GET | `/api/events?limit=` | 事件流（推进/取片开始/成功/重试/终败/掉档/恢复/故障） |
| GET | `/api/origin/stats` | 源站视角的每片请求/延迟/错误计数 |
| GET | `/hls/master.m3u8` | 主清单（健康含两档；dropped 仅低档 + 退出注释） |
| GET | `/hls/low.m3u8` | 低档媒体清单（当前最近三片窗口） |
| GET | `/hls/high.m3u8` | 高档媒体清单（健康 200；dropped 503 JSON；idle 空清单） |
| GET | `/hls/segments/{rendition}/seg_{index}.ts` | 分片下载：low 实时回源代理；high 取预取缓存 |

源站自身管理接口（compose 网络内，也映射到宿主 8081）：
`POST /admin/faults`、`GET /admin/faults`、`DELETE /admin/faults/{id}`、
`POST /admin/faults/clear`、`GET /admin/stats`、`GET /healthz`。

---

## 6. 实现要点

### 6.1 两个进程、一条真实取片链路

```
浏览器 / 验收脚本
   │  /docs、/console、/api/*、/hls/*.m3u8、/hls/segments/*
   ▼
drill 服务（FastAPI + uvicorn，app/main.py，端口 8000）
   ├─ 控制面：Drill 状态机（app/engine.py，纯 stdlib，可脱离 FastAPI 测试）
   ├─ 高档预取线程 + 4 worker 池 ──真实 HTTP GET──▶ origin 服务（origin/origin_server.py，:8081）
   │                                              ├─ /low|high/seg_NNN.ts（真实 TS 字节）
   │                                              └─ /admin/faults（delay sleep / error 500）
   ├─ 低档片下载：端点内实时 urllib 回源代理（计数 low_proxy_requests）
   └─ 高档片下载：只从预取缓存 store 发字节（列入清单的片必为 ready）
```

故障放在**源站**而不是演练服务内部模拟，因此“延迟”是真实的响应等待、“读取失败”是
真实的 HTTP 500/传输错误，`high_fetch_count` 统计的是真实发出的源站请求。

### 6.2 状态机与恢复时刻

`Drill.evaluate(trigger, filled_index)` 在每次推进、每次取片完成、每次故障变更后运行：

- `edge` 是低档已推进片数（0–12）；窗口 `[max(0,edge-3), edge)`。
- 窗口内高档片全部 `ready → healthy`；否则 `dropped`，并记录 `dropped_at`、
  `_drop_epoch`、当时缺片集合。
- `dropped → healthy` 时写 `recovery`：
  - 由取片完成触发（或故障清除后的重取成功）→ `reason="gap_filled"`，记录
    `filled_index`；
  - 由推进触发且掉档时的缺片序号已全部 `< window.start` → `reason="gap_aged_out"`。
- 恢复时刻同时给 ISO 字符串、epoch、恢复时的 `recovery_step`（低档边沿）和本次掉档
  持续秒数 `drop_duration_s`。开始新一轮掉档会清空上一段 `recovery`，事件流永久留痕。

控制动作（推进/武装/删除/清空/重试/重置）后会**立即 `_schedule()`**，不等 100 ms 轮询
节拍，保证 /docs 快速连点时预取及时展开；轮询线程只负责重试退避与兜底调度。

### 6.3 清单一致性

`app/playlists.py` 用同一个 `edge` 渲染两档清单：相同 `#EXT-X-TARGETDURATION:2`、
相同 `#EXT-X-MEDIA-SEQUENCE=窗口起点`、相同
`#EXT-X-PROGRAM-DATE-TIME`（节目纪元 `2026-12-07T00:00:00Z + start*2s`）、
相同三片序号与 `#EXTINF:2.000`。片 URI 用相对路径 `segments/{rendition}/seg_NNN.ts`，
相对 `/hls/low.m3u8` 解析到 `/hls/segments/...`，所以只暴露 8000 端口即可完整播放/下载。
主清单里两档的 `BANDWIDTH/RESOLUTION/NAME` 仅为演练标注。

### 6.4 TS 样例

`tools/generate_media.py` 只用标准库生成 188 字节定长 MPEG-TS：

- 每片含 PID 0 的 PAT（节目号 1 → PMT PID `0x1000`）、PID `0x1000` 的 PMT
  （H.264 stream type `0x1B` → 媒体 PID `0x0100`），PSI 带**正确的 MPEG-2 CRC32**；
- 媒体包带连续性计数器、首包 PUSI + PES 头与 PTS，首媒体包含 PCR adaptation field；
- 同 index 的 low/high 使用相同 PTS/PCR（`i*2*90000`），实现节目时间对齐；
- PES 负载写入确定性 magic 记录 `HLSDRILL/1 + 档位 + index + 总长 + PTS` 与确定性
  填充，验收脚本据此做跨服务字节比对。

已执行生成并提交全部 24 个 TS + `media/manifest.json`；可用
`python3 tools/generate_media.py --out media` 重新生成（幂等）。

### 6.5 高档正文两级缓存（内存上限 + 本地临时文件）

`app/cache.py` 的 `HighCache` 是高档 TS 正文的唯一存放处，`app/engine.py` 的预取器只通过它
落盘/取片。确定语义如下：

| 题目要求 | 实现语义 |
| --- | --- |
| 高档缓存可配置内存上限，按留存 TS 正文字节合计 | `DRILL_HIGH_CACHE_MEMORY_BYTES`（默认 700000 B）。`memory_body_bytes` 只统计**已提交**的内存正文；`memory_used_bytes = 内存正文 + 在途预取预留`，始终不超过上限 |
| 并发预取也受上限约束 | `_schedule()` 先认领所有到期片，再按各片已知大小估算，把当前空闲额度**公平切分**预留（`reserve_memory`）。拿不到预留的取片仍会执行，但直接落临时文件，不占 RAM |
| 正文可放内存或本地临时文件 | `put()` 提交时按**当前**额度决定层级：放得下进内存（`bytes`），放不下溢写到 `DRILL_SPOOL_DIR` 下的 `tempfile.mkstemp` 临时文件（权限 600、`fsync`） |
| 单片超过额度也要能缓存 | 单片 `size > memory_limit` 时 `fits=False`，直接写临时文件，绝不拒收；专项验收用 100 B 上限证明每片都能缓存 |
| 分片收齐并存妥后才用于高档清单发布 | 取片成功后先 `cache.put()` 落内存/磁盘成功，才把 `SegmentState` 置 `ready`；`evaluate()` 仅在窗口内全部 `ready` 时 `healthy` 并发布高档。落盘失败则该片不 `ready`，清单不列入 |
| 写盘失败按原取片规则重试，其他就绪片照常下载 | `CacheWriteError` 走与 HTTP 失败相同的退避（`0.25*2^(n-1)`，上限 2 s）与 `max_attempts`；失败只影响该片，worker 池上其他片独立完成。`POST /api/cache/write-fault {"count":N}` 可确定性注入 N 次写失败 |
| 本轮就绪片沿用原地址，直接读缓存下载 | `/hls/segments/high/seg_NNN.ts` 不回源：内存片直接返回 `bytes`，磁盘片读对应临时文件；下载 URI 在重试/分层变化时保持不变 |
| 重置清掉本轮缓存，迟到旧片连同临时文件丢弃 | `reset()` 令 `generation+1` 并 `cache.reset()`：释放全部内存正文、`unlink` 全部临时文件、清零本轮 I/O 计数与写故障注入。在途 GET 回来时 `put()` 发现世代不符抛 `StaleGeneration`，旧片正文（含临时文件）被丢弃，事件记 `high_fetch_stale`，该片在新一轮保持 `pending` |
| 状态接口显示内存/磁盘正文占用与临时文件实际读写字节 | `/api/state` 的 `cache` 段：`memory_body_bytes`、`memory_reserved_inflight_bytes`、`disk_body_bytes`、`memory/disk_entry_count`、`temp_file_write_bytes`、`temp_file_read_bytes`、`temp_files_created`、`spill_to_disk_count`、每片 `tier` 与 `disk_path` 等 |

计数口径：`temp_file_write_bytes` 在 `os.write` 循环累计真实写入字节（含 `fsync`）；
`temp_file_read_bytes` 仅在 HLS 客户端下载磁盘片、`open().read()` 成功后累计，内存片读取
不计磁盘字节。两者都在 `reset()` 时随轮次归零。

故障注入钩子 `POST /api/cache/write-fault` 是**本地**写失败（不经过源站），用于在没有 root、
无法破坏挂载点的环境里稳定复现“写盘失败→重试”；传 `{"count":0}` 解除，`reset()` 也会解除。
生产路径默认 `forced_write_failures=0`，行为与不注入完全一致。

---

## 7. 验证结果（交付前实测）

### 7.1 验证环境与方式（如实说明）

本工作目录所在的**构建沙箱没有 Docker 守护进程/CLI、没有 root/sudo、也没有
newuidmap**，且默认 PyPI / Docker Hub / debian 镜像域名在该沙箱网络下被重置
（TLS error / fake-ip）。为完成“实测掉档和恢复”，我：

1. 经可达的阿里云 PyPI 镜像引导 pip，把 `requirements.txt` 中**同版本**依赖
   （`fastapi==0.115.6`、`uvicorn[standard]==0.34.0`，pydantic 解析为 2.14.4）
   安装到 `/tmp/pylibs`（仓库外，不污染交付物）；
2. 用与镜像 **完全相同的启动命令**直接拉起真实双进程：
   `python3 -I origin/origin_server.py` 与
   `PYTHONPATH=/tmp/pylibs:/workspace python3 -m uvicorn app.main:app --host … --port …`；
3. 运行 `tools/http_scenario.py` 对真实 HTTP 栈执行 56 项断言；另跑单元测试与
   `scripts/drill_demo.sh`；
4. 从阿里云 Docker CE 镜像站下载 `docker-ce-cli 29.9.3` 与
   `docker-compose-plugin v5.8.1` 的 deb 解包到 `/tmp`，用真实 Compose CLI 执行
   `docker compose config --quiet` 校验本仓库 `docker-compose.yml`（无 daemon，
   无法在此沙箱真正 `up --build`；该步由 `scripts/verify_compose.sh` 在有 Docker 的
   目标环境一键完成）。

### 7.2 自动化验收：56/56 通过，且多次复跑稳定

`tools/http_scenario.py` 覆盖：/healthz、/docs 含 Swagger 且**引用本地内置的
Swagger UI 资源（无 CDN 依赖）**、三个 vendored 静态资源可下载、/console、/openapi.json
路由；重置计数；edge=0 时高档提前预取 0–2 且 `high_fetch_count≥3`；三次 +1 推进到
edge=3 的窗口 `[0,3)`；主清单双档；两档清单窗口/序列号/PDT/时长一致；**6 个所列分片全部
200 且与源站样例逐字节相同**；错误注入 seg4 的掉档/主清单退出/high 503/低档仍可用；
删除故障后 `gap_filled`（step 5、`filled_index=4`、有恢复时刻、取片次数增加）；持续
错误 seg7 在 edge=8 掉档、edge=11 因缺口滑出窗口而 `gap_aged_out`（step 11）、seg7 始终
未成功；3 秒一次性延迟 seg4 造成真实在途等待（事件 `elapsed_ms≥2500`、seg4 仅 1 次尝试、
源站统计 delayed=1）后恢复；最终全量清单扫描所有分片可下载且字节一致；以及
`/api/high/retry`（含空 body）、`/api/faults/clear`、`/api/origin/stats`、`/api/events`
等辅助路由。

- 最终代码的干净复跑（`tools/verify_local.py --pylibs /tmp/pylibs2`，依赖与
  `requirements.txt` 锁定版本完全一致；全新进程、端口 18081/18000、轮询 0.05 s、重试
  上限 2）：**`SCENARIO RESULT: 56/56 checks passed`**，末尾延迟剧本
  `high_fetch_count=8 recovered_at=2026-12-07T08:34:32.635+00:00`，结束后进程清理无残留。
  机器可读报告：[`docs/verification/acceptance-report.json`](docs/verification/acceptance-report.json)；
  完整输出：[`docs/verification/acceptance-56-checks.log`](docs/verification/acceptance-56-checks.log)。
- 断言集在调试中从 47 项扩到 52 项（辅助路由）再到当前 56 项（内置 /docs 资源）；早期
  47 项版本曾连续多次全绿，并按 Compose 默认参数（轮询 0.1 s、重试上限 3、端口
  8000/8081）复跑通过。
- 调试期间曾出现一次“快速连点导致窗口内 prefetch 尚未完成”的时序性 FAIL——这正是
  规则要求的即时掉档行为；已通过“控制动作后立即调度 + 验收在健康断言前等待窗口就绪”
  消除测试竞态，之后连续复跑全部通过。

### 7.3 引导演练实测关键数字（最终代码，`scripts/drill_demo.sh` 退出码 0）

完整日志：[`docs/verification/drill-demo.log`](docs/verification/drill-demo.log)。

| 剧本 | 掉档时刻/窗口 | 恢复方式与时刻（UTC） | 关键计数 |
| --- | --- | --- | --- |
| A：seg4 持续 500，删故障补齐 | edge=5，窗口 `[2,5)`，master 移除 high，`high.m3u8=503` | `gap_filled` @ step 5，`2026-12-07T08:12:12.178+00:00` | 掉档检出时 `high_fetch_count=9`（含 seg4 重试），删除重取后 +1 |
| B：seg7 持续 500，不清除 | edge=8 窗口 `[5,8)` 掉档；edge 9/10 持续 | `gap_aged_out` @ step 11，窗口 `[8,11)`，`2026-12-07T08:12:12.542+00:00` | seg7 `attempts` 打满、状态 `failed`，从未 ready |
| C：seg4 一次性延迟 3.0 s | edge=5 时 seg4 在途，窗口 `[2,5)` 不完整 | `gap_filled` @ step 5 / filled=4，`2026-12-07T08:12:15.647+00:00`，**掉档持续 2.976 s** | seg4 仅 **1** 次尝试；该重置片段结束 `high_fetch_count=8`（0–7 各一次真实 GET），`high_fetch_success=8` |

单元测试：`python3 -m unittest discover -s tests -v` → **15 tests OK**
（窗口滑动/钳制、两档清单一致性、主清单准入、相对 URI 5 项；`HighCache` 内存/溢盘/
额度共享/写失败/重置/迟到丢弃 10 项）。

Compose 校验：`docker compose -f docker-compose.yml config --quiet` 通过（Docker CLI
29.9.3 + Compose v5.8.1，无 daemon 仅做渲染校验），渲染结果存档于
[`docs/verification/compose-config.rendered.yml`](docs/verification/compose-config.rendered.yml)
（两服务、健康检查、`depends_on: service_healthy`、端口 8000/8081、媒体只读挂载、
drill 的 `DRILL_HIGH_CACHE_MEMORY_BYTES=700000` 与 `tmpfs /tmp/hls-drill-spool` 均正确）。

### 7.4 两级缓存专项实测（本轮新增，24/24 通过，两种额度各跑一遍）

用 `tools/verify_local_cache.py` 以真实双进程启动并跑 `tools/cache_scenario.py`：

- **100 B 内存上限（`--memory-limit 100`，每片都溢盘）**：
  **24/24 passed**，报告 [`cache-acceptance-100B-24.json`](docs/verification/cache-acceptance-100B-24.json)。
  证明单片（599,908 B）远超额度时仍完整缓存到临时文件、高档清单照常发布、内存占用恒为 0。
- **700 KB 内存上限（compose 同款，内存/磁盘混合）**：
  **24/24 passed**，报告 [`cache-acceptance-700k-24.json`](docs/verification/cache-acceptance-700k-24.json)。
  预取 0–2 后稳定为 1 片内存 + 2 片磁盘，`memory_body_bytes=599908 ≤ 700000`、
  `temp_file_write_bytes=1199816=2×599908`。

覆盖的关键断言：状态接口含完整 `cache` 字段；内存占用（含在途预留）不超上限；溢盘片带
`tier=disk` 与临时文件路径；所列高档片（内存片+磁盘片）下载均与源站样例逐字节相同，且
`temp_file_read_bytes` 精确等于磁盘片下载字节合计；注入 1 次写盘失败后该片按原退避规则
重试成功（`attempts≥2` 后 `ready`）、`cache_write_failures` 计数增长、**其他就绪片全程可
下载**；`reset` 后本轮临时文件 I/O 计数归零、写故障注入被解除；5 s 在途片跨 reset 时产生
`high_fetch_stale` 事件、该片保持 `pending`、spool 目录无孤儿临时文件。

主验收在新缓存代码下复跑仍 **56/56 passed**（报告
[`cache-acceptance-main-56.json`](docs/verification/cache-acceptance-main-56.json)）；
引导演练 `bash scripts/cache_demo.sh` 退出码 0，日志
[`cache-demo.log`](docs/verification/cache-demo.log)。另用独立实例（`max_attempts=2`、
100 B 上限、武装 50 次写失败）实测到目标片 2 次尝试后进入 `failed`（终态），解除注入并重试
后恢复 `ready`、下载字节一致。

---

## 8. 待补项 / 已知限制

1. **TS 是“结构合法的分发样例”，不是真实编码的音视频流**：当前样例有正确 TS 容器/PSI/
   时间戳与确定性负载，但没有 H.264/AAC 编码载荷，未用 ffmpeg/ffplay 或 hls.js 做解码
   播放验证；本沙箱也无 ffmpeg 且无法访问其下载源。若要做真实播放器联调，可用 ffmpeg
   按同一命名与 2 s 网格生成（例如 `ffmpeg -f lavfi -i testsrc=size=1280x720:rate=25 -t 24 …`
   分两档码率切片），保持 `media/manifest.json` 的 index/时间约定即可，控制面无需改动。
2. **本沙箱未实际执行 `docker compose up --build`**（无 dockerd、无 root、无法拉取
   `python:3.12-slim`/PyPI 官方源）。已用相同 Python 版本依赖与相同启动命令完成等价的
   双进程实测，并用真实 Compose CLI 校验了编排文件；在有 Docker 且能访问镜像仓库/PyPI
   的目标环境请跑 `bash scripts/verify_compose.sh` 做最终确认（构建时 pip 默认走
   pypi.org，若目标网络受限可在 Dockerfile 加 `PIP_INDEX_URL` 镜像或配置 daemon 镜像）。
3. **`/docs` 的 Swagger UI 资源已内置（`app/static/swagger`，5.36.0），浏览器无需外网即可
   打开并 Try-it-out**；`/redoc` 仍使用 CDN 资源（非题目要求），另有完全内联的 `/console`
   与 `/openapi.json`、`scripts/` 下的 curl 可供无浏览器环境使用。
4. **故障管理接口无鉴权**，源站 8081 与 `/admin/*` 仅为本地演练设计；请勿把 8081 的
   admin 接口暴露到公网（compose 已将其映射到宿主，便于直连观察；不需要时可删除
   origin 的 `ports: "8081:8081"`，drill 走 compose 内网仍正常）。
5. 可继续增强：接入真实 HLS 客户端（hls.js/ffplay）做“清单可播放”断言；把
   `http_scenario.py`/`cache_scenario.py` 接成 CI（`verify_compose.sh` 已具备退出码）；
   增加第三档或可配置窗口长度/预取超前量；故障规则支持按时间自动过期与按命中率；把
   `high_fetch_count`、缓存内存/磁盘占用、掉档/恢复事件导出为 Prometheus 指标；为
   `HighCache` 增加按窗口滑动的容量淘汰（当前 12 片全量留存，靠 `reset` 清轮次）与
   临时文件后台清理策略。
6. 演练是**手动步进的逻辑时钟 + 真实 HTTP 传输/延迟**的混合模型：推进节奏由操作者在
   /docs 控制，延迟故障用源站真实 wall-clock sleep；因此剧本 C 的掉档能否被观察到取决于
   连点速度（脚本用 3 s 延迟保证稳定复现），这与“高码率晚到”的演练意图一致。
7. **写盘失败通过应用内确定性钩子注入**（`/api/cache/write-fault`，让下一次临时文件写入
   真实抛 `OSError` 子类并清理半成品文件），而不是真的破坏磁盘挂载点——沙箱无 root、无法
   制造只读磁盘；该钩子只影响本地写路径，重试/退避/终态逻辑与生产代码完全共用。

---

## 9. 不使用 Docker 的本地复现

```bash
pip install -r requirements.txt          # 或装到任意 PYTHONPATH 目录
export MEDIA_DIR=$PWD/media
python3 origin/origin_server.py &        # :8081（不设 MEDIA_DIR 时也会自动定位 ../media）
ORIGIN_BASE_URL=http://127.0.0.1:8081 \
DRILL_HIGH_CACHE_MEMORY_BYTES=700000 \
DRILL_SPOOL_DIR=/tmp/hls-drill-spool \
  python3 -m uvicorn app.main:app --host 0.0.0.0 --port 8000 &
python3 -m unittest discover -s tests -v # 单元测试（15 项，含 HighCache）
python3 tools/http_scenario.py           # 56 项端到端验收（默认打 localhost:8000/8081）
bash scripts/drill_demo.sh               # 引导式全剧本
bash scripts/cache_demo.sh               # 小额度缓存引导演练
# 或一条命令自动拉起两个进程并验收（自动使用 /tmp/pylibs，可用 --pylibs 指定）：
python3 tools/verify_local.py            # 56 项主验收
python3 tools/verify_local_cache.py --memory-limit 100      # 24 项缓存验收（全溢盘）
python3 tools/verify_local_cache.py --memory-limit 700000   # 24 项缓存验收（混合分层）
```

缓存相关环境变量（drill 服务）：

| 变量 | 默认 | 含义 |
| --- | --- | --- |
| `DRILL_HIGH_CACHE_MEMORY_BYTES` | `700000` | 高档留存 TS 正文的内存字节上限（含在途预取预留）；超额度正文溢盘 |
| `DRILL_SPOOL_DIR` | `/tmp/hls-drill-spool` | 溢盘临时文件目录；compose 用 64 MiB tmpfs 挂载，去掉该挂载则用容器可写层 |

## 10. 交付核对

- 本轮新增 `app/cache.py`（两级正文缓存）、`tests/test_cache.py`（10 项单测）、
  `tools/cache_scenario.py`（24 项缓存专项验收）、`tools/verify_local_cache.py`、
  `scripts/cache_demo.sh`；改动 `app/engine.py`、`app/main.py`、`app/schemas.py`、
  `app/console.html`、`Dockerfile`、`docker-compose.yml`、`scripts/verify_compose.sh`、
  `README.md`；证据见 `docs/verification/cache-*.json` 与 `cache-demo.log`。
  `verify_tmp/`、`__pycache__/`、`*.log` 已由 `.gitignore` 排除。
- 所有 Python 文件 `py_compile` 通过；FastAPI 应用在真实 fastapi 0.115.6 /
  uvicorn 0.34.0 / pydantic 2.14.4（即 `requirements.txt` 锁定版本）下导入成功、
  注册 23 条路由（新增 `/api/cache/write-fault` 的 GET/POST）；`docker compose config`
  校验通过；实测 **56/56 主验收 + 24/24 缓存验收（100 B 与 700 KB 两种额度）+ 15/15
  单元测试**全部通过，`drill_demo.sh`、`cache_demo.sh` 退出码均为 0。
