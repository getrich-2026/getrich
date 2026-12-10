# GetRich 📈

> 现代化、全链路 A 股量化投研与实盘信号平台：数据接入 · 向量化回测 · 实盘信号 · 持仓诊断 · React 19

![Python](https://img.shields.io/badge/Python-3.11+-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-0.115+-009688?logo=fastapi&logoColor=white)
![React](https://img.shields.io/badge/React-19-61DAFB?logo=react&logoColor=black)
![TimescaleDB](https://img.shields.io/badge/TimescaleDB-PostgreSQL-FDB515?logo=postgresql&logoColor=black)
![License](https://img.shields.io/badge/License-MIT-green.svg)

项目主页：<https://getrich-2026.github.io/getrich/> · 开发规则唯一真源：[`AGENTS.md`](AGENTS.md) · 完整文档索引：[`docs/README.md`](docs/README.md)

> **当前版本范围**：多用户持仓诊断后端 API 与 T+1 日更链路已完成 V1（`v1.0.0`）上线，V2.0 RC 已在 `dev` 就绪；主前端 `apps/web` 及回测、选股、实盘信号模块按后续阶段推进。实时进展见 [当前状态](.agents/brain/NOTES.md)，发布与切换见 [V1 指南](docs/guides/v1-release-cutover.md) / [V2 指南](docs/guides/v2-release-cutover.md)。

---

## 快速启动

数据库为**单独部署**的基础设施（模板见 [`deploy/README.md`](deploy/README.md)）。先准备可连的 PostgreSQL（推荐 TimescaleDB）；默认 `GETRICH_WORKER_BACKEND=inproc`，本地启动不需要 Redis 或 ClickHouse。

```bash
# 1. 安装 Python 依赖（uv workspace）
uv sync --frozen --all-packages

# 2. 配置环境变量（填写数据库连接与数据源凭证）
cp .env.example .env

# 3. 执行 PostgreSQL 迁移（如启用 ClickHouse，另跑 --target ch）
uv run gr-db migrate --target pg

# 4. 启动后端 API，并通过 /health 验证存活
uv run uvicorn gr_api.main:app --reload --port 8001
curl http://127.0.0.1:8001/health
```

可选步骤：

```bash
# 抓取并入库行情数据（更多数据源与参数见 packages/gr-data/README.md）
uv run gr-data raw tushare --mode update
uv run gr-data ingest tushare

# 查看持仓诊断最新发布与日更状态
uv run gr-data diagnosis-daily status

# 本地联调主前端（详见 docs/guides/frontend-dev.md）
cd apps/web && cp .env.example .env.local && npm ci && npm run dev
```

---

## 仓库结构

uv workspace 包含 7 个源码包、1 个占位包与 2 个前端应用（目录名 `gr-x` 对应 import 名 `gr_x`，依赖方向与边界约束见 [`AGENTS.md`](AGENTS.md) §1）：

| 包 / 应用 | 职责 |
|---|---|
| `packages/gr-data` | 数据配置、数据库连接、外部数据接入（raw → ingest → PG）与持仓诊断日更 |
| `packages/gr-db` | 全部 DDL 与迁移，数据库结构的唯一真源 |
| `packages/gr-backtest` | 向量化回测引擎（纯库，不含 Web / 实盘 / 调度） |
| `packages/gr-signal` | 实盘信号生产与交易执行 |
| `packages/gr-api` | FastAPI 应用（认证、持仓诊断、回测作业队列、选股与 Celery worker） |
| `packages/gr-factor` | 期权定价与因子分析 |
| `packages/gr-tools` | 环境加载、日志、文件系统、表格读取与格式化（无一方依赖的叶子包） |
| `packages/gr-agent` | 占位包，尚无源码 |
| `apps/web` / `apps/backtest-web` | 主前端（V1 冻结，后续推进） / 旧回测前端（暂停维护） |

---

## 开发检查

```bash
uv run pytest -v                                 # 全量测试
uv run ruff check packages/ scripts/             # 代码 lint
uv run ruff format --check packages/ scripts/    # 格式检查
uv run basedpyright                              # 类型检查（CI 仅拦新增错误）
uv run python scripts/lint_migrations.py         # DDL 安全模式检查
```

完整开发与集成测试命令见 [`AGENTS.md`](AGENTS.md) §6。

---

## 文档导航

完整目录与维护约定见 [docs/README.md](docs/README.md)。

| 场景 | 入口 |
|---|---|
| 开发约束与当前进度 | [项目规则](AGENTS.md) · [当前状态](.agents/brain/NOTES.md) · [决策记录](.agents/brain/DECISIONS.md) |
| 理解后端架构与诊断接口 | [gr_api 后端导读](docs/guides/gr-api-guide.md) · [诊断 API 指南](docs/guides/diagnosis-api.md) |
| 数据抓取、入库与选股导入 | [gr-data 手册](packages/gr-data/README.md) · [选股导入指南](docs/guides/pick-import.md) |
| 线上发布与数据库维护 | [V1 切换](docs/guides/v1-release-cutover.md) · [V2 切换](docs/guides/v2-release-cutover.md) · [数据字典](docs/guides/data-dictionary.md) · [部署模板](deploy/README.md) |
| 主前端本地开发 | [前端开发指南](docs/guides/frontend-dev.md) |
| 查待决问题与后续计划 | [待决问题](docs/plans/backlog.md) |
