# GetRich 当前状态

读者：接续任务的 Claude／Codex／Antigravity；维护者也可用它快速定位当前状态。
最后整理：**2026-12-19**（Asia/Shanghai）。已完成项已移出或归档至 [2026-11 阶段里程碑归档](../../docs/history/2026-11-milestones-archive.md)，关键长期取舍写入 [DECISIONS.md](DECISIONS.md)。

## 开始任务

1. 先读根 `AGENTS.md`，再读本文「当前状态与 V2 进展」。
2. 按任务查 [待决问题](../../docs/plans/backlog.md)、[决策主题索引](DECISIONS.md) 与 [V2 发布切换指南](../../docs/guides/v2-release-cutover.md)。
3. 其余文档从 [文档目录](../../docs/README.md) 定位。

---

## 当前状态与 V2 进展（2026-12-19，Asia/Shanghai）

- **V2.0 封版与云端正式上线验收通过（`v2.0.0`，66 条迁移）**：
  - **2026-12-15 云端全链路升级验收通过**：云端 `/srv/getrich` 已按 [V2 发布切换指南](../../docs/guides/v2-release-cutover.md) 完成 57→66 增量迁移（`057`～`065`）、首次全市场 DS06/DS07/DS08 原件采集与 `diag-publication-v4` + `pa12-universe-v2` 发布、切流 `current/{etl,app}`、V2 深度接口复验及真实 TimescaleDB L3 灾备还原验证，并打不可变标签 **`v2.0.0`**。运维脚本继续复用 `/srv/getrich/ops/`（`deploy-release.sh`、`getrich-api.service`、`run-v1-daily.py`、`run-backup.py`、`run-health.py`）与最小权限拆分配置（`api-prod.env` / `data-prod.env`）；米筐授权到期自动续期。
  - **2026-12-15 升级期问题闭环与跟进**：
    1. **DS06 全市场真实 A 股特殊记录兼容修复（`b5133f0`）**：修复 `normalize_rq_dividends()` 拦截 10 条无除权日非送转补偿款与 85 条破产重整/对价非季末转增的阻塞（保留覆盖期送转缺除权日 fail-closed 防御），经 61 项单测与双路独立只读审查后上线验通。
    2. **TimescaleDB L3 还原规程补齐**：实测确认 `CREATE EXTENSION timescaledb` 先于 `pg_restore` 创建的 3 张 `_timescaledb_internal` 统计表（`bgw_job_stat`、`bgw_job_stat_history`、`bgw_policy_chunk_stats`）在还原后缺少 `diag_chunk_truncate` 触发器导致 `publication_is_valid()` 为 `f`；已在 [V2 发布切换指南 §5](../../docs/guides/v2-release-cutover.md#5-分级回退与-timescaledb-恢复规程) 补齐 `post_restore` 后重跑 `054` 幂等挂载块、`ANALYZE;` 与有效性核验。
    3. **停用账号即时拦截加固（E1 批次 `auth-active-user-check`，已完成收口）**：已在 `deps.py`、`auth.py` 与 `pool.py` 完成独立只读短连接实时校验 `app.users.is_active`（含 `_QUERY_TIMEOUT=4s` 查询超时与 `_CLEANUP_TIMEOUT=5s` 取消收尾上限保护、受控 `503` 映射、Bearer/`sub` 与 JWT `payload`/`exp` 严校验、`require_user` 真子依赖改造；接受 `psycopg` 原生取消失败 `WARNING` 日志不作全局压制）；`gr-api` 全量离线（1,512 passed）、`ruff` / `basedpyright`（0 errors）与宿主 PG 18.6 真库单槽池集成用例（`test_active_user_single_slot` 覆盖 A06/A07/A11/A12）全部通过；前端接入 `/v1/auth/refresh` 后于环境层收紧 `JWT_EXPIRE_MINUTES`（见 [backlog.md](../../docs/plans/backlog.md#1-线上运行期持续关注项srvgetrich)）。
  - **V2.0 能力基线（子批 1～4 + 12-10～12-15 增量收口）**：
    - `057`～`065`（66 迁移）：12 项模型指标（含 L4、16 维风格暴露、模型相关性）、DS06～DS08 全市场自动封存回放 `pa12-universe-v2` 与三只全收益基准对照/Beta、调仓对比、M11 盲点与画像、完整终态冻结、私有 `/report` `InstrumentFactsBlock`、分享脱敏与 `DELETE /share/{token}` 幂等撤销、`GET /snapshots` 分页列表、`GET /instruments/search` 模糊搜索、`gr_tools.notify` 飞书告警、诊断计算复用提速、ETF/期货/期权接入修复及 `065` 期权 Greeks 精度扩展（详见 [D-033](DECISIONS.md#d-033)）。
  - **下一步核心主线**：无感游客内测后端（`069_guest_users.sql`、`POST /v1/auth/guest`、最小权限闭合与 45 天续期原子轮换、`gr-telemetry --include-guests`）及主前端 `apps/web`「持仓诊断 V2 内测专版」阻塞项收口（单飞游客态、禁生产 Mock 降级、V2 金融指标口径与调仓对比修复、隐藏未开放模块与免责声明）已完成实现与验收；PR #34（`dev@77ab38a`）与 PR #35（`dev@874e58c`）均已合入 `dev`，已完成 E1 加固批次 `pr35-report-hardening-and-docs`（跨身份生命周期与 401 重放防护、`/report` 契约校验、P2 展示修复及部署文档脱敏）。下一批再补历史列表/软删 UI、公开分享页路由 `/share/:token`、独立登录/注册页与备案后 HTTPS + `APP_ENV=prod` 切流。
- **2026-12-19 持仓诊断 V2 第二批前端核心指标（report 功能先行交付，登录方案另议）**：PR #34 已合入 `dev@77ab38a`，补齐逐股/行业风险对照、逐股事实、Instrument Beta、完整区间对比、回放波动率及 Top1/Top3/Top5 集中度；报告详情通过 react-query 单次请求 `/report?detail=holdings`，身份切换清理查询。PR #34 验收时 `apps/web` 的 `lint` / `build` 与 375px 布局检查通过，专用注册联调账号和真实 8 股快照连接联调环境验证六类指标渲染。调仓推演使用**一个快照内的 before/after 两个 plan**，对该快照请求一次 `/report` 并以 `planId="after"` 展示调整后报告，30%/10% 新权重及六类指标均正确刷新；当轮两次报告请求来自先普通诊断、后调仓推演，并非 before/after 各一次。线上游客接口与 CORS 状态属于当时联调快照，部署前须按 [后端部署对齐清单](../../docs/plans/backend-deployment-alignment-2026-12-19.md) 复核。
- **PR #35 已合入 `dev@874e58c`（PR #34 CR 的 P1/P2 修复，历史验收 2026-12-19）**：`/report` 的 202 进度响应显式进入可重试错误态；报告查询键加入身份 epoch 并显式请求 pro/holdings；扩展报告错误接入重新认证动作；报告 block 增加快照一致性校验，逐股事实可从 `/result` 回退，风险扩展缺失不再拖垮核心报告；section/metric 降级原因、独立行业数据和空表空态均可展示；差值按展示精度归一化正负零；移除前端重复报告查看埋点，并补齐部署迁移、游客开关与联调账号要求。PR #35 验收时 `lint`、`build`、持仓导入测试 **7/7** 通过；真实浏览器 DOM 回归覆盖正常、报告 500、202、错快照、降级、不可用、空表及调仓 ratio/number 微差值，均通过。跨身份缓存与 ReportView 真实重新认证交互由后续 E1 批次 `pr35-report-hardening-and-docs` 补齐。
- **V1 历史基线归档（`v1.0.0` / `v1.0.1`）**：双仓保留不可变标签 `v1.0.0`（`getrich@944a192`、`getrich-design@7f57244`，`release/v1` 含 `v1.0.1`）；云端已完成向 V2.0 升级切流。
- **本机数据库与服务边界**：本机 Docker PG 18.6 保留 `getrich`（63 迁移，68 GB）与 `getrich_v1`（57 迁移，68 GB）；V2 子批 1～4 的所有真库集成与压测/演练均在随机命名一次性隔离库完成并即时清理，未改动本机 `getrich` / `getrich_v1` 与云端准生产库（[D-032](DECISIONS.md#d-032)）。
- **C0 调研结论（C1/C2 暂缓）**：沪市 `2026-10-01`～`2026-11-25` 共 35 个开市日（Tushare `index_weight` 命中率 1/35 ≈ 2.86%）；米筐 `index_weights_ex('000300.XSHG')` 日度更新且反映调样，属“估算日权重”口径，原件留存仓外 `/Volumes/myssd/data/getrich-validation/c0-index-weights-20261126/`，待产品确认口径后另定。
- **存储瘦身备忘：`factor.model_run_coverage`（2026-11-25 本机实查）**：该表约 **24 GB**（约 4,277 万行），日常 `v2` 日更仅增 ~3 MB/天；现阶段保留不改表，后续如需瘦身须走受控迁移（挂 054 保护触发器，严禁直接 `DELETE`/`TRUNCATE`）。

---

## 除前端外的开发任务优先级排序（2026-12-15 规划）

结合团队任务表、[待决问题](../../docs/plans/backlog.md)及既定产品优先级（**持仓诊断主线 > 策略/选股展示 > 回测研究**），除前端外，眼下最重要的纯开发任务是「外测前安全加固（停用账号即时拦截）」+「外测埋点与观察基建（T10）」+「历史快照软删与轻量运维加固」；上线前置运维为 HTTPS 生产切流（T18）。

### 1. 立即阻塞上线（P0，运维/部署与验收收尾）

| 任务 | 核心动作 | 为什么排第一 |
| --- | --- | --- |
| **云端 V2.0 升级切流与封版（T21 后端）** | 已完成 57→66 迁移、首日 `diag-publication-v4` + `pa12-universe-v2` 发布、7 项接口验收、L3 还原验证并打标 `v2.0.0`；剩余尾项：抽查云端 85 条非季末转增在回放中的上市日/有效比例 | 前端 V2 专版与外测的直接底座 |
| **HTTPS 与生产模式切流（T18 工程）** | ICP 下号后配 Nginx 静态站 + `api.<domain>` 自动续期证书、收紧 `WEB_CORS_ORIGINS`、切 `APP_ENV=prod`（关测试端口与公网 `/docs`）、准备公安备案材料 | 决定能否对外开放真实用户与完成 30 日公安备案 |

### 2. 外测上线前最值得做的纯开发任务（P1，紧跟前端）

| 优先级 | 任务 | 具体要写什么 | 价值与风险 |
| --- | --- | --- | --- |
| **0（当前 E1）** | **停用账号即时拦截（`require_user` 实时活跃态校验）** | 已完成收口：`deps.py`/`auth.py`/`pool.py` 独立只读短连接查 `app.users.is_active`、查询超时与取消收尾保护、JWT `payload`/`exp` 严校验，离线全量（`gr-api` 1,512 passed）与宿主 PG 真库单槽池集成验收全通；前端接 `/v1/auth/refresh` 后再收紧 `JWT_EXPIRE_MINUTES` | 消除停用/封禁账号后最长 24 小时旧 token 逃逸窗口 |
| **1（已完成）** | **外测埋点与队列统计基建（T10）** | 已完成收口（`066_telemetry_events.sql`）：新增 `app.users.is_internal`（`demo@getrich.io` 默认 `TRUE`）与 `app.product_events`（白名单 CHECK、匿名分享强制 `user_id IS NULL`）；接入 `POST /v1/telemetry/events`（`require_diagnosis_user`、`v1_diagnosis_only` 外层挂载）及服务端 `auth`/`diagnosis` 后台埋点（`scope="function"` 释放连接后再落库，严格排除幂等重放、`failed` 页、重复撤销与非主动预取/自动刷新）；提供 `gr-telemetry` CLI（独立注册漏斗 + 14/28 日广义复访/深度复用/再次提交队列，满窗/未满窗分列，默认排除内部账号与盘中未完结日）。离线全量（1,645 passed）、独立 `code-review` 修复复验及宿主 PG 18 隔离真库集成（`test_telemetry_pg_integration.py` 3/3 passed，含单槽池 `max_size=1` + `consistent_read`）全部通过 | 最容易漏掉但最关键：外测一开（T8），没埋点和干净分母就无法判断用户是否真的复用、在哪一步流失 |
| **2（已完成）** | **持仓诊断快照软删（`DELETE /v1/diagnosis/snapshots/{id}`）** | 已完成收口（`067_diag_snapshot_soft_delete.sql`）：新增 `deleted_at` 与未删部分索引 `idx_snapshot_user_active`；同事务原子软删快照并联动撤销全部关联分享（本人重复删幂等返 200 首次 `deleted_at`，响应仅含 `snapshot_id`/`deleted_at`）；`FOR UPDATE` vs `FOR SHARE` 行锁与 `SerializationFailure` 映射保障删除与分享/重算并发一致；全读路径及公开分享双校验过滤已删快照，旧 `Idempotency-Key` 重放不复活（同键异体 409/同键同体 404）；保留 `diagnosis_run`、派生快照与 T10 `product_events`（联动撤销不计主动撤销）；已在 API 指南与 backlog 明确软删与隐私物理清除边界 | 现在能建、能看、能撤分享，也能清理误建历史记录；不扩大至回收站/批量删/物理清理 |
| **3（年报空观察已完成；COS 备份待生产运维接入）** | **新股年报空观察缓存 + COSCLI 异地备份** | **年报空观察缓存已完成收口**：`068_annual_roe_empty_observation.sql` 为无年报新股建立 14 天冷却记录表（仅阶段 A 只读过滤、阶段 B 同事务按 source 批量清理已到年报并幂等 UPSERT，不影响 054 发布保护，支持跨年自动探新期与 `--refresh-empty-roe` 强制绕过），离线测试与宿主 PG 18 隔离真库全生命周期集成均已通过。<br>**异地自动备份（生产运维配置任务，待实施验收）**：明确采用腾讯云官方 `coscli`（仓库内不自研 COS API、不引入腾讯云 SDK），复用云端仓外 `/srv/getrich/ops/run-backup.py` 扩展客户端加密、SHA-256 校验、上传核验、失败补传、幂等与飞书告警，COS 上传失败不破坏本地有效备份（方案见 [V2 发布切换指南 §6](../../docs/guides/v2-release-cutover.md#6-异地自动加密备份运维接入方案腾讯云官方-coscli) 与 [backlog.md §1](../../docs/plans/backlog.md#1-线上运行期持续关注项srvgetrich)）；**完成生产真实上传与 L3 还原验证前不标记为已完成** | 接入真实用户持仓数据后防丢库，同时稳住晨间日更耗时 |
| **4（已完成）** | **首批无登录内测游客态（方案 A）+ 前端 V2 阻塞修复（E1 `guest-beta-auth-and-web-fix`）** | `069_guest_users.sql`（`app.users.is_guest`）+ `POST /v1/auth/guest`（借库前开关与单进程滑动窗口限流、45 天刷新有效期）+ `POST /v1/auth/refresh` 单事务 `FOR UPDATE` 原子轮换 + `require_user` 默认拒绝游客（403）/`require_diagnosis_user` 显式放行诊断与埋点 + `gr-telemetry --include-guests`；前端接入单飞游客态、禁生产 Mock 降级与静态打包、修 `risk_contribution_ratio`/`style_exposure`/`historical` 相关性/`L4`/`profile`/`blindspots`/调仓 `comparison`/回放异常披露、裁剪为诊断专版。全仓离线（4,956 passed）、前端 `lint`+`build`、PG 18 隔离真库 15/15 及前后端双路独立 `code-review` 全部通过；独立登录页/历史抽屉/软删 UI/`/share/:token` 留待下一批（[D-034](DECISIONS.md#d-034)） | 零注册门槛跑通首批小范围 V2 真库内测，同时保持 28 日留存连续性与公测一键切换 |

### 3. 运维与运营准备事项（外测前 / 外测期分阶段推进）

以下事项以腾讯云控制台配置、云端仓外 `/srv/getrich/ops/` 调整及运营合规则备为主，未完成真实生产演练或书面确认前均保持待办状态：

| 阶段 | 事项 | 核心动作与约束 | 详细参考 / 验收门禁 |
| --- | --- | --- | --- |
| **现在（立即可配）** | **基础监控与告警通道（阶段 1）** | 启用腾讯云免费 CVM 基础监控（CPU/内存/磁盘 75%/90%、带宽、Ping 不可达与数据中断事件）；建飞书 `GetRich 运维告警` 群并配双机器人（腾讯云用「自定义关键词」，GetRich 脚本用「签名校验」）；配置 P0 重大故障微信/短信通知；暂不自建监控平台、暂不买高频云拨测 | [V2 指南 §7](../../docs/guides/v2-release-cutover.md#7-监控告警分级与产品运营日报基线运维与运营规划)；实测模拟告警与恢复通知触达 |
| **外测开放前（放真实用户前必做）** | **异地自动加密备份（COSCLI）** | 腾讯云开同地域多 AZ 私有桶（开版本控制 + 生命周期 + 无 `DeleteObject` 最小权限 CAM 子账号），仓外扩展 `/srv/getrich/ops/run-backup.py` 接官方 `coscli`（OpenSSL 流式加密、双 SHA-256、磁盘余量预检 `< 最近 dump × 2.5`、结果核验、幂等与失败补传、飞书告警、失败不毁本地备份） | [V2 指南 §6](../../docs/guides/v2-release-cutover.md#6-异地自动加密备份运维接入方案腾讯云官方-coscli)；完成真实上传、下载解密与 TimescaleDB L3 还原验证 |
| **外测开放前** | **业务告警加固与外部心跳（阶段 2）** | 云端仓外为 `run-health.py` 补状态指纹去重（2～4h 冷却）与恢复通知，接入免费独立外部心跳（Dead Man's Switch，仅 `passed=true` 时 ping，兜底宕机/timer 停跑/业务故障）；核实 `run-v1-daily.py` 与 `run-backup.py` 飞书告警通路；HTTPS 上线后补低成本外部首页与证书有效期探测 | [V2 指南 §7.1–7.3](../../docs/guides/v2-release-cutover.md#71-监控分工与初始阈值)；演练去重、恢复与心跳超时告警 |
| **外测开放前** | **T18 HTTPS 切流 + T5 合规留痕** | ICP 下号后切 `api.<domain>` HTTPS + `APP_ENV=prod`（关公网 `/docs`）、准备 30 日公安备案材料；前端接 `/v1/auth/refresh` 后收紧 `JWT_EXPIRE_MINUTES` 至 30～60 分钟；推进 T5（Tushare/RiceQuant 商用条款书面核实 + 用户隐私与数据清理边界说明） | [backlog.md §1](../../docs/plans/backlog.md#1-线上运行期持续关注项srvgetrich) |
| **外测启动后（第一批用户进入）** | **产品运营日报与留存复盘（阶段 3）** | 建飞书 `GetRich 产品运营` 群，基于 `gr-telemetry` + `gr_tools.notify` 定时推送每日/每周运营汇总卡片（注册漏斗、首诊人数、14/28 日三口径复访率、系统运行摘要）；**严格复用 `gr-telemetry` 口径不另写 SQL**，卡片绝不包含用户真实持仓/联系方式等敏感明细 | [V2 指南 §7.2](../../docs/guides/v2-release-cutover.md#72-飞书双群四级通知与产品运营日报)；与 `gr-telemetry` CLI 输出 100% 一致 |

### 4. 外测跑稳后的下一阶段研发（P2，按业务扩张顺序）

| 顺序 | 模块与任务 | 关键缺口 | 启动前提 |
| --- | --- | --- | --- |
| **1** | **策略 / 选股模块后端收口（T14）** | 补 `admin_import.py` 缺失的 `import_jobs` / `import_job_errors` DDL；拆分 `POST /v1/signals/{code}/execute` 个人跟单与公共 `strategy_trades` 权限边界并统一枚举；`gr-picks` 接 `meta.symbol_map` 回填历史代码别名（[backlog.md §3.2](../../docs/plans/backlog.md#32-策略信号与选股模块gr-api--gr-picks)） | 准备重新对外开放策略/选股入口前必做 |
| **2** | **回测引擎真库适配与撮合修复（T15）** | `PgBarLoader` 补齐 `trading_status`/公司行为/`oi`；修复 `api.py` 先撮合后处理公司行为、`_load_corp_actions()` 吞异常、`execution.py` 允许涨停价买入；补齐 Black-Litterman 量纲回归（[backlog.md §3.1](../../docs/plans/backlog.md#31-回测引擎与作业接口gr-backtest--gr-api)） | 作为内部研究底座或对外提供回测前必做 |
| **3** | **诊断二期深度能力（T19 / C1-C2 / T12）** | 米筐 P6 `calibrated=true`（`v2 + sws_2021` 已于 2026-12-22 完成书面确认、15 年全区间 3,803 日复算验收及 `gr-data` 受控开关落地，待发版至 `etl` 生效）、基准行业主动偏离（日权重口径）、调仓意图核对（`intent_effect_gap`）、用户记忆与大模型解读 | 基准行业偏离与调仓意图核对受外部商务/产品口径阻塞，等外测反馈明确后再排 |

---

## 运行环境与检查约定摘要

- **Python / 工具链**：最低 Python 3.11（开发默认 3.12）；依赖统一用 `uv`；类型检查统一用 `basedpyright`（本地 auto、CI 锁定模式 `CI=true uv run --frozen basedpyright`）；默认 `GETRICH_WORKER_BACKEND=inproc`，CI 默认仅启动 PG（手动 `extra_services` 启 CH/Redis），共用真库测试须标 `xdist_group("shared_pg")`。
- **数据路径与本机环境（2026-11-25 清理后）**：正式历史 raw 位于仓外 `$RAW_PARQUET_ROOT`（[D-028](DECISIONS.md#d-028)）；旧本机 `getrich`（049）库及 11 月份历史中间验证/回补目录已清理，本机保留 `getrich_v1`/`getrich_v2`、11-19 全库冷备 `getrich-current.dump` 及最新验收目录 `/Volumes/myssd/data/getrich-validation/v2-regression-20261125/`。
- **未激活/暂停模块**：`apps/backtest-web` 暂停维护；`packages/gr-agent` 为空占位包。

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
