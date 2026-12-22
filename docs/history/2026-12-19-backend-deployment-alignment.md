# 持仓诊断 V2：后端部署对齐清单（历史归档）

> **状态：历史归档（2026-12-22）**。清单中 `066`～`069` 迁移（共 70 条）、`cnspell` 覆盖核验、游客内测开关与同源前端静态托管已于 2026-12-21 在云端 `/srv/getrich` 完成上线与端到端验收；长期切流与运维规程以 [V2 发布切换指南](../guides/v2-release-cutover.md) 为准。

读者：负责持仓诊断内测上线、后端部署与前后端联调的维护者。  
用途：记录 PR #34 基线的真实联调结果，以及 report 版本上线前需要核对的环境与数据前置。  
状态：历史联调核对清单（**2026-12-19 Asia/Shanghai** 快照，已完结归档）。  
历史联调基线为 PR #34（`dev@77ab38a`），联调地址已脱敏。PR #35 已合入 `dev@874e58c`。

## 一、PR #34 基线已验证的接口与页面行为

- 8 股真实组合可创建快照并达到 `succeeded`。
- `GET /v1/diagnosis/snapshots/{snapshot_id}/report?user_level=pro&detail=holdings` 返回 200。
- 普通诊断只发起 1 次报告详情请求，逐股／行业风险对照、逐股事实、Instrument Beta、完整区间对比、回放波动率、Top1／Top3／Top5 均按真实响应渲染。
- 调仓推演已在真实浏览器中验证：页面出现 `ComparisonCard` 与“调整后组合 · 诊断报告”，30%／10% 权重、TopN、风险贡献等均刷新。

### 调仓快照模型的准确口径

`RebalanceMode` 通过一次请求提交 `plans: [before, after]`，生成 **一个调仓快照**；该快照内部包含 before／after 两个 plan。页面对这个快照请求一次 `/report`，并以 `planId="after"` 展示调整后报告，不是为 before／after 各创建一个快照、各请求一次报告。

当轮网络记录中的两次报告请求分别来自普通诊断和调仓推演。下列代号覆盖各轮联调留存的三个快照。

- `diagnosis-1`：首次普通诊断。
- `diagnosis-2`：第二轮普通诊断。
- `rebalance`：一个调仓快照，内部包含 before／after 两个 plan。

## 二、上线前部署与配置核对

### 1. 所有当前版本部署必做前置

- 先按 [V2 发布切换指南](../guides/v2-release-cutover.md) 备份并预检迁移。历史封版已有 66 条，依次补齐 `066_telemetry_events.sql`、`067_diag_snapshot_soft_delete.sql`、`068_annual_roe_empty_observation.sql`、`069_guest_users.sql`。核对 `ops.schema_migrations` 共 70 条后再切换 API 和报表。
- 游客开关关闭时同样需要 `066`–`069`。`deps.py` 校验正式账号时也读取 `app.users.is_guest`，前端埋点和服务端 `diagnosis.report_viewed` 依赖 `066`。
- 检查 `meta.stock_profile.cnspell` 覆盖率和回填任务，用拼音缩写验收搜索结果。
- 部署支持令牌轮换的 API。诊断与埋点使用 `require_diagnosis_user`。仅在受控反向代理后按实际拓扑启用 `GETRICH_TRUST_PROXY_HEADERS`，核对限流所用客户端 IP。

### 2. 游客内测与非游客模式配置

PR #34 联调时（2026-12-19），`POST /v1/auth/guest` 返回 404，空白会话无法启用持仓输入。当时线上 OpenAPI 仅列出登录、注册和刷新接口。

两种模式均设置 `GETRICH_ALLOW_MOCK_AUTH=false`（模拟认证与游客认证互斥）、`GETRICH_V1_DIAGNOSIS_ONLY=true`，前端以 `VITE_DIAGNOSIS_ONLY=true` 构建。

| 模式 | 后端配置并重启 | 前端重新构建 | 验收 |
| --- | --- | --- | --- |
| 游客内测 | `GETRICH_ALLOW_GUEST_AUTH=true` | `VITE_AUTH_MODE=guest` | 清空浏览器会话后确认游客创建、续期、搜索、创建快照、读取结果与报告、埋点成功。游客访问其他受保护业务接口应被拒绝。 |
| 非游客 | `GETRICH_ALLOW_GUEST_AUTH=false` | `VITE_AUTH_MODE=login` | 切换前确认正式登录入口与测试账号可用。新建游客应返回 403，存量游客访问和续期应返回 401。正式账号须能登录、续期、搜索、提交诊断并读取结果与报告。 |

支持 Web Locks 的浏览器会在标签页间串行处理会话写入。无 Web Locks 时，写入和清理前会复核令牌，只能缩小并发覆盖窗口，无法保证原子比较与交换。

### 3. 联调账号不得污染运营统计

专用联调账号（代号 `internal-test-user`） 在上线 `066_telemetry_events.sql` 后应标记 `is_internal=TRUE`，或纳入等效内部账号清单，避免污染 T10 注册、复访与复用统计。

### 4. 本地代理与 CORS

**2026-12-19 联调时实测**

- 当时 `7101` 预览的 Vite 默认代理指向 `http://127.0.0.1:8001`，该端口无服务，因此 `/v1/auth/guest` 经代理返回 502。
- 真后端联调使用临时同源代理，验证结束后已停止；它不会自动修复其他预览进程。
- 以 `Origin: http://127.0.0.1:7100` 预检 `POST /v1/auth/guest` 返回 400 `Disallowed CORS origin`；当时未修改后端 CORS。

**处理口径**

- 本地后端联调：在本机 `8001` 启动与当前前端契约一致的 gr-api。
- 直接联调远端：使用受控代理目标配置，或在部署环境使用同源反向代理；不要把临时验证脚本当作长期配置。
- 非生产环境如需浏览器直连，只按明确白名单放行实际开发来源（协议、主机、端口）；生产优先同源部署，不为本地联调放宽生产 CORS。

### 5. 健康检查路径

2026-12-19 联调时，`GET /health` 返回 200，`GET /v1/health` 返回 404。运维脚本、发布文档与联调记录应以当前实际服务复核结果为准；若外部系统固定依赖 `/v1/health`，再由后端显式增加兼容路由。

## 三、诊断专版菜单说明

当前 V2 内测专版只显示“持仓诊断”是预期行为，不是菜单丢失：

- `App.tsx` 中 `VITE_DIAGNOSIS_ONLY` 未显式设为 `false` 时默认开启诊断专版。
- `SideNav.tsx` 在该模式下只保留 `/portfolio-diagnosis`，其他信号、策略、知识库路由也不注册。
- 如确需恢复完整旧菜单，可在开发环境显式设置 `VITE_DIAGNOSIS_ONLY=false` 后重启预览；这与后端代理 502 是两个独立问题。

## 四、联调数据留存与隐私边界

2026-12-19 联调时线上尚未提供快照删除接口，上述专用联调账号及快照保留供后端核对或后续受控清理。部署 `067` 后是否可删除，以实际线上版本复验为准。

本清单不记录账号密码、访问令牌、刷新令牌或数据库凭证。
