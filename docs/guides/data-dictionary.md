# 数据字典与 DDL 注释指南

> - **读者**：查看数据结构的数据开发者、维护迁移的后端开发者与修改 DDL 的 Agent
> - **用途**：从活库生成结构说明、检查契约漂移与注释门禁
> - **真源**：表与字段定义以 `packages/gr-db/src/gr_db/ddl/` 为唯一真源，不在 Markdown 中手抄字段目录

以下命令从仓库根目录执行；需要相应数据库连接，真实凭证仅保存在仓库外或被忽略的本地配置中。

## 常用命令

```bash
# 从活库生成 HTML / JSON 字典；--target 可用 pg、ch、all
uv run gr-db docs --target pg --out /tmp/data-dictionary.html --fail-on-drift
uv run gr-db docs --target ch --format json --out - --fail-on-drift

# CI 中检查新增建表或新增字段是否具备 COMMENT ON
uv run python scripts/lint_migrations.py --db pg --comments --base-ref origin/dev
```

## PostgreSQL schema 一览

按职责查新表应放哪里；表和字段以 DDL 与生成的字典为准，本表只到 schema 一级（2026-11-25 对照 DDL 核对，新增 schema 时同步本表）：

| schema | 内容 | 写入方 | 建立迁移 |
|---|---|---|---|
| `meta` | 证券、期货／期权合约、代码映射、交易日历 | `gr-data` | 001 |
| `market` | 行情主存 `<asset>_bar_<freq>`、复权因子明细 `adj_factor_ts`、停复牌事件、全收益基准 `index_total_return_1d`、退市截断 `stock_delisting` | `gr-data` | 001 / 036 / 044 / 058 / 059 |
| `finance` | 已实施分红送转及按原始摘要隔离的覆盖凭据 | `gr-data`（`gr-api` 读） | 059 |
| `fundamental` | 估值与财务快照 | `gr-data`（`gr-api` 读） | 038 |
| `classify` | 行业体系、行业归属、资产类别 | `gr-data`（`gr-api` 读） | 039 |
| `factor` | 风险模型：定义、run、五件套、覆盖、配置身份、收据、检查点、绑定与准入 | `gr-data`（`gr-api` 读） | 037 |
| `realtime` | 实时 tick 缓冲 | `gr-data` | 001 |
| `ops` | 通用 ETL 作业、数据质量、表归属、迁移记账、诊断输入头与收据、北交所待处理 | `gr-data`／`gr-db` | 001 |
| `app` | 业务主库：用户、策略、信号、订单、订阅 | `gr-api` | 001 |
| `backtest` | 回测产物：run、指标、权益、参数扫描、walk-forward、作业 | `gr-backtest`／`gr-api` | 001 |
| `pick` | 选股：上传批次 `batch` 与每日标的池快照 `item` | `gr-api` | 034 |
| `diag` | 持仓诊断：快照、方案、计算运行、口径版本、分享凭证 | `gr-api`（数据版本按 D-022 由 `gr-data` 发布） | 040 |

> **查询约束**：连接池 `search_path` 仅包含 `app,market,meta,public`，其余 schema 均不在其中；DDL 与查询 SQL 一律写 schema 全限定名。

## 如何理解检查结果

- PostgreSQL 字典从活库 catalog 反射，只覆盖 `gr-db` 明确管理的业务 schema（含 `diag`），排除 TimescaleDB 内部 schema。
- `--fail-on-drift` 检查契约列与运行时表归属；多个 provider 声明接入能力不等于允许生产混写。
- `ch` 模式不连接 PostgreSQL，也不能替代 PostgreSQL 的契约与归属验证。
- 注释门禁同时覆盖新增建表与 `ALTER TABLE ... ADD COLUMN`；豁免列（`SELF_EXPLANATORY_COLUMNS`，字典漂移检查共用）与解析规则以 `gr_db/ddl_lint.py` 为准。
- 生成的 HTML／JSON 按需重建，不提交活库快照；访问地址、表行数与服务健康状态须在运行时确认。

## 基线与历史约束说明

- **新库初始化基线（2026-10-29）**：字段、最终约束与索引已合入所属 CREATE 文件，历史增量编号保留占位以维持编号连续与既有引用。压缩参数须在超表创建后设置，风险证据触发器在依赖表就绪后建立；该基线不支持旧库就地升级，迁移改为从 raw 重新入库（见 [D-006](../../.agents/brain/DECISIONS.md#d-006)）。
- **显式字段注释（`042`）**：`042_complete_catalog_comments.sql` 已展开为覆盖当前受管表的显式 `COMMENT`，供静态门禁逐字段核对；存量通用说明不代表真实供应商字段及单位已逐项验收，双向比对仍按 backlog 执行。
- **风险证据表归属（`037` / `049`）**：风险模型专用的 `factor.dataset_variant`、`factor.import_receipt`、`factor.import_checkpoint` 在 `037` 建表、`049` 补外键与不可变触发器（不再创建对应 `ops` 表）；通用运维仍由 `ops.{etl_job_run,data_quality_check,table_ownership,schema_migrations}` 承担。历史备份中的旧 `ops` 表须另行映射。

实现入口：`packages/gr-db/src/gr_db/docs/` · CI 配置：`.github/workflows/ci.yml` · 决策理由：[D-006](../../.agents/brain/DECISIONS.md#d-006)。
