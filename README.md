# Agent Platform（独立多 Agent 管理与执行平台）

面向商业化售卖与自用的独立多 Agent 执行平台（方案 A：Python 3.12 + FastAPI 起步）。
首个内置垂直样板为 **电商客服 Agent**（可交付 Open API + 抖店飞鸽接入骨架），身份与商业化通过 **Ory Hydra OIDC** 与 **`go-blade` 极薄 Go Fulfillment Bridge** 复用现有商城体系。

## 核心能力边界

- **Python 侧纯执行**：不耦合 Nacos / Hydra OAuth2 RPC 治理；由 `go-blade` 极薄 Go Bridge 转发 `fulfillment.v1` 请求至 `/internal/fulfillment/*`（HMAC-SHA256 防重放验签 + `(blade_tenant_id, fulfillment_id)` 幂等状态机）。
- **双模计费严格隔离**：
  - **Hosted（平台托管点数）**：支持月度套餐赠点（优先扣减）与永久点数加油包，余额耗尽按配置优雅降级转人工。
  - **BYOK（自带模型密钥订阅）**：客户密钥经 **AES-256-GCM** 加密存储，校验有效订阅期内直连客户模型，扣点为 `0` 且**绝不回退消耗平台托管密钥**。
- **可交付 Open API v1**：`POST /v1/agents/{agent_id}/chat` 支持同步 JSON 与标准 SSE 流式事件（`status` / `tool_call` / `delta` / `suggestion` / `handoff` / `done`）；外部 Webhook Tool 硬注入 `X-End-User-Id` 防止提示词注入越权查单。
- **电商客服硬护栏**：内置导流私域拦截、未经授权的免单/赔付承诺拦截、轻量情绪识别与连续负面轮次自动转人工、6 秒超时熔断保 3 分钟响应率。
- **抖店飞鸽接入骨架**：`POST /webhooks/douyin/feige` 验签 + `msg_id` 幂等去重 + 200ms 快速 ACK 落 ARQ 异步队列，支持 `auto` / `copilot` / `night_auto` 三种接待模式。

## 快速开始（本地开发与测试）

```powershell
# 1. 安装依赖（推荐使用 uv）
uv sync

# 2. 运行全量单元测试与集成测试（零外部依赖，自动使用内存 SQLite 与 Mock 模型）
uv run pytest

# 3. 代码规范检查
uv run ruff check .

# 4. 启动本地 PostgreSQL(pgvector) + Redis
docker compose -f deploy/docker-compose.yml up -d postgres redis

# 5. 执行数据库迁移
Copy-Item .env.example .env
# 按需将 .env 中的 DATABASE_URL 端口调整为 5433（与 compose 端口映射对齐）
uv run alembic upgrade head

# 6. 启动 API 服务与 ARQ Worker
uv run uvicorn apps.api.main:create_app --factory --reload --port 8088
uv run arq apps.worker.main.WorkerSettings
```

## 目录导航

- `apps/api/`：FastAPI 应用与路由（`health`、`internal_fulfillment`、`open_v1`、`console`、`webhooks_douyin`）
- `apps/worker/`：ARQ 异步 Worker（抖店消息消费、定时 Token 续期）
- `core/`：平台 6 大公共底座（`tenancy`、`billing`、`model_gateway`、`knowledge`、`tools`、`guardrails`、`runtime`）
- `channels/`：统一渠道适配器（`openapi`、`douyin_feige`）
- `agents/`：可插拔垂直 Agent 模板（`ecommerce_cs` 为 1 号样板，`_template` 为后续扩张脚手架）
- `alembic/`：PostgreSQL 16 + `pgvector` 增量数据库迁移
