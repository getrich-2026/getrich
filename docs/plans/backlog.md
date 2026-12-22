# 待决问题与后续工作

面向安排工作的项目维护者。本文只保留未关闭、可落实的实现缺口与待定口径，不是已批准的实施计划，不授权变更 API、schema、依赖或工作库。

基线核对：**2026-12-15**（云端 `/srv/getrich` 已完成 V1→V2.0 升级切流与全链路验收并封版 `v2.0.0`：66 条迁移、`diag-publication-v4` + 全市场回放封存 `pa12-universe-v2`、L3 灾备还原验证；已完成项均从本表移除）。当前运行状态见 [NOTES](../../.agents/brain/NOTES.md)，实现取舍见 [决策记录](../../.agents/brain/DECISIONS.md)，运维操作见 [V1 发布切换指南](../guides/v1-release-cutover.md) 与 [V2 发布切换指南](../guides/v2-release-cutover.md)。

---

## 1. 线上运行期持续关注项（`/srv/getrich`）

V2.0 后端（`v2.0.0`）、晨间 T+1 日更调度（`09:00/12:30/14:15`，`diag-publication-v4` + `pa12-universe-v2`）、长期逻辑备份（`run-backup.py`）、全面健康巡检（`run-health.py`）与 Nginx 公网反向代理均已上线稳定运行；当前保留以下运行期跟进项：

| 待跟进项 | 完成条件与验收门禁 |
| --- | --- |
| **接入续期后收紧 JWT 有效期** | 前端已接通 `/v1/auth/refresh`，待联调验证令牌轮换与续期失败处理后，再将生产环境 `JWT_EXPIRE_MINUTES` 调整为 30～60 分钟。代码默认值仍为 `1440`。停用账号的实时校验按[发布指南](../guides/v2-release-cutover.md)验收。 |
| **异地自动备份接入（腾讯云官方 COSCLI，生产运维配置）** | 米筐授权已确认到期自动续期；方案已明确为**生产运维配置任务**（仓库内不自研 COS API、不引入腾讯云 SDK）：在腾讯云侧完成开桶（同地域多 AZ、版本控制、生命周期、无 `DeleteObject` 最小权限 CAM 子账号），并在生产云服务器仓外 `/srv/getrich/ops/run-backup.py` 原有本地 `pg_dump` 验收流程后扩展 `coscli` 上传（含客户端加密、双 SHA-256 校验、远端结果检查、幂等跳过与失败补传、飞书失败告警，且上传失败不破坏本地有效备份，详见 [V2 发布切换指南 §6](../guides/v2-release-cutover.md#6-异地自动加密备份运维接入方案腾讯云官方-coscli)）。**验收门禁**：完成真实上传、远端核验、下载解密与一次 TimescaleDB L3 还原验证后方可关闭；此前持续定期人工拉回独立副本。 |
| **域名备案后切换正式 `APP_ENV=prod` 与 HTTPS** | 当前联调期为 `APP_ENV=staging` + `STRICT_MODE=true` + HTTP `:8080`；境内域名 ICP 备案完成后，按 `api.<domain>` 签发自动续期 TLS 证书、收紧 `WEB_CORS_ORIGINS` 为正式 HTTPS 域名、切换 `APP_ENV=prod` 并按需屏蔽公网 `/docs` 与 `/openapi.json`。 |
| **混合监控告警与外测运营日报接入（运维/运营配置）** | 已定案混合方案（详见 [V2 发布切换指南 §7](../guides/v2-release-cutover.md#7-监控告警分级与产品运营日报基线运维与运营规划)）：分三阶段推进——① 现在：启用腾讯云 CVM 免费基础监控、Ping 不可达事件告警、建飞书运维群（腾讯云配自定义关键词机器人，GetRich 脚本配签名校验机器人）与 P0 微信/短信通道；② 外测前：在云端仓外补齐 `run-health.py` 状态指纹去重/恢复通知、独立免费外部心跳（Dead Man's Switch）、`run-backup.py` 磁盘绝对余量预检与飞书告警；③ 外测启动后：基于 `gr-telemetry` + `gr_tools.notify` 接入飞书产品运营群日报（复用 T10 口径，不另写 SQL、不含用户敏感明细）。**验收门禁**：完成对应阶段的真实触发、去重/恢复与心跳超时演练后方可关闭。 |

---

## 2. 持仓诊断 V2 后续与二期待决项

> **V2.0 后端一期全量已收敛（2026-12-03）**：`057`～`064`（12 项模型指标、L4 风险分解、DS06/DS07/DS08 全市场回放自动封存 `pa12-universe-v2`、PA-11 Beta、PA-12 组合回放与三只全收益基准、调仓客观对比、M11 定性画像与盲点检查、完整终态冻结、私有 `/report` `InstrumentFactsBlock`、分享边界全面加固、`GET /v1/diagnosis/snapshots`、`DELETE /v1/diagnosis/share/{token}`）均已合入 `dev` 并通过宿主机 PG 18.6 与 Astra 复审。以下为 V2.0 显式延后或跨阶段事项：

范围对照设计仓 [范围决策](../../../getrich-design/governance/scope.md)、[表与接口设计](../../../getrich-design/portfolio-analysis/持仓诊断_表与接口设计.md) 与 [一期数据集清单](../../../getrich-design/data-platform/portfolio-diagnosis-phase1-datasets.md)。

| 未关闭问题 | 下一步与完成条件 |
| --- | --- |
| **米筐 P6 全区间校准（`calibrated=true`）** | **`v2 + sws_2021` 已完成闭环（2026-12-22）**：已取得米筐 5 项书面口径确认并完成 `2011-04-28`～`2026-12-21`（3,803 日）全区间 P6 复算与离群仲裁（见 [米筐 v2 P6 全区间校准验收](../history/2026-12-22-rq-v2-p6-calibration.md)），代码已支持新建 `production v2+sws_2021` `model_run` 准入 `calibrated=true`（不原地改旧 run）。其余模型（`v1`/`v2trd`/`citics_2019`）与 `validation` 保持 `calibrated=false`。 |
| **诊断内测后续** | 内测专版已接入游客、搜索、V2 指标和调仓对比。下批处理独立登录/注册页、历史快照列表抽屉、软删 UI、公开分享页 `/share/:token` 及分享撤销交互。保留 `InstrumentFactsBlock` 展示待办。游客转正式账号与合并不在本批范围。 |
| **基准行业主动偏离（批次 C1/C2）** | C0 补测确认 Tushare `index_weight` 仅月频（命中率 2.86%），米筐 `index_weights_ex` 属日度估算权重口径；待产品确认日权重口径与授权后再立项 C1/C2。 |
| **调仓意图核对、权重建议与数据物理清理（二期）** | `DELETE /v1/diagnosis/snapshots/{id}` 历史快照软删除已完成（`067`）；该能力仅做历史记录软删与分享联动失效，**不等同于隐私数据彻底清除**（保留 `portfolio_snapshot` 行、`diagnosis_run` 缓存与 `app.product_events` 审计）。后续合规级用户隐私物理删除/匿名化清理、回收站/恢复/批量删除，以及 `intent_effect_gap` 调仓意图核对、用户记忆与行为画像、按风险偏好建议权重、可靠退市终值来源及历史任意交易日 PIT 诊断归入后续迭代。 |
| **数据库维护边界** | TimescaleDB 受保护表的 `DROP` / `drop_chunks` / retention 策略、诊断只读专用 DB 角色与通用全量代际发布留待后续阶段单独设计审阅。 |

---

## 3. 其他模块待决项

### 3.1 回测引擎与作业接口（`gr-backtest` / `gr-api`）

| 未关闭问题 | 下一步与完成条件 |
| --- | --- |
| **Black-Litterman 量纲与后验退化** | 按 [D-009](../../.agents/brain/DECISIONS.md#d-009) 确定 `Q` 与 `Ω` 标定口径；补非退化协方差的后验与观点符号回归。 |
| **`PgBarLoader` 未完整适配真库** | `PgBarLoader` 复权因子已切换至 `market.adj_factor_ts`，但仍拒绝 `oi`、未映射 `trading_status`、未接入公司行为表；完成适配前不将真库回测视为已验收（V1 通过 `GETRICH_V1_DIAGNOSIS_ONLY=true` 不对外挂载 `/v1/backtest-*`）。 |
| **撮合顺序与涨停买入边界偏差** | `api.py` 先撮合后处理公司行为且 `_load_corp_actions()` 吞异常；`execution.py` 允许买价等于涨停价。按明确撮合规则修复并补可核算回归。 |

### 3.2 策略／信号与选股模块（`gr-api` / `gr-picks`）

| 未关闭问题 | 下一步与完成条件 |
| --- | --- |
| **管理导入通道缺 `import_jobs` DDL** | `services/admin_import.py` 引用的 `import_jobs` / `import_job_errors` 在 `gr-db` DDL 中未定义（`upsert_strategy` 的 HTML 清洗与长度上限已补齐）；对外开放管理导入前须先定去留并补齐 DDL 与端到端测试。 |
| **信号执行写全局成交流水与枚举不一致** | `POST /v1/signals/{code}/execute` 当前会写入公共 `strategy_trades` 表，需明确个人跟单记录与策略作者公共交易流水的权限边界；同时对齐 `signal.py` 的 `type`/`urgency` 枚举及 `SignalDetail.tsx` 占位字段。 |
| **选股导入历史代码别名回填** | `gr-picks` 当前仅查 `meta.instruments.symbol`，尚未像诊断一样串联 `meta.symbol_map` 合并新旧代码并幂等回填历史 `pick.item.instrument_id`。 |

### 3.3 数据平台与非诊断品种（`gr-data` / `gr-db`）

| 未关闭问题 | 下一步与完成条件 |
| --- | --- |
| **全供应商通用可靠采集协议** | 按 [可靠采集实施计划](gr-data-reliability-implementation-plan.md) 推进通用状态机、quarantine、不可变观察与收据闭环（诊断 V1 与米筐风险已先行建立专用闭环）。 |
| **Tushare 停复牌空响应与日线重复键** | 区分当日尚未发布的 `suspend_d` 空响应与合法无停牌，明确同一证券同一交易日出现冲突日线时的处理规则。 |
| **旧列注释跟进** | 新股无年报重复回查已通过 `068_annual_roe_empty_observation.sql`（14 天冷却 + `--refresh-empty-roe`）收口；`038_fundamental.sql` 与 `039_classify.sql` 的旧占位列注释待通过新注释迁移刷新（严禁改已记账 SQL）。 |
| **ETF 剩余 120 键 `fund_adj` 与填充值溯源** | 364 只 ETF 的 16,132 行米筐观察值已按 `provider_fill_possible=true` 准入，剩余 4 只 ETF 共 120 个交易日因 Tushare `fund_adj` 仍为空暂缓（不默认填 `1`）；ETF 专项研究前另行溯源。 |
| **北交所待核项与期货完整日历** | `ops.tushare_bj_pending` 存量待处理记录与六所期货完整交易日历写入方案留待对应品种开放前专项核实。 |
| **期权多方法表与 Greeks 精度扩展** | 期权正式发布继续关闭（[D-026](../../.agents/brain/DECISIONS.md#d-026)）；后续开放前需审定 `market.option_greeks_1d` 的 `theta`/`vega`/`rho` 扩 `NUMERIC(20,8)` 或新建多方法 `market.rq_option_greeks`、郑商所原生指标口径及 `opt_mins` 分钟权限。 |
| **米筐补充数据集 R1–R10 去重门槛** | `gr_data/config/ricequant.py` 仍要求 `datayes_overlap == 'distinct'`，启用补充 writer 前按 DP-02 同步配置与验收。 |
| **期货／期权跨十年合约查询契约** | 交易所标准代码（如 `SR701`）可能跨十年复用；开放衍生品前须设计按交易所、资产类型及合约月份或 `as_of` 定位唯一 `instrument_id` 的解析入口，禁止永久一对一别名或跨代拼接行情。 |
| **供应商凭证解析统一与米筐配置整理** | 将 `config/pipeline.py::resolve_secret_fields` 收口为从 `Config.environment` 按需读取并同步清理 `license_env`；为 `gr_data/config/` 数值字段显式排除 `bool`、按 `Asia/Shanghai` 取当天日期，并在黄金测试保护下令 `source_units` 不可变。 |
| **存量 DDL 与工具链细节遗留** | 分钟线压缩重灌上限与 chunk 参数、034 `chk_item_option_type` 放行 NULL、回测比率列 `DECIMAL(20,10)` 溢出评估、`app` 外键/`meta` 交易所码 CHECK、`gr-db migrate --dry-run` 记账表建表行为，以及 `datayes`/`ricequant` 列表过滤旧临时文件残留，留待对应模块迭代时收敛。 |
