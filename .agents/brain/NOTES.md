# GetRich 当前状态

读者：接续任务的 Claude／Codex／Antigravity；维护者也可用它快速定位当前状态。
最后整理：**2026-12-14**（Asia/Shanghai）。已完成项已移出或归档至 [2026-11 阶段里程碑归档](../../docs/history/2026-11-milestones-archive.md)，关键长期取舍写入 [DECISIONS.md](DECISIONS.md)。

## 开始任务

1. 先读根 `AGENTS.md`，再读本文「当前状态与 V2 进展」。
2. 按任务查 [待决问题](../../docs/plans/backlog.md)、[决策主题索引](DECISIONS.md) 与 [V1 发布切换指南](../../docs/guides/v1-release-cutover.md)。
3. 其余文档从 [文档目录](../../docs/README.md) 定位。

---

## 当前状态与 V2 进展（2026-12-14，Asia/Shanghai）

- **V2.0 RC 全部就绪（`dev`，66 条迁移，待云端切换验收后打 `v2.0.0`）**：
  - **子批 1 已提交（`82438dc`）**：`063_diag_replay_universe.sql` 全市场回放封存 DDL + DS06/DS07/DS08 原件采集与入库基建，宿主 PG 18.6 隔离验证 91/91 通过。
  - **子批 2 已提交（`d7b6abc`）**：`diagnosis-daily` 自动封存发布 `pa12-universe-v2`、阶段 B 冻结隔离防 TOCTOU、全仓统一锁顺序 `7342061105 -> ops.table_ownership`、`gr-api` v1/v2 回放与基准读端校验，宿主 PG 18.6 集成测试 40/40 通过，5,300 标的封存总耗时 `326.36 ms`（只读核验 `26.19 ms`）。
  - **子批 3a 已提交（`e8118a5`）**：`064_diag_v2_finalization.sql`（`diag.portfolio_snapshot.{status, result_payload}`、`diag.diagnosis_run.status VARCHAR(24)`、`v1-model-20261031 -> v2-full-20261201` 原子状态机与 M11 阈值）、`diagnosis_calc/{blindspots,profile}.py` 纯计算（D-021）、v2 `run_status` 真实聚合与完整终态同事务固化/冻结读回（动态刷新 `publication`、`publication_active` 缓存隔离、存量 `result_payload IS NULL` 回退 `7.5/7.6`），Codex Astra 复审 PASS。
  - **子批 3b 已提交（`2882b00`）**：私有 `/report` `InstrumentFactsBlock` 与公开分享零泄露加固（`Cache-Control: no-store`）、`GET /v1/diagnosis/snapshots`（`REPEATABLE READ READ ONLY` 事务分页、双重所有权过滤、当页存量 `status IS NULL` 按每方案最新 run 派生状态）、`DELETE /v1/diagnosis/share/{token}`（`get_db` 顶层事务 `FOR UPDATE OF t` 幂等撤销与 401/403/404 校验）、`SecurityHeadersMiddleware` 全路由回归，Codex Astra Round 2 正式 PASS 签收。
  - **子批 4（Release Candidate）完成**：本机 PG 18.6 完成 I09（5 方案 × 100 标的）冷/热/幂等/读取/撤销压测与 V1（57 迁移）→V2（65 迁移）克隆迁移、存量 V1 兼容、连续 2 日 `v4` 自动封存日更及 TimescaleDB `pre_restore/pg_restore/post_restore` 回滚演练；已撰写 [V2 发布切换指南](../../docs/guides/v2-release-cutover.md) 并同步 `docs/README.md`、`backlog.md` 与 `DECISIONS.md`（[D-033](DECISIONS.md#d-033)）。
  - **2026-12-10～12-13 RC 增量收口（`0e90170`..`334d7c4`）**：修复诊断 `/stream`、`model_risk` 与 `holding_risk` 首屏文案问题并合入 `gr_tools.notify` 飞书告警（`0e90170`、`58eeaa4`）；复用诊断基准核验、交易日历、日收益与风险矩阵计算提速（`d7e884e`）；补齐 ETF 退市份额隔离、未登记期货连续合约排除与期权空响应重查（`821ceae`）；落地 `065_option_greeks_precision.sql` 扩展 `market.option_greeks_1d` Greeks 精度并同步 `gr-data` 校验契约（`6e51a48`，总迁移 65→66）；精简 README 与 `gr-api`/发布指南文档（`14531a9`、`680637c`、`334d7c4`）。
- **V1 封版与线上稳定运行（`v1.0.0` / `v1.0.1`）**：双仓已打不可变标签 **`v1.0.0`**（`getrich@944a192`、`getrich-design@7f57244`，另 `release/v1` 含 V1 模糊搜索补丁 `v1.0.1`）；云端 `/srv/getrich/current/{app,etl}` 保持 V1 基线（57 迁移、`diag-publication-v3`）原封不动，运维脚本收口至 `/srv/getrich/ops/`（`deploy-release.sh`、`getrich-api.service`、`run-v1-daily.py`、`run-backup.py`、`run-health.py`），配置拆分为 `api-prod.env` 与 `data-prod.env`。米筐授权到期自动续期；待按 [V2 发布切换指南](../../docs/guides/v2-release-cutover.md) 升级云端至 66 迁移与 `diag-publication-v4` 后再对最终验收提交打 `v2.0.0`。
- **本机数据库与服务边界**：本机 Docker PG 18.6 保留 `getrich`（63 迁移，68 GB）与 `getrich_v1`（57 迁移，68 GB）；V2 子批 1～4 的所有真库集成与压测/演练均在随机命名一次性隔离库完成并即时清理，未改动本机 `getrich` / `getrich_v1` 与云端准生产库（[D-032](DECISIONS.md#d-032)）。
- **C0 调研结论（C1/C2 暂缓）**：沪市 `2026-10-01`～`2026-11-25` 共 35 个开市日（Tushare `index_weight` 命中率 1/35 ≈ 2.86%）；米筐 `index_weights_ex('000300.XSHG')` 日度更新且反映调样，属“估算日权重”口径，原件留存仓外 `/Volumes/myssd/data/getrich-validation/c0-index-weights-20261126/`，待产品确认口径后另定。
- **存储瘦身备忘：`factor.model_run_coverage`（2026-11-25 本机实查）**：该表约 **24 GB**（约 4,277 万行），日常 `v2` 日更仅增 ~3 MB/天；现阶段保留不改表，后续如需瘦身须走受控迁移（挂 054 保护触发器，严禁直接 `DELETE`/`TRUNCATE`）。

---

## 运行环境与检查约定摘要

- **Python / 工具链**：最低 Python 3.11（开发默认 3.12）；依赖统一用 `uv`；类型检查统一用 `basedpyright`（本地 auto、CI 锁定模式 `CI=true uv run --frozen basedpyright`）；默认 `GETRICH_WORKER_BACKEND=inproc`，CI 默认仅启动 PG（手动 `extra_services` 启 CH/Redis），共用真库测试须标 `xdist_group("shared_pg")`。
- **数据路径与本机环境（2026-11-25 清理后）**：正式历史 raw 位于仓外 `$RAW_PARQUET_ROOT`（[D-028](DECISIONS.md#d-028)）；旧本机 `getrich`（049）库及 11 月份历史中间验证/回补目录已清理，本机保留 `getrich_v1`/`getrich_v2`、11-19 全库冷备 `getrich-current.dump` 及最新验收目录 `/Volumes/myssd/data/getrich-validation/v2-regression-20261125/`。
- **未激活/暂停模块**：`apps/web` 在 V1 冻结不部署；`apps/backtest-web` 暂停维护；`packages/gr-agent` 为空占位包。

---

## 最近验证边界（历史基线 `2026-12-03`；文档同步 `2026-12-14`）

- **V2.0 RC 完整基线（历史，2026-12-03，`dev@2882b00` + 子批 4 文档）**：
  - 静态检查：`ruff check`、`ruff format --check`、`CI=true basedpyright`（0 errors）、`lint_migrations.py` 全部通过。
  - 全量离线测试：`uv run --frozen pytest -n auto --dist loadgroup -m 'not live_sdk' -q` **4,739 passed, 272 skipped, 0 failed**。
  - 宿主 PG 18.6 隔离集成：子批 1（91/91）、子批 2（40/40 + 5,300 标的封存 `326.36 ms`）、子批 3a DDL（13/13，字典新增 findings=0）、子批 3b 诊断全链路（`test_diagnosis_pg_integration.py` **20/20 passed**）。
  - 子批 4 RC 隔离压测与演练（2026-12-03）：I09 5×100 冷启 `2,993.5 ms` / 跨用户热缓存 `350.0 ms` / 幂等 `111.2 ms` / 冻结 `/result` `138.2 ms` / 带逐股事实 `/report` `170.5 ms` / 列表 `20.5 ms` / 撤销 `10.7 ms`；V1（57 迁移）→V2（65 迁移）增量迁移 + 存量 V1 兼容 + 2 日 `v4` 自动封存日更 + TimescaleDB `pre_restore/pg_restore/post_restore` 回滚演练全通。
- **2026-12-10～12-14 增量说明**：`0e90170`..`6e51a48`（含 `065_option_greeks_precision.sql`）已合入 `dev`；2026-12-14 仅完成切换指南与状态文档同步（未重跑全量业务测试，云端尚未执行 V2 切换）。
- **历史记录注意**：历史文档中的主机路径、服务健康、行数与测试数字均属当时快照，不代表实时状态；执行前按实际配置与活库复核。

---

<a id="rq-three-model-history-20261022"></a>

已入库的米筐 `units_evidence` 引用本锚点，原章节现位于 [米筐验证记录](../../docs/history/2026-10-23-rq-risk-validation.md#rq-three-model-history-20261022)。

## 文档维护

- `AGENTS.md`：执行规则；本文：当前状态；`DECISIONS.md`：仍有效的取舍与防错理由。
- `docs/guides/`：怎么用；`docs/plans/`：未决问题与实施计划；`docs/history/`：已完成与历史验收材料。
