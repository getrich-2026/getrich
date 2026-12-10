# gr_api 后端导读

> - **读者**：首次阅读 GetRich 后端的开发者与代码审核者
> - **状态**：现行（以仓库代码为准）
> - **配套文档**：持仓诊断的请求字段、响应样例与发布条件见[持仓诊断 API 调用指南](diagnosis-api.md)

本文帮助你把网页上的用户操作，快速映射到 `packages/gr-api/src/gr_api/` 的目录、公共模块与核心请求链路。

---

## 1. 架构总览与运行模式

一个 HTTP 请求进入 `gr_api` 后，先按从外到内的顺序穿过中间件栈，再经路由与服务层完成计算或作业分发：

```mermaid
flowchart LR
    Client["前端 / 调用方"] --> M1["MetricsMiddleware (请求计数与耗时)"]
    M1 --> M2["SecurityHeadersMiddleware (安全响应头)"]
    M2 --> M3["CORSMiddleware (跨域)"]
    M3 --> M4["RequestIdMiddleware (绑定 X-Request-Id)"]
    M4 --> Router["routers/ (校验与鉴权)"]
    Router --> Service["services/ (业务编排)"]
    Service --> DiagCalc["diagnosis_calc/ (持仓诊断计算)"]
    Service --> PG[("PostgreSQL (主库与快照)")]
    Service --> Dispatch{"GETRICH_WORKER_BACKEND"}
    Dispatch -- "inproc (默认)" --> Jobs["jobs/ + gr-backtest"]
    Dispatch -- "celery" --> Redis[("Redis 队列")] --> Worker["worker/ 独立进程"] --> Jobs
```

> **中间件顺序提示**：Starlette 会将后注册的中间件放在最外层（见 [main.py](../../packages/gr-api/src/gr_api/main.py)）。未捕获异常由最外层 `ServerErrorMiddleware` 接管，因此 [response.py](../../packages/gr-api/src/gr_api/response.py) 会在 500 处理器中手动补齐 `X-Request-Id` 与安全响应头。

### 两种启动模式

`/v1` 在两种模式下都是 API 契约前缀，`/health` 和 `/metrics` 始终挂载（配置见 [config.py](../../packages/gr-api/src/gr_api/config.py) 与 [main.py](../../packages/gr-api/src/gr_api/main.py)）：

| 模式 | 配置条件 | 挂载的业务路由 | 后台监听器与队列 |
|---|---|---|---|
| **诊断模式** | `GETRICH_V1_DIAGNOSIS_ONLY=true` | `/v1/auth`、`/v1/user`、`/v1/diagnosis` | 不启动 `BacktestJobListener`，不初始化 Celery |
| **完整模式** | `GETRICH_V1_DIAGNOSIS_ONLY=false`（默认） | 以上全部 + 回测作业/运行/扫描/滚动验证、策略、选股、信号、订阅、支付、后台导入 | 启动 `BacktestJobListener`；按 `GETRICH_WORKER_BACKEND` 启用 `inproc` 或 `celery` |

---

## 2. 目录分工与公共模块

### 子目录（按对持仓诊断的直接关系排序）

| 目录 | 职责 | 推荐阅读入口 |
|---|---|---|
| `services/` | 编排业务流程：确定数据版本、读写 PostgreSQL、调用计算模块、落库并组装返回结果。 | [diagnosis.py](../../packages/gr-api/src/gr_api/services/diagnosis.py) · [diagnosis_presentation.py](../../packages/gr-api/src/gr_api/services/diagnosis_presentation.py) |
| `diagnosis_calc/` | 纯计算层：计算持仓构成、风险贡献、相关性、历史净值、Beta 与回撤，可用小样本独立验证。 | [model_risk.py](../../packages/gr-api/src/gr_api/diagnosis_calc/model_risk.py) · [replay_section.py](../../packages/gr-api/src/gr_api/diagnosis_calc/replay_section.py) |
| `routers/` | 接收 HTTP 请求、校验参数、注入鉴权与数据库依赖，再委托给 `services/`。 | [diagnosis.py](../../packages/gr-api/src/gr_api/routers/diagnosis.py) · [auth.py](../../packages/gr-api/src/gr_api/routers/auth.py) |
| `schemas/` | 定义前后端交换契约：输入结构、指标状态（`ok`/`degraded`/`unavailable`）及私有/分享报告字段边界。 | [diagnosis.py](../../packages/gr-api/src/gr_api/schemas/diagnosis.py) · [diagnosis_response.py](../../packages/gr-api/src/gr_api/schemas/diagnosis_response.py) |
| `jobs/` | 执行通用策略回测、参数扫描与滚动验证，管理领取、取消、重试、进度与落库；计算引擎在 `gr-backtest`。 | [runner.py](../../packages/gr-api/src/gr_api/jobs/runner.py) · [persistence.py](../../packages/gr-api/src/gr_api/jobs/persistence.py) · [ops.py](../../packages/gr-api/src/gr_api/jobs/ops.py) |
| `worker/` | Celery 模式下的独立进程：从 Redis 接收作业 ID，准备数据库连接和取消监听后交给 `jobs/`。 | [cli.py](../../packages/gr-api/src/gr_api/worker/cli.py) · [tasks.py](../../packages/gr-api/src/gr_api/worker/tasks.py) |

### 根目录公共模块

| 关注点 | 模块文件 | 核心作用 |
|---|---|---|
| 启动与配置 | [main.py](../../packages/gr-api/src/gr_api/main.py) · [config.py](../../packages/gr-api/src/gr_api/config.py) | 创建 FastAPI 应用、管理 PostgreSQL 连接池与生命周期；组装数据库、JWT、CORS 与功能开关配置。 |
| 鉴权与依赖 | [deps.py](../../packages/gr-api/src/gr_api/deps.py) · [auth.py](../../packages/gr-api/src/gr_api/auth.py) | `deps.py` 提供数据库连接、当前用户、权限检查与 `request_id` 依赖；根目录 `auth.py` 负责 JWT 签发与校验（登录/注册/续期接口在 `routers/auth.py`）。 |
| 响应、异常与分页 | [response.py](../../packages/gr-api/src/gr_api/response.py) · [errors.py](../../packages/gr-api/src/gr_api/errors.py) · [pagination.py](../../packages/gr-api/src/gr_api/pagination.py) | 统一成功信封 `{code, message, data, timestamp, request_id}`、业务异常与分页。**注意**：诊断路由通过 `DiagnosisRoute` 返回专属错误体 `{request_id, error}`，支持按 JSON Pointer 定位出错字段。 |
| 中间件与指标 | [middleware.py](../../packages/gr-api/src/gr_api/middleware.py) · [logging_middleware.py](../../packages/gr-api/src/gr_api/logging_middleware.py) · [metrics_middleware.py](../../packages/gr-api/src/gr_api/metrics_middleware.py) · [metrics.py](../../packages/gr-api/src/gr_api/metrics.py) | 分别负责安全响应头、`X-Request-Id` 与日志上下文绑定、请求计数/耗时采集及 `/metrics` 文本输出。 |
| 命令行入口 | [picks_cli.py](../../packages/gr-api/src/gr_api/picks_cli.py) · [replay_cli.py](../../packages/gr-api/src/gr_api/replay_cli.py) | `gr-picks` 用于导入选股标的池；`python -m gr_api.replay_cli` 用于只读验证组合历史回放。 |

---

## 3. 两条核心业务链路

### 场景一：持仓诊断（同步计算）

**典型问题**：假设你持有平安银行 60%、招商银行 40%，想看集中度、风险贡献、历史净值与最大回撤，并与「50% / 50%」备选方案在同一数据版本下对比。

这里的历史回放采用**买入持有**口径：按给定权重建仓，之后权重随价格涨跌自然漂移（见 [replay.py](../../packages/gr-api/src/gr_api/diagnosis_calc/replay.py)）。

```mermaid
sequenceDiagram
    participant Web as 前端页面
    participant Router as routers/diagnosis.py
    participant Service as services/diagnosis.py
    participant Calc as diagnosis_calc/
    participant DB as PostgreSQL

    Web->>Router: POST /v1/diagnosis/snapshots (含 Idempotency-Key)
    Router->>Router: 鉴权 + SnapshotRequest 校验
    Note over Router,DB: 启用数据发布时通过 consistent_read 固定一致视图
    Router->>Service: create_snapshot()
    Service->>DB: 查询数据版本、口径与行情/风险数据
    Service->>Calc: 计算构成、风险与历史回放
    Service->>DB: 保存快照与计算结果
    Router-->>Web: 201 新建 / 200 同键同体幂等重放 (返回 snapshot_id)

    par 读取同一次计算的不同视图
        Web->>Router: GET /snapshots/{id}/result (结构化指标)
        Web->>Router: GET /snapshots/{id}/report (渲染报告区块)
        Web->>Router: GET /snapshots/{id}/data-quality (降级与披露)
    end
```

- **代码入口**：[前端页面](../../apps/web/src/pages/PortfolioDiagnosisPage.tsx) · [诊断路由](../../packages/gr-api/src/gr_api/routers/diagnosis.py) · [一致性读取](../../packages/gr-api/src/gr_api/services/diagnosis_publication.py) · [诊断服务](../../packages/gr-api/src/gr_api/services/diagnosis.py)
- **关于 `/stream`**：诊断另提供 `GET /v1/diagnosis/snapshots/{id}/stream` 晚订阅 SSE 接口。当前同步期终态依次发送 `meta` 与 `complete` 两帧；若读到 `pending`/`running`，返回 `202` 与 `Retry-After: 1`，引导客户端轮询 `/result`。

### 场景二：通用策略回测（异步作业）

**典型问题**：假设你用 10 万元模拟交易平安银行，规则为「10 日均线上穿 30 日均线买入、下穿卖出」，想查买卖点、账户净值与最大回撤，再换「20 日 / 60 日」参数对比（示例策略见 [ma_cross.py](../../packages/gr-backtest/src/gr_backtest/strategies/ma_cross.py)，请求模型见 [backtest.py](../../packages/gr-api/src/gr_api/schemas/backtest.py)）。

```mermaid
flowchart TD
    Submit["POST /v1/backtest-jobs/backtest"] --> Save["写入作业记录 (queued)"]
    Save --> Resp["立即返回 202 + job_id"]
    Save --> Backend{"GETRICH_WORKER_BACKEND"}
    Backend -- "inproc (默认)" --> BG["API 进程 BackgroundTasks"]
    Backend -- "celery" --> Queue["Redis 任务队列"] --> Worker["worker/ 独立进程"]
    BG --> Runner["jobs/ 领取并驱动 gr-backtest 执行"]
    Worker --> Runner
    Runner --> Persist["更新进度与结果落库"]
    Persist -. "轮询 /job_id 或 SSE /job_id/events" .-> Client["调用方获取状态与结果"]
```

- **代码入口**：[回测作业路由](../../packages/gr-api/src/gr_api/routers/backtest_jobs.py) · [作业执行](../../packages/gr-api/src/gr_api/jobs/runner.py) · [作业状态存储](../../packages/gr-api/src/gr_api/jobs/persistence.py) · [回测引擎调用](../../packages/gr-api/src/gr_api/jobs/ops.py)

### 持仓诊断 vs 通用策略回测

两类功能都会输出「最大回撤」，但业务口径、执行模型与扩展路径完全不同：

| 对比维度 | 持仓诊断 | 通用策略回测 |
|---|---|---|
| **回答的问题** | 这组现有/备选持仓当前结构如何、历史上买入持有表现怎样 | 这套交易规则在历史上按信号买卖，账户净值如何演化 |
| **最大回撤口径** | 给定持仓的**买入持有回放**净值回撤（[replay_section.py](../../packages/gr-api/src/gr_api/diagnosis_calc/replay_section.py)） | 执行交易规则后的**模拟账户**净值回撤（[ops.py](../../packages/gr-api/src/gr_api/jobs/ops.py)） |
| **当前执行方式** | **同步**：在 `POST /snapshots` 内完成并返回 `201`/`200` | **异步**：`POST` 返回 `202` + `job_id`，经 `inproc` 或 `celery` 后台执行 |
| **结果读取方式** | `/result`、`/report`、`/data-quality`（及晚订阅 `/stream`） | `GET /backtest-jobs/{id}` 或 SSE `GET /backtest-jobs/{id}/events` |
| **未来异步化边界** | 读取端已预留 `202` 进度响应；若后续要后台化，需单独补任务调度、执行与状态落库（当前 Celery 仅服务通用回测） | 已支持通过 `GETRICH_WORKER_BACKEND=celery` 水平扩展独立 worker |

---

## 4. 监控指标与排障路径

线上排障分三层，从全局趋势收敛到单次请求的业务状态：

```mermaid
flowchart LR
    Prom["1. 宏观监控: Prometheus 抓取 GET /metrics"] --> Trace["2. 单次追踪: 用 X-Request-Id 关联日志"]
    Trace --> Biz["3. 业务状态: 检查响应正文 run_status"]
```

| 排障层级 | 手段与接口 | 解决什么问题 | 代码位置 |
|---|---|---|---|
| **宏观监控** | Prometheus 定时抓取免鉴权的 `GET /metrics` | 查看「过去 5 分钟提交了多少次诊断」「500 比例是否飙升」「P99 耗时是否变长」。采集指标为 `getrich_http_requests_total`（按 `method`/`path`/`status`）和 `getrich_http_request_duration_seconds`（按 `method`/`path`），排除 `/metrics` 自身，并按路由模板聚合（未匹配路径归为 `__unmatched__`），避免 UUID 导致标签爆炸。 | [metrics_middleware.py](../../packages/gr-api/src/gr_api/metrics_middleware.py) · [metrics.py](../../packages/gr-api/src/gr_api/metrics.py) |
| **单请求日志** | 响应头 `X-Request-Id` 与日志 `request_id` | 精准检索某一位用户某一次调用的完整后端日志。 | [logging_middleware.py](../../packages/gr-api/src/gr_api/logging_middleware.py) |
| **业务终态** | 响应正文中的 `run_status` | 区分「系统故障（5xx）」与「业务计算失败」：例如读取诊断结果成功时 HTTP 返回 `200`，同时正文以 `run_status=failed` 说明计算失败。 | [diagnosis.py](../../packages/gr-api/src/gr_api/routers/diagnosis.py) |
