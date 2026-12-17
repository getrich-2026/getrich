# 持仓诊断 API 调用指南

> - **读者**：后端接口调用方、前端接入者与维护者
> - **状态**：现行（2026-12-16 核对源码与契约）
> - **真源**：字段类型、可空性与枚举以 `/openapi.json`、[请求模型](../../packages/gr-api/src/gr_api/schemas/diagnosis.py) 和 [响应模型](../../packages/gr-api/src/gr_api/schemas/diagnosis_response.py) 为准

### 当前版本状态

| 环境 / 分支 | 迁移基线 | 发布契约与口径 | 模型准入与核心能力 | 运维入口 |
|---|---|---|---|---|
| **V1 线上准生产**（`v1.0.0`） | 57 条（`000`～`056`） | `diag-publication-v3`；`v1-model-20261031` | 7 项模型指标（基础 3 项 + RC/MRC/L3）+ SW2021 行业 + 年度 ROE；`calibrated=false`；前端独立冻结 | [V1 发布切换指南](v1-release-cutover.md) |
| **V2 `dev` 分支** | 70 条（`000`～`069`） | `diag-publication-v4` + `pa12-universe-v2`；`v2-full-20261201`；`PAYLOAD_SCHEMA_VERSION="7.6"` | 12 项模型指标（新增 L4、16 维风格暴露、模型相关性）+ 调仓对比 + 全市场回放/同期基准对比/Beta + 盲点/画像 + 快照列表/软删除/分享撤销 + T10 埋点上报与内测游客隔离 | [V2 发布切换指南](v2-release-cutover.md) |

---

## 1. 端点总览与调用流程

所有诊断端点统一挂载在 `/v1/diagnosis`（无 `/api` 段）。除 `GET /share/{token}/report` 按分享凭证访问外，**全部端点要求有效 JWT，内测可使用游客凭证**。

```mermaid
sequenceDiagram
    participant Client as 调用方
    participant Auth as /v1/auth
    participant Diag as /v1/diagnosis

    Client->>Auth: POST /login 或内测 POST /guest (获取令牌对)
    Client->>Diag: GET /options (查最新日期、版本与准入指标)
    opt 持仓录入辅助
        Client->>Diag: GET /instruments/search?q=600519
    end
    Client->>Diag: POST /snapshots (UUIDv4 Idempotency-Key)
    Diag-->>Client: 201 新建 / 200 幂等重放 (含 snapshot_id 与 links)

    Client->>Diag: GET /snapshots/{id}/result (全量结构化指标)
    opt 用户提交成功后首次展示报告
        Client->>Diag: GET /snapshots/{id}/report?user_level=pro
    end
    opt 按需读取数据质量
        Client->>Diag: GET /snapshots/{id}/data-quality (降级与披露)
    end

    opt 按需扩展操作
        Client->>Diag: POST /snapshots/{id}/recompute (原持仓调参数重算)
        Client->>Diag: POST /snapshots/{id}/share (生成公开脱敏分享)
        Client->>Diag: DELETE /share/{token} (撤销分享)
        Client->>Diag: DELETE /snapshots/{id} (软删历史快照并联动撤销分享)
    end
```

### 端点速查表

| 方法与路径（相对 `/v1/diagnosis`） | 鉴权 | 核心用途与关键参数 |
|---|---|---|
| `GET /options` | JWT | 查询最新有效发布的日期、版本、`declared_metrics`、`industry_schemes`、`benchmarks` 与 $O(1)$ `replay` 摘要（不透传内部清单哈希） |
| `GET /instruments/search` | JWT | 持仓录入模糊搜索在市沪深 A 股（`q` 最多 64 字符，`limit` 1～50） |
| `GET /spec-versions` / `/spec-versions/current` | JWT | 查询口径版本列表或当前生效口径及阈值参数 |
| `POST /snapshots` | JWT | 同步提交 1～5 个方案（每方案最多 100 原始行），新建返 `201`，同键同体返 `200` |
| `POST /snapshots/{id}/recompute` | JWT（归属） | 保持原持仓不变，仅修改 `options` 创建新快照；原版本失效返 `409` |
| `GET /snapshots` | JWT | 分页列出当前用户未删除的历史快照元数据（`page`、`page_size` 默认 20/上限 100，`limit` 优先） |
| `DELETE /snapshots/{id}` | JWT（归属） | 软删除历史快照并在同事务内撤销全部关联有效分享（幂等返回首次 `deleted_at`，响应仅含 `snapshot_id` 与 `deleted_at`） |
| `GET /snapshots/{id}/result` | JWT（归属） | 读取全量结构化计算结果（终态 `200`，未来异步处理中预留 `202`） |
| `GET /snapshots/{id}/report` | JWT（归属） | 读取渲染报告；支持 `user_level=retail\|pro` 与 `detail=holdings`（挂载仓位/风险贡献对照） |
| `GET /snapshots/{id}/data-quality` | JWT（归属） | 单独读取缺失、降级明细与强制披露 |
| `GET /snapshots/{id}/stream` | JWT（归属） | 晚订阅 SSE：终态返 `200` 依次发 `meta(0)` 与完整 `complete(1)`；`pending`/`running` 返 `202` 与 `Retry-After: 1` 引导轮询 `/result` |
| `POST /snapshots/{id}/share` | JWT（归属） | 为快照创建分享 token（返 `201`） |
| `GET /share/{token}/report` | 公开 token | 经双层白名单脱敏的公开报告（`Cache-Control: no-store`，剥离持仓与个股标识） |
| `DELETE /share/{token}` | JWT（归属） | 撤销分享 token（幂等返回首次 `revoked_at`），撤销后公开访问立即返 `404` |

---

## 2. 认证、信封与快速调用

### 无登录内测与 T10

`POST /v1/auth/guest` 无需请求体。启用后返回 `200`，标准信封的 `data` 包含 `access_token`、`refresh_token`、`token_type=bearer` 和 `user.{id,name,is_guest}`。游客没有密码登录凭据，签发不产生注册或登录事件。签发和续期成功均返回 `Cache-Control: no-store`。

| 条件 | 新建游客 | 现有游客 JWT 与续期 |
|---|---|---|
| 开关开启 | 每 IP 每小时默认 10 次，超限返回 429 和 `Retry-After` 秒数 | 活跃游客可用诊断和 `POST /v1/telemetry/events`，其他账号权限返回 403 |
| 开关关闭（默认） | 403 | 401 |
| 账号停用 | 不影响新账号的开关规则 | 401 |

游客刷新凭证默认 45 天，正式账号默认 168 小时。每次成功续期会撤销该账号原有刷新凭证，同一旧凭证并发续期只有一次成功。浏览器并发请求共用一次恢复，收到 401 最多重放一次，保留请求体与原幂等键。网络异常、超时或 503 时保留凭证。仅游客续期明确失效且仍在内测模式时允许重新建游客，正式账号须重新登录。清除浏览器存储或更换设备会产生新的游客身份。

工作台按会话去重上报 `diagnosis.entry_viewed`、`diagnosis.input_started`。主动提交后的 `succeeded` 或 `partially_succeeded` 首次展示时，按快照调用一次 `/report` 记录查看。调仓两方案共享一次查看，失败不阻断 `/result`。仅开发模式下显式设置 `VITE_DIAGNOSIS_MOCK=1` 可使用本地演示，跳过真实游客和埋点请求。

`uv run gr-telemetry report --days 30` 默认排除内部账号和游客。内测加 `--include-guests`，内部账号另用 `--include-internal`。JSON 中 `excluded_internal_users` 先计内部排除数，`excluded_guest_users` 仅计其余账号中额外排除的游客，`include_guests=true` 时为零。两项均按全库当前标记统计。匿名 `diagnosis.share_viewed` 按分享者的两项标记过滤，归属缺失保留，事件的 `user_id` 仍为空，不计分享者复访。

### 认证与安全边界

- **登录与续期**：调用 `POST /v1/auth/login` 获取 `access_token`（放入 `Authorization: Bearer <TOKEN>`）；续期调用 `POST /v1/auth/refresh` 提交 `{"refresh_token": "..."}`，成功后前端**同时替换**新 `access_token` 与轮换后的 `refresh_token`。
- **账号状态**。每个携带 Bearer 的受保护请求在验签和校验用户 UUID 后，通过独立短连接一次查询 `app.users` 的 `is_active` 与 `is_guest`，归还连接后再读取业务数据。空 Bearer、无效令牌、账号不存在或停用均返回 `401 unauthorized`。停用提交后，新进入认证的请求立即被拒绝，已通过认证的请求可完成。重新启用后，尚未过期的访问令牌仍可使用。
- **SSE 开流前认证**。`GET /snapshots/{id}/stream` 在发送事件前完成校验。认证失败返回 JSON `401`，认证服务不可用返回 JSON `503`。已建立的流不会因停用强制断开，重连时重新校验。
- **分享与撤销**。`GET /share/{token}/report` 只校验分享凭证并要求目标快照未被软删除，即使附带失效或停用账号的 JWT 也不查询用户状态。停用不会自动撤销已发出的分享链接。如需一并撤销，请在停用前由所有者调用受登录保护的 `DELETE /share/{token}` 或 `DELETE /snapshots/{id}`。
- **历史快照软删除与隐私边界（`DELETE /snapshots/{id}`）**：
  - **并发与幂等**：删除在事务内持快照排他行锁（`FOR UPDATE`），与 `POST /snapshots/{id}/share`、`POST /snapshots/{id}/recompute` 的共享行锁（`FOR SHARE`）严格互斥。先删则并发创建分享/重算返回 `404`；先建分享则删除事务将其一并撤销；先重算生成的派生快照独立保留。本人重复调用 `DELETE` 幂等返回 `200` 与首次 `deleted_at`。
  - **旧幂等键不复活**：重用已删快照的 `Idempotency-Key` 提交时，同键异体仍返 `409`，同键同体返 `404`（不复活已删记录）；使用新幂等键或不传幂等键再次提交同持仓正常新建快照。
  - **留存与隐私清除边界**：本接口仅作**历史诊断记录软删除**（写 `deleted_at` 并隐藏列表/详情及撤销分享），**不等同于用户隐私数据彻底清除**。底层 `diag.portfolio_snapshot`、`diag.diagnosis_run`（无用户维度的跨用户计算缓存）与 `app.product_events`（T10 统计审计真源，且联动撤销分享不计为用户主动撤销）均予保留。回收站、恢复、批量删除及合规级隐私彻底物理清理留待后续专项设计。
- **生产约束**：正式环境保持 `GETRICH_ALLOW_MOCK_AUTH=false`；`APP_ENV=staging|prod` 必须配置非默认 `JWT_SECRET` 与非通配 `WEB_CORS_ORIGINS`（`prod` 拒绝 `localhost`/`127.0.0.1`/`::1`）。所有正常与错误响应均携带 4 项安全头（`CSP`、`X-Frame-Options`、`X-Content-Type-Options`、`Referrer-Policy`）。
- **响应信封差异**：
  - 成功：`{"code": 0, "message": "success", "data": ..., "timestamp": ..., "request_id": "..."}`。
  - 诊断整单错误（4xx/5xx）：`{"request_id": "...", "error": {"code": "...", "message": "...", "retryable": false, "issues": [{"path": "/plans/0/holdings/2/symbol", ...}]}}`，与响应头 `X-Request-Id` 严格一致。

### 幂等、多方案与重算规则

- **`Idempotency-Key` 须为 UUIDv4**：同用户同键同体返回 `200` 与原快照；同键异体返回 `409`。调仓或改权重须提交新的完整组合与新幂等键。
- **同版本多方案对比**：在同一请求的 `plans` 中传入 2～5 个不同 `plan_id` 的完整方案，一次请求固定同一发布版本（`data_fingerprint`）。
- **重算边界（`POST /snapshots/{id}/recompute`）**：只复制原持仓改 `options`，不能替换持仓。原发布失效返回 `409 BASE_DATA_VERSION_UNAVAILABLE`（绝不用最新数据冒充原版本）。V2 在有效版本且 `replay_start` 不变时修改 `stats_window` 或基准，直接按 `plan_index` 复用已固化的 `replay_state`（零次重读回放数据）。

### 快速调用示例（curl + jq）

```bash
export BASE_URL='https://YOUR_API_HOST'
export TOKEN_A='YOUR_ACCESS_TOKEN'

cat > portfolio.json <<'JSON'
{
  "plans": [{
    "plan_id": "demo",
    "holdings": [
      {"symbol": "600519.SH", "weight": "0.4"},
      {"symbol": "600036.SH", "weight": "0.35"},
      {"symbol": "000333.SZ", "weight": "0.25"}
    ]
  }]
}
JSON

# 1. 提交诊断（同步完成，新建返 201）
curl --fail-with-body --silent --show-error \
  "$BASE_URL/v1/diagnosis/snapshots" \
  -H "Authorization: Bearer $TOKEN_A" \
  -H 'Content-Type: application/json' \
  -H "Idempotency-Key: $(python3 -c 'import uuid; print(uuid.uuid4())')" \
  --data-binary @portfolio.json > created.json

# 2. 按返回 snapshot_id 读取结果
SNAPSHOT_ID=$(jq -r '.data.snapshot_id' created.json)
curl --fail-with-body --silent --show-error \
  "$BASE_URL/v1/diagnosis/snapshots/$SNAPSHOT_ID/result" \
  -H "Authorization: Bearer $TOKEN_A" \
  | jq '.data | {as_of_date, data_fingerprint, run_status, publication: .publication.declared_metrics}'
```

> 响应结构核心层级：`data.{as_of_date, data_fingerprint, run_status, publication, plans[], comparison, data_quality}`；每个 `plan` 下分 `input`、`section_a`（构成与个股事实）、`section_b`（模型风险）、`section_c`（历史回放与同期对比）、`section_d`（相关性）、`blindspots` / `profile`（V2）。

---

## 3. V1 与 V2 指标范围、单位与专题端点

### V1 vs V2 指标准入对照

`calibrated=false` 时，已准入的模型风险指标状态为 `degraded`（`reason_code="not_calibrated"`），表示单日源值与单位核验通过、全区间校准尚未完成。可用指标始终以实时 `/v1/diagnosis/options` 的 `declared_metrics` 为准。

| 模块 | V1 线上（`v3`，7 项模型指标） | V2 `dev`（`v4`，12 项模型指标 + 全市场回放） |
|---|---|---|
| **A 区：构成与个股事实** | Top1/3/5、HHI、L1/L2、SW2021 一级行业分布、市值/PB 分布、年度加权平均 ROE | 同 V1；私有报告新增 `detail=holdings` 仓位与风险贡献对照、`kind="instrument"` 附 `instrument_facts` |
| **B 区：前瞻模型风险** | `annual_variance`、`volatility.forward`、`daily_prediction_volatility`、`risk_contribution`、`risk_contribution_ratio`、`marginal_risk_contribution`、`l3_effective_count` | 在 V1 基础上新增 `l4_effective_count`、`l4_market_source_share`、`l4_largest_source`、`style_exposure`（16 维）、`model_correlation`；补齐逐股/组合 Beta |
| **C 区：历史回放与基准** | 未开放（`unavailable`） | 开放 `pa12-universe-v2` 买入持有回放（`replay_chart`、历史波动、组合 Beta、回撤、VaR/CVaR）与 `period_comparison`（同期全收益基准累计收益对照） |
| **D 区：相关性** | 历史相关性（`by_method.historical`） | 历史相关性 + 前瞻模型相关性（`by_method.forward`） |
| **组合对比与定性** | 不输出调仓对比、盲点与画像 | 开放双方案调仓对比（`rebalance_holding`/`rebalance_amount`）、盲点命中与组合画像 |

### 关键字段路径与单位约定

下表路径均相对成功信封 `data`；`A`/`B`/`C`/`D` 分别代表 `plans[].section_{a,b,c,d}.value`。

| 路径 | 单位与类型 | 口径与展示红线 |
|---|---|---|
| `A.topn` / `A.lookthrough_coverage` | 小数份额 | 展示百分比时乘 `100`；原输入与 `calculation_holdings` 分离，不覆盖原份额 |
| `A.industry_distribution` / `industry_labels` | 小数权重 / 代码→中文名 | SW2021 一级行业，按 `in_date <= as_of_date < out_date` 取数；旧 7.1 快照补空对象/`null` 不代表真实行业 |
| `A.instrument_facts.value.<id>.total_mv_yi` / `pb` / `roe` | 亿元 / 倍数 / 小数 | 总市值已换算亿元**禁止再换算**；ROE 只取最近完整年报（`roe_report_year`/`roe_ann_date`），不回退单季/TTM，缺失不补 `0` |
| `B.annual_variance` | 年化小数方差 | **不做百分比转换**；库内 `pct2_annual` 除 `10000` 还原年化方差，仅除 `252` 一次得日方差 |
| `B.volatility.by_method.forward` / `daily_prediction_volatility` | 小数波动率 | 展示百分比乘 `100` |
| `B.risk_contribution` / `risk_contribution_ratio` / `marginal_risk_contribution` | 年化波动率贡献 / 占比 / 边际贡献 | 设 $\sigma=\sqrt{w^\top \Sigma w}$，则 $RC_i = w_i(\Sigma w)_i/\sigma$，**$\sum RC_i = \sigma$（不是方差）**；$L_3 = 1/\sum (RC_i/\sigma)^2$，有负贡献时不可直读为独立股数 |
| `B.l4_effective_count` / `l4_market_source_share` / `l4_largest_source` | 数值 / 小数占比 / 来源对象 | L4 衡量正交风险源方差集中度，数值越大不代表越分散。最大来源读取 `value.share`，分别标明正交因子和个股特质源 |
| `B.risk_contribution_ratio` / `C.return_attribution` / `D.style_exposure` | 带符号百分比 / 带符号百分比 / 带符号数值 | 保留负值，不对正值重新归一化。风格暴露不乘 100，不补维度。不可用时显示原因 |
| `C.replay.value` | 日期与小数份额 | `truncated_at` 是最后可靠净值日，配合 `termination_reason` 展示。未买入预留现金读取 `unexecuted[].amount_share`，持股比例还受应收分红影响 |
| `comparison.value.pairs[]` | 后减前 | 权重、波动率、回撤和 `marginal_impact` 用百分点，HHI、L2～L4 和 Beta 用数值差，`overlap_with_new` 用带符号余弦相似度。仅展示已有的 `intent_effect_gap` |
| `C.period_comparison`（V2，`7.6`） | 小数累计收益与百分点差 | 统计窗 $[S, E]$ 内组合 `NAV(E)/NAV(S)-1` 对照全收益基准 $\prod_{S<d\le E}(1+r_d)-1$；基准缺失或失配时仍独立展示组合净值与回撤 |
| `D.correlation` / `avg_pairwise_correlation` | 相关系数（`[-1, 1]`） | 矩阵轴按 `instrument_ids` 对齐，不做百分比转换。矩阵、均值和高相关对共用同一方法，主口径不可用时标注历史口径 |
| `data_quality.plans[]` | 覆盖率小数 + `issues[]` | `issues[].paths` 指向结果 JSON 路径；`forced_disclosures` 必须原样展示 |

### 专题端点要点

- **私有仓位-风险对照（`GET /report?detail=holdings`）**：在 `{plan_id}:risk` 首位挂载 `holding_risk_comparison`（`stocks`/`industries` 三态对象），输出 `capital_weight`、`risk_share` 与 `risk_share_minus_weight`（按未舍入值降序）；仅消费冻结快照，不重算，要求完整覆盖且逐股风险份额在 `1e-4` 容差内合计为 100%。
- **公开分享白名单（`GET /share/{token}/report`）**：经 `project_shared_report` 双层白名单投影，仅保留组合级统计、同期组合/基准收益与 `disclosures`；严格剥离 `instrument`、`holdings`、`holding_risk_comparison`、`correlation_matrix` 及任何股票代码/名称/`instrument_id`。
- **历史快照列表（`GET /snapshots`）**：按 `created_at DESC, snapshot_id DESC` 分页返回当前用户快照元数据与各方案 `holding_count`；V1 存量 `status IS NULL` 快照按最新 run 动态派生状态。
- **标的模糊搜索（`GET /instruments/search`）**：只查在市沪深 A 股个股（排除 B 股、退市、北交所），自动转义 SQL `LIKE` 通配符，按「代码精确 → 代码前缀 → 名称前缀 → 子串匹配」排序，空白查询不查库直接返回 `[]`。

---

## 4. 状态判定、错误码与缺失降级

### 终态状态机与展示红线

```mermaid
flowchart TD
    Req["收到请求"] --> Auth{"JWT / 归属 / 参数合法?"}
    Auth -- "否" --> E4xx["401 / 403 / 404 / 409 / 422 (ErrorResponse)"]
    Auth -- "是" --> Pub{"最新有效发布就绪且 lag <= 1?"}
    Pub -- "否 (新建/options)" --> E503["503 data_unavailable (不回退旧日期)"]
    Pub -- "是" --> Calc["同步计算 / 读取冻结终态"]
    Calc --> Term{"HTTP 200/201 + run_status"}
    Term -- "全部适用项通过 (含 degraded)" --> S1["succeeded (V2 正常完成)"]
    Term -- "部分区块/指标缺口 (含 V1 未开 C 区)" --> S2["partially_succeeded (终态, 停止轮询)"]
    Term -- "全部方案计算失败" --> S3["failed (业务失败, 仍为 HTTP 200)"]
```

- **区块态与指标态分开判断**：区块 `ready` 只表示组装完成，仍须逐项检查指标的 `ok` / `degraded` / `unavailable`。**`unavailable` 无 `value`，前端严禁渲染为 `0`**。
- **完整组合铁律（不做子集重归一化）**：正权重标的无法解析、不在清单或缺风险输入时，保留原份额并写入 `data_quality` 与 `model_coverage`，整套模型风险置为 `unavailable`（例如 80% 茅台 + 20% 未知代码，返回 `covered_weight="0.8"`，绝不按茅台 100% 算风险）。

### HTTP 错误与边界契约

| 状态码 | 典型触发场景 | 客户端处理建议 |
|---|---|---|
| `202` | 预留异步处理中（含 `/stream` 读到 `pending`/`running`），带 `Retry-After: 1` | 仅遇到 `pending`/`running` 时按 `Retry-After` 轮询 `/result`；遇任意终态即停 |
| `401` | 未登录、令牌无效或账号不可用 | 访问令牌过期先续期。续期也返回 `401` 时清除失效令牌，正式账号须重新登录，内测游客可重新申请 |
| `403` | 访问他人快照、重算或撤销他人分享 | 提示无权限 |
| `404` | 快照或分享 token 不存在、分享已撤销（`share token revoked`） | 停止重试 |
| `409` | 同幂等键异体；或重算所依赖的原发布版本已失效（`BASE_DATA_VERSION_UNAVAILABLE`） | 换新幂等键；或基于最新数据新建快照（旧快照仍可读） |
| `422` | 权重非法、超 100 行 / 5 方案、ETF/北交所/退市等范围外资产、日期越界、请求未准入指标 | 按 `error.issues[].path` 定位到具体输入字段提示用户修正 |
| `503` | 认证连接池或状态查询不可用，含私有历史快照读取。响应为 `data_unavailable`，`retryable=true`，消息为 `authentication service unavailable` | 保留登录状态，稍后重试 |
| `503` | 最新发布失效、滞后超过 1 个已收盘交易日、日历不完整或发布读取关闭 | 提示数据暂不可用；历史快照读取不受此拦截 |

---

## 5. 两阶段日更与开发验证入口（运维速查）

日常数据发布通过 `gr-data diagnosis-daily` 执行两阶段原子流（V1 为 `v3`，V2 为 `v4` + 自动全市场回放封存）：

```mermaid
flowchart LR
    Probe["probe / --probe-upstream (零写探测米筐 v2 exposure)"] -- "未就绪" --> Wait["记 pending_upstream, 退出 0 (不锁停)"]
    Probe -- "已就绪" --> A["阶段 A: prepare (只读 PG, 采集+归一化+校验, 写 prepared.json)"]
    A --> B["阶段 B: apply (排他屏障内单事务入库+收据+发布)"]
    B -- "失败" --> RB["整笔回滚, 旧发布保持有效"]
    B -- "成功" --> Pub["原子切换最新有效发布"]
```

```bash
# 轻量探测目标日米筐 v2 暴露是否就绪（不耗批量配额）
uv run gr-data diagnosis-daily probe --day 2026-11-20
# 阶段 A（只读 PG，V2 可附加 --replay-bundle）与阶段 B（单事务原子发布）
uv run gr-data diagnosis-daily prepare --day 2026-11-20 --artifact <ARTIFACT_DIR>
uv run gr-data diagnosis-daily apply --artifact <ARTIFACT_DIR>
# 自动逐交易日推进（线上安排在 T+1 09:00 / 12:30 / 14:15，早于 15:00 新鲜度日界）
uv run gr-data diagnosis-daily run --probe-upstream
uv run gr-data diagnosis-daily status
```

- **本地 V2 回放只读验算入口**（指向隔离 V2 库）：
  ```bash
  PG_DB=getrich_v2 uv run gr-data benchmark-import \
    --prices "$RAW_SAMPLE/index_daily_H00300.CSI.parquet" --calendar "$RAW_SAMPLE/trade_cal_SSE.parquet"
  PG_DB=getrich_v2 uv run python -m gr_api.replay_cli \
    --start 2025-11-17 --end 2026-11-16 \
    --holding 000001.SZ=0.4 --holding 600000.SH=0.3 --holding 600519.SH=0.3
  ```
- **上线部署、切换窗口、版本锁与回退**：详见 [V1 发布切换指南](v1-release-cutover.md)、[V2 发布切换指南](v2-release-cutover.md) 与 [工程与业务关键点备忘](review-key-points.md)；历史验收流水见 [2026-11 阶段里程碑归档](../history/2026-11-milestones-archive.md)。
- **实现入口**：[路由层](../../packages/gr-api/src/gr_api/routers/diagnosis.py) · [业务服务](../../packages/gr-api/src/gr_api/services/diagnosis.py) · [固定版本读取](../../packages/gr-api/src/gr_api/services/diagnosis_publication.py) · [范围门禁](../../packages/gr-api/src/gr_api/services/diagnosis_scope.py) · [发布与收据](../../packages/gr-data/src/gr_data/diagnostic_publication.py)
