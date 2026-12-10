# 工程与业务关键点备忘

> - **读者**：项目审核与运维维护者（仅含工程与业务口径关键点，不含商业与环境敏感信息）
> - **用途**：沉淀人工审核与架构讨论确认的版本锁约束、标脏边界与生产更新铁律
> - **状态**：现行（2026-11-17 建立，2026-12-09 按 V1 `v1.0.0` 与 V2 `dev` 契约复核）
> - **核心实现**：[risk_receipts.py](../../packages/gr-data/src/gr_data/db/postgres/risk_receipts.py) · [diagnosis_daily](../../packages/gr-data/src/gr_data/diagnosis_daily/__init__.py) · [diagnostic_publication.py](../../packages/gr-data/src/gr_data/diagnostic_publication.py) · [054_diag_publications.sql](../../packages/gr-db/src/gr_db/ddl/postgres/054_diag_publications.sql) · [056_diag_enhanced_metrics.sql](../../packages/gr-db/src/gr_db/ddl/postgres/056_diag_enhanced_metrics.sql) · [diagnosis_publication.py](../../packages/gr-api/src/gr_api/services/diagnosis_publication.py) · [diagnosis.py](../../packages/gr-api/src/gr_api/services/diagnosis.py)

---

## 1. 两类“版本锁”的区别

所谓“固定版本导入”，是指**每次正式采集/发布固定到一个干净的 Git 提交（或干净 `git worktree`）**，而非把数据停留在某个静态日期。

```mermaid
flowchart LR
    Git["Git 干净提交 (gr-data + gr-db/ddl)"] --> Imp["importer_version (源码版本)"]
    Imp --> Hash["artifact_hash (打包日期/基线/Parquet哈希/观察ID)"]
    Raw["Raw / Canonical Parquet + 米筐观察"] --> Hash
    Hash --> Pub["data_version_id (数据发布版本)"]
    Pub --> Seq["API 按 publication_seq DESC LIMIT 1 读取最新一条"]
```

| 维度 | 源码版本（`importer_version`） | 数据发布版本（`data_version_id`） |
|---|---|---|
| **锁定方式** | `get_importer_version(require_clean=True)` 读取影响 `packages/gr-data/src/gr_data` 与 `packages/gr-db/src/gr_db/ddl` 的最新 Git 提交，并要求两目录无未提交/未跟踪改动 | 日更 `prepare` 生成 `diag-v3-<YYYYMMDD>-daily-<hash>`（V1 `v1.0.0`）或 `diag-v4-...`（V2 `dev`），由 `artifact_hash` 绑定日期、历史起点、源码、前序版本、表归属、基线指纹与全部文件/观察哈希 |
| **不受影响范围** | 修改 `packages/gr-api`、`apps/web` 或 `docs/` **不会**改变 `importer_version` | 底层受保护表无写入时保持不变；API 通过 `publication_seq DESC LIMIT 1` 取最新一条，不依赖字符串排序 |

---

## 2. 标脏传导链路与业务影响

### 2.1 受保护共享表（触发标脏的 12 张基础表 + 风险表）

以下表的写入若命中已登记的输入头、分区或风险范围，数据库触发器会将 `ops.diag_input_head.dirty` 置为 `true` 并导致对应发布失效：

- **主数据与日历（4 张）**：`meta.instruments`、`meta.symbol_map`、`meta.trading_calendar`、`classify.instrument_category`
- **股票与基本面（5 张）**：`market.stock_bar_1d`、`market.stock_suspend_event`、`market.stock_suspend_coverage`、`fundamental.valuation_1d`、`fundamental.indicator_q`
- **申万行业（3 张）**：`classify.scheme`、`classify.industry_node`、`classify.instrument_industry`
- **风险与归属**：`factor.*`（`model_run`、`exposure`、`specific_risk`、`covariance`、`factor_return`、`specific_return`、`model_run_coverage` 等）与 `ops.table_ownership`

> **共库隐患**：在全品种共库环境下，写入 ETF、期货、期权或米筐 `v1` / `v2trd` 也可能触碰共享主数据或受保护范围，导致当前诊断发布失效；而 `diagnosis-daily` 要求最新发布有效，因此**严禁无序裸跑各类导入命令**。

### 2.2 版本推进或标脏后的接口行为

```mermaid
flowchart LR
    Write["受保护表写入 / 发布版本推进"] --> Dirty["旧发布标记 invalidated (或最新被标脏)"]
    Dirty --> Read["历史读取 (/result /report /data-quality /share) -> 200 正常可读, 数值不变"]
    Dirty --> Recomp["基于旧快照重算 (/recompute) -> 409 拒绝 (不冒充旧版)"]
    Dirty --> NewCheck{"最新发布是否 valid 且 lag <= 1?"}
    NewCheck -- "是" --> NewOK["新建诊断 (POST /snapshots) -> 201 使用新版"]
    NewCheck -- "否 (最新已标脏未重签)" --> New503["新建诊断 / /options -> 503 (刻意不回退旧版)"]
```

| 操作入口 | 版本推进或标脏后的行为 | 设计原因 |
|---|---|---|
| **历史读取**（`/result`、`/report`、`/data-quality`、`/share/{token}/report`） | 正常可读、数值不变；失效发布的 `publication.status="invalidated"`、`recomputable=false` | 终态结果已固化在快照/运行载体；要求载体已记录 `coverage_basis=full_input`（早期开发载体不伪装兼容） |
| **调参重算**（`POST /snapshots/{id}/recompute`） | 返回 `409` 拒绝 | PG 行情与主表按当前状态 `UPSERT` 覆盖，绝不用新数据冒充旧版本（[D-022](../../.agents/brain/DECISIONS.md#d-022)） |
| **发起新诊断**（`POST /snapshots`） | 最新有效且 `lag <= 1` 用新版；**最新被标脏未重签时全员 `503`** | `require_publication` 严格校验最新记录，**刻意不回退旧版本** |

---

## 3. 生产环境更新与共库收口铁律

### 3.1 只改 Tushare 规则、米筐未变时

- **不重采历史米筐**：已入库的 `factor.import_receipt` 仅禁止“用变更后的源码重放同一份旧 raw”；新交易日正常按新 `importer_version` 生成新收据，重签时 `accept_risk_input` 直接绑定当天已入库且通过 `diag.risk_run_is_publishable(...)` 的米筐 `v2` `run_id` 与 `receipt_id`。
- **生效方式**：提交改动使 `gr-data` 与 `gr-db/ddl` 干净后，次日正常跑 `gr-data diagnosis-daily run` 即切换生效；源码变更后**未发布**的旧 `prepared.json` 不可继续导入，须在新目录重新 `prepare` 并验收。
- **严禁绕过门禁**：对已发布日期或已失效发布，原生 `prepare` 会拒绝；必须走已审核的受控再验与重签流程，**禁止删收据、改日期或手改 `prepared.json`**。

### 3.2 全品种共库增量更新与重签收口顺序

```mermaid
flowchart TD
    S1["1. 零写库预检 Raw: 确认米筐 v2 等当日推齐 -> 定截止日 D (未齐退守上一全齐日)"] --> S2["2. 封存备份: 留存逻辑备份与 12 表股票指纹"]
    S2 --> S3["3. 趁当前发布 valid=true 先跑 diagnosis-daily 将诊断推进至 D"]
    S3 --> S4["4. 按依赖顺序写其他品种: 指数/ETF/期货 -> Tushare 期权 -> 米筐期权 (<=10,000 合约日/批) -> 米筐 v2trd/v1"]
    S4 --> S5["5. 受控再验: 核对 12 项基础输入 + 风险五件套与 coverage 二进制逐值一致"]
    S5 -- "缺原件 / 数值漂移 / 身份失配" --> Stop["立即停止 (不扩大范围)"]
    S5 -- "逐值一致" --> S6["6. 同屏障重签: BARRIER_KEY=7342061105 排他锁 + 单外层事务内 CAS 登记 -> accept_input / accept_risk_input -> publish_version"]
    S6 --> S7["7. 提交前核验 publication_is_valid=true (保留原版本与失败记录)"]
```

### 3.3 运维操作红线 Checklist

- **依赖顺序不能颠倒**：Tushare 期权必须在米筐期权之前写入（先建合约身份）；米筐期权历史按每批 `<= 10,000` 合约日分批。
- **再验不可用准入检查替代**：`accept_risk_input` 仅检查数据库准入条件，不能替代受控数值再验；不得只改验收 JSON 或调用 `accept_*` 清 `dirty` 制造通过。
- **超表写库必须护住 chunk 触发器**：`diag.publication_is_valid` 会校验 `_timescaledb_internal` 下全部 chunk 是否挂载 `diag_chunk_truncate` 触发器；非受保护超表写库事务应显式执行 `SET LOCAL timescaledb.enable_event_triggers = 'on'`，防止新建 chunk 漏挂触发器引发发布失效。
- **隔离演进边界**：当前云端保留已迁入的完整工作库存量，按 V1 → V2 产品节奏更新，不因本备忘删表、拆库或启动全品种历史回补；未来若将诊断服务库与研究库分离，须另行审核拓扑与迁移方案。
