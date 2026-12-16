# 多用户持仓诊断 V2.0 发布切换指南

面向执行与复核多用户持仓诊断 V1（`v1.0.0` / `v1.0.1`，57 迁移、`diag-publication-v3`）向 V2.0（`v2.0.0`，66 迁移、`diag-publication-v4` + 全市场回放封存 `pa12-universe-v2`）升级切换的运维与开发维护者。状态：**现行发布切换指南**（2026-12-03 已在宿主机完成隔离演练；**2026-12-15 已在云端生产库完成 57→66 增量迁移、首次全市场 `diag-publication-v4` + `pa12-universe-v2` 发布、V2 深度复验与真实 TimescaleDB L3 还原验证，正式封版 `v2.0.0`**）。

共享的 `/srv/getrich` 目录布局、`app`/`etl` 构建差异、最小权限环境拆分（`api-prod.env` / `data-prod.env`）、晨间 T+1 定时窗口与反向代理加固见 [V1 发布切换指南](v1-release-cutover.md)；V2 全部接口契约见 [持仓诊断 API 调用指南](diagnosis-api.md)。真实域名、公网 IP、密钥与供应商凭证仅在仓外维护，严禁写入仓库（见 [D-019](../../.agents/brain/DECISIONS.md#d-019)）。

---

## 1. 升级前红线预检与全库备份

在云端生产库应用 V2 迁移前，逐项核实以下前置条件（任一项不满足立即停止）：

1. **V1 基线一致**：`ops.schema_migrations` 恰好为 **57 条**（`000`～`056_diag_enhanced_metrics.sql`），最新 `diag.data_publication` 为有效 `diag-publication-v3`。
2. **强制全库逻辑备份与可读校验**：停止新写入窗口前，先通过 `/srv/getrich/ops/run-backup.py`（或手工 `pg_dump -Fc`）产出升级前快照，并验证 `pg_restore --list <v1-pre-upgrade.dump>` 返回完整目录且 SHA-256 已落盘。**禁止省略此步**：迁移 `062` 会删除旧占位表，`064` 会将默认口径切至 `v2-full-20261201`，生产升级失败时的回退依赖此逻辑备份。
3. **单表单一来源归属核验**：检查 `ops.table_ownership`。V2 的全市场分红表 `finance.dividend` 与 `finance.dividend_coverage` 为 `ricequant` 单一归属（见 [D-012](../../.agents/brain/DECISIONS.md#d-012)）；若生产库存在历史 `tushare` 对这两张表的占位登记，迁移后首次 `v4` 日更前须先执行 `gr-data own release` 清理冲突归属。
4. **凭证与磁盘余量**：确认 `data-prod.env` 中的 `RICEQUANT_API_KEY` 与 `TUSHARE_TOKEN` 有效（米筐授权到期自动续期），且宿主机与 `/srv/getrich/state/raw_parquet` 具备首次全市场 DS06/DS07/DS08 原件与回放封存所需空间。
5. **发布范围边界**：主前端 `apps/web` 与回测前端 `apps/backtest-web` 继续独立发布；后端维持 `GETRICH_V1_DIAGNOSIS_ONLY=true`（仅暴露 `/v1/auth`、`/v1/user`、`/v1/diagnosis`、`/health`、`/metrics`）直至其他业务模块另行验收解冻。

---

## 2. 数据库增量迁移（`057`～`065`）

先在维护窗口停止 `getrich-api.service` 与 `getrich-v1-daily.timer`，防止切换期间出现并发写入或老版本应用读写新 schema。随后在 V2 的 `etl` 目录执行迁移：

```bash
# 1. 预检将要应用的 9 条增量迁移（不写库）
/srv/getrich/releases/<v2_id>/etl/.venv/bin/gr-db migrate --target pg --dry-run

# 2. 应用 057..065（幂等，自动写入 ops.schema_migrations）
/srv/getrich/releases/<v2_id>/etl/.venv/bin/gr-db migrate --target pg
```

本次增量迁移清单（9 条，完成后总计 **66 条**）：

| 迁移文件 | 变更要点 |
|---|---|
| `057_diag_v4_model_metrics.sql` | 扩展 `diag-publication-v4` 与 12 项模型指标白名单（L4、16 维风格暴露、模型相关性） |
| `058_total_return_benchmark.sql` | 新增 DS08 指数全收益日线表 `market.index_total_return_1d` |
| `059_replay_actions.sql` | 新增 DS06 实施分红 `finance.dividend` 与 DS07 退市表 `market.stock_delisting` |
| `060_dividend_coverage.sql` | 新增分红全历史覆盖账本 `finance.dividend_coverage` |
| `061_version_replay_actions.sql` | 回放输入版本化与覆盖范围约束 |
| `062_drop_legacy_tables.sql` | 清理 `007_insight` 遗留表/视图、`ops.{users,api_keys}`、`app.signal_batches` 与空连续聚合 |
| `063_diag_replay_universe.sql` | 新增全市场回放封存表 `diag.replay_universe_manifest`、`diag.replay_universe_member`、`diag.benchmark_version_binding` 与校验函数 |
| `064_diag_v2_finalization.sql` | 新增 `diag.portfolio_snapshot.{status, result_payload}`、扩展 `diag.diagnosis_run.status` 为 `VARCHAR(24)`、原子切换活跃口径 `v1-model-20261031 -> v2-full-20261201`（含 M11 阈值参数） |
| `065_option_greeks_precision.sql` | 扩展 `market.option_greeks_1d` 的 `theta` / `vega` / `rho` 至 `NUMERIC(20,8)`（同小数位纯元数据 `O(1)` 变更，不重写表） |

迁移完成后执行只读核验：

```sql
SELECT count(*), max(file_name) FROM ops.schema_migrations;
-- 预期：66 | 065_option_greeks_precision.sql

SELECT spec_version, is_active FROM diag.spec_version ORDER BY spec_version;
-- 预期：v1-hist-20260901=f, v1-model-20261031=f, v2-full-20261201=t

SELECT count(*) AS legacy_null_snapshots
FROM diag.portfolio_snapshot
WHERE status IS NULL AND result_payload IS NULL;
-- 预期：与升级前 V1 快照总数一致（存量快照保持原样，由读取层动态兼容）
```

---

## 3. 日更契约切换（`v3 -> v4`）与 `/srv/getrich/ops/` 兼容性

### 3.1 运行目录与环境文件兼容性

- **目录构建**：沿用 V1 规则通过 `/srv/getrich/ops/deploy-release.sh` 离线构建 V2 的 `app`（`--package gr-api --no-dev --no-editable`）与 `etl`（保留 `.git` 的干净检出，`--package gr-data --package gr-db --no-dev`，**严禁 `--no-editable`**）。
- **环境文件**：`api-prod.env` 与 `data-prod.env` **无需新增必填变量或外部密钥**；保持 `GETRICH_DIAG_PUBLICATIONS_ENABLED=true`、`STRICT_MODE=true`、`GETRICH_ALLOW_MOCK_AUTH=false`、`GETRICH_WORKER_BACKEND=inproc`。
- **现有运维脚本兼容**：
  - `/srv/getrich/ops/run-v1-daily.py`：沿用 `gr-data --config /srv/getrich/config/daily-native.yaml diagnosis-daily run --probe-upstream`，升级 `current/etl` 后自动切换为 `diag-publication-v4` 并默认开启全市场回放自动封存（`pa12-universe-v2`），无需改动定时参数。自 `068_annual_roe_empty_observation.sql` 起，无年报新股探测为空后会写入 `ops.annual_roe_empty_observation` 冷却 14 天（跨年新报告期、到期或真实年报到达后自动重探/清理）；如财报季或发现 Tushare 补录历史年报需立即强制重查，可手工临时附加 `--refresh-empty-roe`。
  - `/srv/getrich/ops/run-backup.py` 与 `/srv/getrich/ops/run-health.py`：保持兼容，无需改脚本逻辑（`run-health.py` 已解耦 `v1_diagnosis_only` 硬编码）；后续在生产侧基于腾讯云官方 `coscli` 扩展 `/srv/getrich/ops/run-backup.py` 接入异地加密备份的运维方案见 §6。

### 3.2 首次 `v4` 日更与日界行为注意

1. **自动回放日界约束**：启用自动全市场回放时，`diagnosis-daily` 要求观测日 `day < today (Asia/Shanghai)`（当天 `today` 未过日界直接记 `pending_upstream` 并以退出码 `0` 返回，不触发锁停）。该约束与现有晨间 T+1 定时窗口（`09:00` / `12:30` / `14:15`）完全一致。
2. **首次全市场回放封存耗时**：升级后首次运行 `diagnosis-daily run --probe-upstream` 会采集全市场活跃沪深 A 股的 DS06 分红全历史（`coverage_start = 2018-01-01`、`policy_version = rq-full-daily-v1`）、DS07 全历史退市表与 DS08 三只全收益基准（`H00300.CSI` / `H00905.CSI` / `H00852.CSI`），阶段 A 耗时高于 V1 日常增量（阶段 B 5,300 标的封存与核验在 PG 18.6 上约 `326 ms`）。建议在切换窗口内手工前台触发首日运行并核实 `status` 为 `valid: true` 后，再恢复 `getrich-v1-daily.timer`。
3. **原子切换顺序**：`migrate` 完成 → 切换 `/srv/getrich/current/etl` → 前台执行首日 `diagnosis-daily run --probe-upstream` 并核验 `diagnosis-daily status` 输出最新 `diag-v4-*` 且 `valid: true` → 原子切换 `/srv/getrich/current/app` → 启动 `getrich-api.service` → 恢复 `getrich-v1-daily.timer`。

---

## 4. 上线深度复验清单

切流后使用受控测试账号逐项核验（不以静态 `/health` 代替业务就绪）：

| 验证分组 | 接口 / 操作 | 预期结果 |
|---|---|---|
| **发布与选项契约** | `GET /v1/diagnosis/options` | `200`、4 个安全头、最新 `diag-v4-*`、12 项 `declared_metrics`、`available_options.replay.version == "pa12-universe-v2"` |
| **存量 V1 列表兼容** | `GET /v1/diagnosis/snapshots` | `200`、`Cache-Control: private, no-store`，历史 V1 快照（`status IS NULL`）派生 `run_status` 与 `/result` 一致 |
| **存量 V1 详情与分享** | 抽样读 V1 `/result`、`/report` 与旧 `GET /share/{token}/report` | 全部 `200`；公开分享带 `Cache-Control: no-store` |
| **V2 提交与冻结读取** | `POST /snapshots`（同键重放）→ `GET /result` / `GET /report` | 提交 `201`/重放 `200`；`spec_version="v2-full-20261201"`、含 `blindspots`/`profile`；`kind="instrument"` 返回 `holdings` + `instrument_facts` |
| **V2 分享脱敏与撤销** | `POST /share` → 匿名读 `/share/{token}/report` → 跨用户/本人 `DELETE /share/{token}` → 再读公开报告 | 公开报告 `200`（`no-store`，不含代码/名称/`instrument_id`/`instrument_facts`/方案标签）；跨用户删 `403`、本人删 `200`（重复幂等返首次 `revoked_at`）；撤销后公开读返 `404`（`share token revoked`） |
| 验收清理 | 先用临时账号的访问令牌确认 `GET /v1/diagnosis/snapshots` 成功，再提交 `app.users.is_active = false`。用同一令牌重新请求，并分别验证 `/v1/auth/login` 与 `/v1/auth/refresh` | 包含实时校验的构建应立即全部返回 `401`，续期不签发新令牌。旧封版构建的访问令牌可能持续有效至到期 |
| 认证故障识别 | 若认证返回 `503`，检查连接池与状态查询 | 诊断接口返回 `data_unavailable` 且 `retryable=true`，普通接口返回 `5030`。恢复后重新验收，见[认证与安全边界](diagnosis-api.md#认证与安全边界) |

### 本机隔离演练实测参考（2026-12-03，macOS / PostgreSQL 18.6 + TimescaleDB 2.30.1）

> 以下数字为本机一次性隔离库实测基线，仅作容量与延迟数量级参考，云端实际延迟以生产硬件与数据规模为准。

| 演练项 | 测试条件 | 实测结果 |
|---|---|---|
| **I09 5 方案 × 100 标的冷启动** | 100 活跃股 × 260 日、`diag-publication-v4` + `pa12-universe-v2` + L4 风险 | `2,993.5 ms`（`201`，终态 `result_payload` ~3.0 MB） |
| **I09 跨用户热缓存 / 幂等重放** | 同 5×100 方案不同用户 / 同 `Idempotency-Key` | 热缓存 `350.0 ms`（`201`）/ 幂等 `111.2 ms`（`200`） |
| **I09 冻结读取与列表/撤销** | 5×100 冻结 `/result`、`/report`、`?detail=holdings`、`GET /snapshots`、公开分享、`DELETE /share` | `138.2 ms` / `170.5 ms` / `201.7 ms` / `20.5 ms` / `118.0 ms` / `10.7 ms` |
| **全市场回放封存性能** | 5,300 活跃标的封存与只读核验 | 封存总耗时 `326.36 ms`，`verify_replay_universe_seal()` `26.19 ms` |
| **V1→V2 克隆升级 + 2 日 `v4` 日更** | 57 迁移 V1 库 + 3 条存量快照 + 活跃分享 → 增量 `057`～`064` → 连续 2 日 `v4` 发布 | 65/65 迁移零报错；存量列表/详情/报告/分享撤销全通；2 日 `v4` 无缝推进 |

---

## 5. 分级回退与 TimescaleDB 恢复规程

升级应用 `062`/`064` 后数据库结构不可直接回退给 V1 代码使用，切换与回退决策如下：

```mermaid
flowchart TD
    Pre["升级前: 校验 57 迁移 + 全库 pg_dump -Fc + pg_restore --list"] --> Stop["停 getrich-api 与日更 timer"]
    Stop --> Mig["执行 057..065 迁移 (总计 66 条)"]
    Mig --> Daily["切 current/etl + 前台跑首日 v4 日更并验 valid=true"]
    Daily --> Live["切 current/app + 启 API 与 timer + 深度复验"]
    Live -- "仅需秒级止血" --> L1["L1: 设 GETRICH_DIAG_PUBLICATIONS_ENABLED=false 重启 API"]
    Live -- "必须退回 V1" --> L2["L2 禁令: 严禁将 V1 代码直连 66 迁移库"]
    L2 --> L3["L3 完整还原: 新建空库 -> pre_restore -> pg_restore -> post_restore -> 补挂 054 触发器 + ANALYZE -> 验有效后切回"]
```

1. **L1 仅关闭诊断入口（秒级止血）**：将 `/srv/getrich/config/api-prod.env` 中的 `GETRICH_DIAG_PUBLICATIONS_ENABLED=false` 并重启 `getrich-api.service`（不影响已有日更与备份）。
2. **L2 禁止直接用 V1 代码连接 66 迁移库**：因 `062` 已移除旧表且 `064` 已将活跃口径切为 `v2-full-20261201`，**不得**直接把 `/srv/getrich/current/{app,etl}` 指回 `v1.0.0` 并继续读写已升至 66 迁移的库；若需回退至 V1，必须走 L3 从升级前逻辑备份恢复。
3. **L3 完整回退至升级前 V1 备份（TimescaleDB 强制规程）**：
   - 严禁直接覆盖损坏中的生产库；先停止 `getrich-api.service` 与 `getrich-v1-daily.timer`，在同实例创建全新目标库（或重命名现库后重建 `getrich`）。
   - **必须按 TimescaleDB 官方顺序执行 `pre_restore` → `pg_restore` → `post_restore` → 补挂 `054` 内部表触发器 + `ANALYZE`**（缺 `timescaledb_pre_restore()` 会触发 `ONLY option not supported on hypertable operations` 导致超表外键恢复失败；`CREATE EXTENSION timescaledb` 先于 `pg_restore` 创建的 3 张 `_timescaledb_internal` 统计表 `bgw_job_stat`、`bgw_job_stat_history`、`bgw_policy_chunk_stats` 不包含在逻辑备份的用户对象中，还原后会缺少 `diag_chunk_truncate` 触发器并导致 `diag.publication_is_valid()` 返回 `f`，必须重跑一次 `054` 的幂等挂载块；凭证通过 `PGPASSWORD` 环境变量传入，不写入命令行）：

```bash
# 1. 在新库启用扩展并进入 TimescaleDB 恢复模式
psql -h 127.0.0.1 -p 5432 -U quant -d <restore_db> \
  -c "CREATE EXTENSION IF NOT EXISTS timescaledb;" \
  -c "SELECT timescaledb_pre_restore();"

# 2. 还原升级前逻辑备份
pg_restore -h 127.0.0.1 -p 5432 -U quant -d <restore_db> --no-owner \
  /srv/getrich/state/backups/<v1-pre-upgrade.dump>

# 3. 退出恢复模式、补挂 054 幂等触发器（覆盖扩展自带 3 张 _timescaledb_internal 统计表）并刷新优化器统计
psql -h 127.0.0.1 -p 5432 -U quant -d <restore_db> -v ON_ERROR_STOP=1 <<'SQL'
SELECT timescaledb_post_restore();

DO $$
DECLARE r RECORD;
BEGIN
 FOR r IN SELECT n.nspname, c.relname FROM pg_class c
  JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname = '_timescaledb_internal' AND c.relkind = 'r'
 LOOP
  EXECUTE format(
   'CREATE OR REPLACE TRIGGER diag_chunk_truncate BEFORE TRUNCATE ON %I.%I '
   'FOR EACH STATEMENT EXECUTE FUNCTION diag.guard_input_write(''*'')',
   r.nspname, r.relname
  );
 END LOOP;
END $$;

ANALYZE;
SQL

# 4. 校验迁移基线、事件触发器与最新诊断发布有效性
psql -h 127.0.0.1 -p 5432 -U quant -d <restore_db> -v ON_ERROR_STOP=1 <<'SQL'
SELECT count(*), max(file_name) FROM ops.schema_migrations;

SELECT evtname, evtenabled FROM pg_event_trigger WHERE evtname = 'diag_new_internal_table';

SELECT data_version_id, contract_version, diag.publication_is_valid(data_version_id) AS valid
FROM diag.data_publication
ORDER BY publication_seq DESC
LIMIT 1;
SQL
```

   - 核验 `ops.schema_migrations` 与目标备份一致（回退 V1 为 `57 | 056_diag_enhanced_metrics.sql`）、`diag_new_internal_table` 事件触发器已启用、最新 `diag.data_publication` 的 `valid = t` 且快照/行情行数吻合后，再将 `/srv/getrich/current/{app,etl}` `ln -sfn` 指回目标发布目录并重启服务。

---

## 6. 异地自动加密备份运维接入方案（腾讯云官方 COSCLI）

> **状态：生产运维配置待实施（未完成真实上传与 L3 还原验收前，不视为已完成）**。
> 数据库备份与异地归档属于生产运维职责：**仓库内不自行实现 COS API，也不引入腾讯云 Python SDK**；文件传输统一采用腾讯云官方 `coscli`，直接复用生产云服务器仓外现有的 `/srv/getrich/ops/run-backup.py`，在原有本地备份流程之后扩展上传环节。

### 6.1 腾讯云 COS 侧配置与最小权限基线

全部云端配置均在腾讯云控制台完成，凭证与加密口令仅保存在仓外 `0600` 文件中，严禁写入仓库：

1. **存储桶与容灾**：
   - 创建与生产 CVM **同一地域**的**私有读写**存储桶，开启**多可用区（MAZ）**容灾；使用官方同地域默认域名 `<bucket>.cos.<region>.myqcloud.com`，在同地域腾讯云 CVM 上自动走内网免上下行流量费。
   - 配置**生命周期管理**规则（例如 7 天后沉降为低频存储 `MAZ_STANDARD_IA` / `STANDARD_IA`，30 或 90 天后自动过期清理），由 COS 侧统一管控留存周期。
2. **CAM 子账号最小权限与防覆盖**：
   - 为备份任务单独创建 CAM 子账号（严禁使用主账号密钥），仅授予目标桶备份前缀的 `PutObject`、`HeadObject`（供 `coscli stat`/`hash` 校验）、分片上传相关权限（`InitiateMultipartUpload`、`UploadPart`、`CompleteMultipartUpload`、`AbortMultipartUpload`），**明确不授予 `DeleteObject` / `DeleteBucket` 权限**。
   - 开启存储桶**多版本控制（Versioning）**（按需配合历史版本生命周期清理或对象锁定），防止凭证泄露时通过 `PutObject` 覆盖破坏既有历史归档。
3. **凭证与加密密钥隔离**：
   - `coscli` 配置文件（如 `/srv/getrich/config/cos.yaml`，权限 `0600`）仅存放子账号凭证、桶名、地域与存储别名。
   - 客户端加密口令独立存于仓外环境变量文件（如 `/srv/getrich/config/backup-cos.env`，权限 `0600`），并另行离线保管，严禁存入仓库、日志或 COS。

### 6.2 复用 `/srv/getrich/ops/run-backup.py` 的扩展流程与约束

在现有 `/srv/getrich/ops/run-backup.py` 原有「一致性 `pg_dump -Fc` → `pg_restore --list` 校验 → `.sha256` 收据落盘 → 本地滚动保留」流程完成后，按以下约束衔接 `coscli` 上传：

1. **隔离失败边界（本地备份不可破坏）**：本地 `.dump` 与 `.sha256` 收据先落盘验收；COS 加密、上传或远端核验任一环节失败时，**严禁删除、修改或覆盖本地已验收的有效备份**。
2. **客户端流式加密与双 SHA-256 清单**：
   - 在 `/srv/getrich/state/backups/` 同分区的隐藏临时目录（权限 `0700`，避免打爆小容量 `/tmp`）中调用系统 `openssl enc -aes-256-cbc -pbkdf2 -iter 200000 -salt -pass env:GR_BACKUP_ENC_PASS` 流式加密生成 `<name>.dump.enc`（口令仅经子进程环境变量传递，不进入命令行参数与日志）；
   - 流式计算明文与密文双 SHA-256，生成 `<name>.manifest.json`（记录原始文件名、原始大小、`raw_sha256`、加密参数、`uploaded_sha256`、时间戳与存储类型）；上传完成或异常退出时统一清理临时密文目录。
3. **官方 COSCLI 上传与上传结果检查**：
   - 使用 `-c /srv/getrich/config/cos.yaml` 显式指定仓外配置调用官方 `coscli cp`（大文件由 `coscli` 自动执行分片上传与断点续传，配合 `--storage-class` 与 `--meta` 写入 `x-cos-meta-raw-sha256` / `x-cos-meta-upload-sha256` / `x-cos-meta-encrypted` 与服务端加密）；
   - **先传密文对象，校验通过后再传 `.manifest.json`**：校验 `coscli cp` 退出码为 `0`，并通过 `coscli stat` / `coscli hash` 核验远端对象已落盘、大小与哈希/元数据匹配后，再上传 `.manifest.json` 并再次核验，杜绝“远端对象与清单不一致”。
4. **幂等跳过与失败补传**：
   - 每次执行扫描本地待同步的有效 `.dump`（如保留窗口内最新 2 份），结合仓外同步状态文件与 `coscli stat` 核对：若远端密文对象与 `.manifest.json` 均存在且 `raw_sha256` 一致，则**幂等跳过**不重复传输；
   - 若上次 COS 侧网络中断或上传失败，本地有效 `.dump` 仍在保留窗口内且未登记成功，下次定时运行（或手工重试）自动触发**失败补传**。
5. **飞书失败告警**：
   - 加密失败、`coscli` 非零退出或远端结果校验失败时，复用 `gr_tools.notify.FeishuNotifier` 发送 `level="error"` 告警卡片（包含失败文件名、阶段与摘要，不输出凭证与口令），并记录运行日志。

示例命令参考（以生产服务器实际安装的 `coscli` 版本 `--help` 为准）：

```bash
# 1. 上传密文归档（大文件自动分片与断点续传）
coscli cp /srv/getrich/state/backups/.enc-tmp/<name>.dump.enc \
  cos://<bucket-alias>/getrich/pg-backups/daily/<name>.dump.enc \
  -c /srv/getrich/config/cos.yaml \
  --storage-class MAZ_STANDARD \
  --meta="x-cos-server-side-encryption:AES256#x-cos-meta-raw-sha256:<raw_sha>#x-cos-meta-upload-sha256:<enc_sha>#x-cos-meta-encrypted:true"

# 2. 远端结果检查（核验对象存在、大小、元数据与哈希）
coscli stat cos://<bucket-alias>/getrich/pg-backups/daily/<name>.dump.enc \
  -c /srv/getrich/config/cos.yaml
coscli hash cos://<bucket-alias>/getrich/pg-backups/daily/<name>.dump.enc \
  -c /srv/getrich/config/cos.yaml

# 3. 密文核验通过后再上传 manifest 清单
coscli cp /srv/getrich/state/backups/.enc-tmp/<name>.manifest.json \
  cos://<bucket-alias>/getrich/pg-backups/daily/<name>.manifest.json \
  -c /srv/getrich/config/cos.yaml \
  --storage-class MAZ_STANDARD \
  --meta="x-cos-server-side-encryption:AES256#x-cos-meta-raw-sha256:<raw_sha>#x-cos-meta-upload-sha256:<enc_sha>#x-cos-meta-encrypted:true"
```

### 6.3 生产接入验收门禁与解密还原流程

在将本项标记为完成前，必须在生产/隔离环境完成一次端到端真实演练：

1. 通过 `/srv/getrich/ops/run-backup.py` 完成一次真实加密上传与 `coscli stat`/`hash` 校验，并确认重复运行可幂等跳过、人为模拟上传失败时本地 `.dump` 完好且飞书告警送达、恢复后自动补传成功；
2. 使用 `coscli cp` 拉回 `<name>.dump.enc` 与 `<name>.manifest.json`，完成解密校验后按 §5 执行一次隔离库 TimescaleDB L3 还原验证（含 `pre_restore` → `pg_restore` → `post_restore` → 补挂 `054` 触发器 → `ANALYZE` → `publication_is_valid() = t`）：

```bash
# 1. 从 COS 拉回密文与清单
coscli cp cos://<bucket-alias>/getrich/pg-backups/daily/<name>.dump.enc ./<name>.dump.enc \
  -c /srv/getrich/config/cos.yaml
coscli cp cos://<bucket-alias>/getrich/pg-backups/daily/<name>.manifest.json ./<name>.manifest.json \
  -c /srv/getrich/config/cos.yaml

# 2. 核对密文 SHA-256 与 manifest.json 的 uploaded_sha256 一致
sha256sum <name>.dump.enc

# 3. 流式解密（口令经环境变量传递，不进入命令参数历史）
read -rsp "Backup passphrase: " GR_BACKUP_ENC_PASS && echo
export GR_BACKUP_ENC_PASS
openssl enc -d -aes-256-cbc -pbkdf2 -iter 200000 \
  -in <name>.dump.enc \
  -out <name>.dump \
  -pass env:GR_BACKUP_ENC_PASS
unset GR_BACKUP_ENC_PASS

# 4. 核对明文 SHA-256 与 manifest.json 的 raw_sha256 一致，并验证 pg_restore 目录可读
sha256sum <name>.dump
pg_restore --list <name>.dump > /dev/null
```
