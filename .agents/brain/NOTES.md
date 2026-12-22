# GetRich 当前状态

读者：接续任务的 Claude／Codex／Antigravity；维护者也可用它快速定位当前状态。
最后整理：**2026-12-22**（Asia/Shanghai）。已完成历史细节归档于 `docs/history/`，长期取舍写入 [DECISIONS.md](DECISIONS.md)。

## 开始任务

1. 先读根 `AGENTS.md`，再读本文「现行线上基线与待办」。
2. 按任务查 [待决问题](../../docs/plans/backlog.md)、[决策主题索引](DECISIONS.md) 与 [V2 发布切换指南](../../docs/guides/v2-release-cutover.md)。
3. 其余文档从 [文档目录](../../docs/README.md) 定位。

---

## 现行线上基线（2026-12-22，Asia/Shanghai）

- **云端线上服务（`/srv/getrich` + `/var/www/getrich-web`）**：
  - **数据库**：PostgreSQL 18 / TimescaleDB 共 **70 条迁移**（`000`～`069_guest_users.sql`），最新有效发布 `diag-v4-20261221-daily-38905c028e8bf7d6`（`as_of_date = 2026-12-21`），`meta.stock_profile.cnspell` 覆盖 100%。
  - **后端 `current/app`**（`cf08560`）：`GETRICH_ALLOW_GUEST_AUTH=true`、`GETRICH_ALLOW_MOCK_AUTH=false`、`GETRICH_V1_DIAGNOSIS_ONLY=true`、`GETRICH_DIAG_PUBLICATIONS_ENABLED=true`；已落地停用账号短连接实时校验、T10 埋点与 `gr-telemetry` CLI、快照软删、游客认证与令牌原子轮换、拼音搜索及 V2 完整报告。
  - **数据日更 `current/etl`**（`2515632`）：已启用新股年报空观察 14 天冷却（`068`）、日更中间产物 `raw_parquet/diagnosis/daily/` 60 天自动滚动清理，以及**米筐 `v2 + sws_2021` 受控 `calibrated=true` 发布**（2026-12-22 取得米筐 5 项书面口径确认并通过 `2011-04-28`～`2026-12-21` 共 3,803 日全区间 P6 复算与离群仲裁，见 [米筐 v2 P6 全区间校准验收](../../docs/history/2026-12-22-rq-v2-p6-calibration.md) 与 [D-010](DECISIONS.md#d-010)；2026-12-23 晨间发布 `2026-12-22` 新版后自动切流生效）。
  - **前端同源静态站（`/var/www/getrich-web/current`，`cf08560`）**：通过 `/srv/getrich/ops/deploy-web.sh` 以 `VITE_API_BASE_URL=/v1`、`VITE_AUTH_MODE=guest`、`VITE_DIAGNOSIS_ONLY=true` 构建发布，Nginx 同源反代 `/v1/`、屏蔽 `/metrics`（403）并配置 `getrichlab.cn -> www.getrichlab.cn` 301 跳转。
- **V1 / V2.0 不可变标签**：双仓保留 `v1.0.0`（`getrich@944a192`、`getrich-design@7f57244`）；V2.0 封版标签 `v2.0.0`（`getrich@f089617`，66 迁移）。
- **C0 调研结论（C1/C2 暂缓）**：沪市 35 日样本中 Tushare `index_weight` 命中率 1/35（2.86%），米筐 `index_weights_ex` 属估算日权重，待产品确认口径后另定。
- **容量观察备忘（2026-12-22 云端实测）**：根分区 177 GiB 已用 104 GiB（62%）、剩余 66 GiB（开跑门槛 30 GiB）；PG 库 69 GiB 中 `factor.model_run_coverage` 占 24 GiB（日增 ~3 MB/天），后续如需瘦身须走受控迁移（严禁裸 `DELETE`/`TRUNCATE`）。

---

## 待推进优先级（2026-12-22）

### 1. 运维与外测保障（优先）

| 事项 | 核心动作与门禁 | 参考 |
|---|---|---|
| **HTTPS 与 `APP_ENV=prod` 切流（T18）** | 配置 TLS 自动续期证书、收紧 `WEB_CORS_ORIGINS` 为正式 HTTPS 域名、切 `APP_ENV=prod`、推进公安备案与 T5 商用/隐私合规留痕；确认前端续期稳态后收紧 `JWT_EXPIRE_MINUTES` 至 30～60 分钟 | [backlog.md §1](../../docs/plans/backlog.md#1-线上运行期持续关注项srvgetrich) |
| **异地自动加密备份（COSCLI）** | 腾讯云同地域多 AZ 私有桶 + 无 `DeleteObject` CAM 子账号 + 扩展仓外 `/srv/getrich/ops/run-backup.py` 接入官方 `coscli` 加密上传、校验与飞书告警；**完成真实上传、解密与 TimescaleDB L3 还原验收前不标完成** | [V2 指南 §6](../../docs/guides/v2-release-cutover.md#6-异地自动加密备份运维接入方案腾讯云官方-coscli) |
| **混合监控告警与运营日报** | 阶段 1：腾讯云 CVM 基础监控 + 飞书运维告警群双机器人 + P0 微信/短信；阶段 2：仓外 `run-health.py` 去重/恢复通知与外部心跳（Dead Man's Switch）；阶段 3：外测启动后基于 `gr-telemetry` 推送飞书产品运营日报 | [V2 指南 §7](../../docs/guides/v2-release-cutover.md#7-监控告警分级与产品运营日报基线运维与运营规划) |

### 2. 下一批产品与研发（按优先级）

| 顺序 | 模块与任务 | 核心内容 |
|---|---|---|
| **1** | **诊断前端公测补齐** | 独立登录/注册页、历史快照抽屉与软删 UI、公开分享页路由 `/share/:token` 与撤销交互、`InstrumentFactsBlock` 展示补全（见 [D-034](DECISIONS.md#d-034)） |
| **2** | **策略 / 选股后端收口（T14）** | 补 `import_jobs` / `import_job_errors` DDL、拆分个人跟单与公共 `strategy_trades` 权限、`gr-picks` 接 `meta.symbol_map`（[backlog.md §3.2](../../docs/plans/backlog.md#32-策略信号与选股模块gr-api--gr-picks)） |
| **3** | **回测引擎真库适配与修复（T15）** | `PgBarLoader` 补齐 `trading_status`/公司行为/`oi`、修撮合顺序与涨停买入、补 Black-Litterman 回归（[backlog.md §3.1](../../docs/plans/backlog.md#31-回测引擎与作业接口gr-backtest--gr-api)） |
| **4** | **诊断二期深度能力（C1-C2 / T12）** | 基准行业主动偏离（日权重口径）、调仓意图核对（`intent_effect_gap`）、用户记忆与大模型解读 |

---

## 运行环境与检查约定摘要

- **Python / 工具链**：最低 Python 3.11（默认 3.12）；依赖统一用 `uv`；类型检查用 `basedpyright`（CI：`CI=true uv run --frozen basedpyright`）；默认 `GETRICH_WORKER_BACKEND=inproc`；共用真库测试标 `xdist_group("shared_pg")`。
- **未激活/暂停模块**：`apps/backtest-web` 暂停维护；`packages/gr-agent` 为空占位包。
- **最近验证基线**：
  - `2026-12-22`（`dev@2515632`）：米筐 `v2 + sws_2021` 15 年 3,803 日全区间 P6 复算与离群仲裁全通过；`ruff` / `basedpyright` 0 错误、`gr-data` 离线测试 **599 passed, 63 skipped**；线上 `etl` 切换并实测生产库 `risk_options` 返回 `calibrated=True` 且 `variant_id` 隔离。
  - `2026-12-21`（`dev@cf08560`）：云端完成全量备份、66→70 迁移（`066`～`069`）、`app` 与前端游客内测专版部署、`getrichlab.cn -> www.getrichlab.cn` 301 重定向，及完整游客端到端诊断与 `run-health.py` 验收全通。
  - **历史记录注意**：历史文档中的主机路径、服务健康、行数与测试数字均属当时快照，执行前须按活库复核。

---

<a id="rq-three-model-history-20261022"></a>

已入库的米筐 `units_evidence` 引用本锚点，原章节现位于 [米筐验证记录](../../docs/history/2026-10-23-rq-risk-validation.md#rq-three-model-history-20261022)。

## 文档维护

- `AGENTS.md`：执行规则；本文：当前状态；`DECISIONS.md`：仍有效的取舍与防错理由。
- `docs/guides/`：怎么用；`docs/plans/`：未决问题与实施计划；`docs/history/`：已完成与历史验收材料。
