# GetRich 当前状态

读者：接续任务的 Claude／Codex／Antigravity；维护者也可用它快速定位当前状态。
最后整理：**2026-12-15**（Asia/Shanghai）。已完成项已移出或归档至 [2026-11 阶段里程碑归档](../../docs/history/2026-11-milestones-archive.md)，关键长期取舍写入 [DECISIONS.md](DECISIONS.md)。

## 开始任务

1. 先读根 `AGENTS.md`，再读本文「当前状态与 V2 进展」。
2. 按任务查 [待决问题](../../docs/plans/backlog.md)、[决策主题索引](DECISIONS.md) 与 [V2 发布切换指南](../../docs/guides/v2-release-cutover.md)。
3. 其余文档从 [文档目录](../../docs/README.md) 定位。

---

## 当前状态与 V2 进展（2026-12-15，Asia/Shanghai）

- **V2.0 封版与云端正式上线验收通过（`v2.0.0`，66 条迁移）**：
  - **2026-12-15 云端全链路升级验收通过**：云端 `/srv/getrich` 已按 [V2 发布切换指南](../../docs/guides/v2-release-cutover.md) 完成 57→66 增量迁移（`057`～`065`）、首次全市场 DS06/DS07/DS08 原件采集与 `diag-publication-v4` + `pa12-universe-v2` 发布、切流 `current/{etl,app}`、V2 深度接口复验及真实 TimescaleDB L3 灾备还原验证，并打不可变标签 **`v2.0.0`**。运维脚本继续复用 `/srv/getrich/ops/`（`deploy-release.sh`、`getrich-api.service`、`run-v1-daily.py`、`run-backup.py`、`run-health.py`）与最小权限拆分配置（`api-prod.env` / `data-prod.env`）；米筐授权到期自动续期。
  - **2026-12-15 升级期问题闭环与跟进**：
    1. **DS06 全市场真实 A 股特殊记录兼容修复（`b5133f0`）**：修复 `normalize_rq_dividends()` 拦截 10 条无除权日非送转补偿款与 85 条破产重整/对价非季末转增的阻塞（保留覆盖期送转缺除权日 fail-closed 防御），经 61 项单测与双路独立只读审查后上线验通。
    2. **TimescaleDB L3 还原规程补齐**：实测确认 `CREATE EXTENSION timescaledb` 先于 `pg_restore` 创建的 3 张 `_timescaledb_internal` 统计表（`bgw_job_stat`、`bgw_job_stat_history`、`bgw_policy_chunk_stats`）在还原后缺少 `diag_chunk_truncate` 触发器导致 `publication_is_valid()` 为 `f`；已在 [V2 发布切换指南 §5](../../docs/guides/v2-release-cutover.md#5-分级回退与-timescaledb-恢复规程) 补齐 `post_restore` 后重跑 `054` 幂等挂载块、`ANALYZE;` 与有效性核验。
    3. **无状态 JWT 停用账号延迟失效**：确认 `require_user()` 当前为无状态验签（停用账号后 `/auth/login`、`/auth/refresh` 立即 `401`，未过期 `access_token` 随 TTL 失效），已校准指南口径并登记至 [backlog.md](../../docs/plans/backlog.md#1-线上运行期持续关注项srvgetrich) 作为外测前高风险安全/并发专项补齐。
  - **V2.0 能力基线（子批 1～4 + 12-10～12-15 增量收口）**：
    - `057`～`065`（66 迁移）：12 项模型指标（含 L4、16 维风格暴露、模型相关性）、DS06～DS08 全市场自动封存回放 `pa12-universe-v2` 与三只全收益基准对照/Beta、调仓对比、M11 盲点与画像、完整终态冻结、私有 `/report` `InstrumentFactsBlock`、分享脱敏与 `DELETE /share/{token}` 幂等撤销、`GET /snapshots` 分页列表、`GET /instruments/search` 模糊搜索、`gr_tools.notify` 飞书告警、诊断计算复用提速、ETF/期货/期权接入修复及 `065` 期权 Greeks 精度扩展（详见 [D-033](DECISIONS.md#d-033)）。
  - **下一步核心主线**：后端 V2.0 已就绪，当前主线转入主前端 `apps/web`「持仓诊断 V2 专版」收口上线（接入搜索/历史列表/ECharts 回放曲线/V2 图表与分享页、隐藏未开放模块、挂 ICP 页脚与免责声明）及备案后 HTTPS + `APP_ENV=prod` 切流。
- **V1 历史基线归档（`v1.0.0` / `v1.0.1`）**：双仓保留不可变标签 `v1.0.0`（`getrich@944a192`、`getrich-design@7f57244`，`release/v1` 含 `v1.0.1`）；云端已完成向 V2.0 升级切流。
- **本机数据库与服务边界**：本机 Docker PG 18.6 保留 `getrich`（63 迁移，68 GB）与 `getrich_v1`（57 迁移，68 GB）；V2 子批 1～4 的所有真库集成与压测/演练均在随机命名一次性隔离库完成并即时清理，未改动本机 `getrich` / `getrich_v1` 与云端准生产库（[D-032](DECISIONS.md#d-032)）。
- **C0 调研结论（C1/C2 暂缓）**：沪市 `2026-10-01`～`2026-11-25` 共 35 个开市日（Tushare `index_weight` 命中率 1/35 ≈ 2.86%）；米筐 `index_weights_ex('000300.XSHG')` 日度更新且反映调样，属“估算日权重”口径，原件留存仓外 `/Volumes/myssd/data/getrich-validation/c0-index-weights-20261126/`，待产品确认口径后另定。
- **存储瘦身备忘：`factor.model_run_coverage`（2026-11-25 本机实查）**：该表约 **24 GB**（约 4,277 万行），日常 `v2` 日更仅增 ~3 MB/天；现阶段保留不改表，后续如需瘦身须走受控迁移（挂 054 保护触发器，严禁直接 `DELETE`/`TRUNCATE`）。

---

## 运行环境与检查约定摘要

- **Python / 工具链**：最低 Python 3.11（开发默认 3.12）；依赖统一用 `uv`；类型检查统一用 `basedpyright`（本地 auto、CI 锁定模式 `CI=true uv run --frozen basedpyright`）；默认 `GETRICH_WORKER_BACKEND=inproc`，CI 默认仅启动 PG（手动 `extra_services` 启 CH/Redis），共用真库测试须标 `xdist_group("shared_pg")`。
- **数据路径与本机环境（2026-11-25 清理后）**：正式历史 raw 位于仓外 `$RAW_PARQUET_ROOT`（[D-028](DECISIONS.md#d-028)）；旧本机 `getrich`（049）库及 11 月份历史中间验证/回补目录已清理，本机保留 `getrich_v1`/`getrich_v2`、11-19 全库冷备 `getrich-current.dump` 及最新验收目录 `/Volumes/myssd/data/getrich-validation/v2-regression-20261125/`。
- **未激活/暂停模块**：`apps/web` 在 V1 冻结不部署；`apps/backtest-web` 暂停维护；`packages/gr-agent` 为空占位包。

---

## 最近验证边界（历史基线 `2026-12-03`；云端 V2.0 验收 `2026-12-15`）

- **云端 V2.0 正式上线验收（2026-12-15，`dev@b5133f0`）**：
  - 全市场 DS06 归一化修复与回归：`uv run pytest` 靶向 4 套测试 **61 passed, 5 skipped**，`ruff check` / `ruff format --check` / `basedpyright` 0 错误，双路独立只读审查（内置 `code-review` + 无状态 `codex exec`）通过。
  - 云端 `/srv/getrich` 完成 57→66 迁移、首次全市场 `diag-publication-v4` + `pa12-universe-v2` 发布、切流、深度接口复验与真实 TimescaleDB L3 灾备还原演练。
- **V2.0 RC 完整离线与隔离基线（历史，2026-12-03，`dev@2882b00` + 子批 4 文档）**：
  - 静态检查：`ruff check`、`ruff format --check`、`CI=true basedpyright`（0 errors）、`lint_migrations.py` 全部通过。
  - 全量离线测试：`uv run --frozen pytest -n auto --dist loadgroup -m 'not live_sdk' -q` **4,739 passed, 272 skipped, 0 failed**。
  - 宿主 PG 18.6 隔离集成：子批 1（91/91）、子批 2（40/40 + 5,300 标的封存 `326.36 ms`）、子批 3a DDL（13/13，字典新增 findings=0）、子批 3b 诊断全链路（`test_diagnosis_pg_integration.py` **20/20 passed**）。
  - 子批 4 RC 隔离压测与演练（2026-12-03）：I09 5×100 冷启 `2,993.5 ms` / 跨用户热缓存 `350.0 ms` / 幂等 `111.2 ms` / 冻结 `/result` `138.2 ms` / 带逐股事实 `/report` `170.5 ms` / 列表 `20.5 ms` / 撤销 `10.7 ms`；V1（57 迁移）→V2（65 迁移）增量迁移 + 存量 V1 兼容 + 2 日 `v4` 自动封存日更 + TimescaleDB `pre_restore/pg_restore/post_restore` 回滚演练全通。
- **历史记录注意**：历史文档中的主机路径、服务健康、行数与测试数字均属当时快照，不代表实时状态；执行前按实际配置与活库复核。

---

<a id="rq-three-model-history-20261022"></a>

已入库的米筐 `units_evidence` 引用本锚点，原章节现位于 [米筐验证记录](../../docs/history/2026-10-23-rq-risk-validation.md#rq-three-model-history-20261022)。

## 文档维护

- `AGENTS.md`：执行规则；本文：当前状态；`DECISIONS.md`：仍有效的取舍与防错理由。
- `docs/guides/`：怎么用；`docs/plans/`：未决问题与实施计划；`docs/history/`：已完成与历史验收材料。
