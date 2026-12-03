# AGENTS.md - agent-platform 工程规范与 Agent 协作指南

本文件适用于 `agent-platform` 仓库根目录及全部子目录。交流、注释、文档与提交说明默认使用中文，代码标识符保持英文。

---

## 1. 项目定位与跨仓边界

本仓库是独立部署的多 Agent 管理与执行平台（Python 3.12 + FastAPI + ARQ + PostgreSQL 16/`pgvector` + Redis），首个内置垂直样板为电商客服 Agent（可交付 Open API + 抖店飞鸽接入）。

- **Python 侧纯执行**：本仓库聚焦 Agent 运行时、双模计费执行、知识检索、合规护栏与渠道适配；不引入 Nacos 服务发现、Ory Hydra OAuth2 RPC 治理或主商城订单/账务逻辑。
- **跨仓契约指针（按触发场景核对）**：
  - 修改 `/internal/fulfillment/*`、权益版本结构或履约状态码时，先核对 `../go-blade/docs/commerce-fulfillment-contract.md` 与 `../go-blade/api/proto/fulfillment/v1/fulfillment.proto`。
  - 修改商家控制台 OIDC 登录鉴权时，先核对 `../go-blade/docs/oidc-pkce.md`。
- **垂直 Agent 驱动**：新增业务产品以可插拔垂直模板（`agents/<template>/`）+ 前台配置落地，通过 `core/runtime/registry.py` 注册；不在本仓库重造通用可视化拖拽画布编排器。

---

## 2. 模块依赖与演进边界（预留向 Go 拆分能力）

- **单向依赖**：`apps/` → `channels/` 与 `agents/` → `core/`。`core/` 保持与业务模板无关，不反向导入 `apps/`、`channels/` 或具体 `agents/<name>/`。
- **Webhook 快进快出**：`apps/api/routers/webhooks_*.py` 仅负责验签、幂等去重并在 200ms 内 ACK 入队；实际 Agent 执行全部放在 `apps/worker/` 异步消费，禁止在回调入口直接同步调用模型或导入 `agents/`。
- **跨语言数据兼容**：Redis、ARQ 任务载荷与 PostgreSQL JSONB 统一使用标准 JSON 序列化，不使用 Python Pickle，确保未来将高并发网关或电商回调层抽离为 Go 时数据无缝可读。

---

## 3. 安全、计费与合规红线

### 3.1 三层多租户隔离
- 所有业务数据按 `workspace_id`（及适用时的 `agent_id`、`end_user_id`）强隔离；任何查询、更新与检索必须显式带上 `workspace_id`（及可软删表的 `is_deleted = 0`）条件。
- API Key 仅保存 SHA-256 哈希，校验时必须同时核对 `status = 1`、`is_deleted = 0` 与 `allowed_agent_ids` 范围。

### 3.2 外部业务工具防越权
- 商家自定义 Webhook Tool 经 `core/tools/executor.py` 执行：自动剥离模型入参中的 `end_user_id`、`user_id`、`buyer_id`、`tenant_id`，由服务端从当前已验证会话上下文硬注入 `X-End-User-Id` 请求头，并附带防重放时间戳与 HMAC-SHA256 签名。

### 3.3 双模计费硬隔离（Hosted vs BYOK）
- **Hosted（平台托管点数）**：执行前校验可用余额，结算时优先扣减未过期 `monthly_balance`，再扣减 `pack_balance`，并按 `(workspace_id, request_id, change_type)` 写入幂等 `credit_ledger`。余额耗尽时按配置优雅降级为转人工/留言，不向买家直接抛 500。
- **BYOK（客户自带密钥订阅）**：执行前校验有效 `byok_sub` 订阅与绑定密钥，在内存中经 `SecretBox`（AES-256-GCM + AAD）解密直连上游，结算时仅记录 `BYOK_AUDIT` 流水（扣点为 0）。客户 Key 失效、余额不足或订阅过期时返回明确业务错误码，**绝不静默回退消耗平台托管密钥**。

### 3.4 敏感凭证与日志脱敏
- BYOK API Key、抖店 OAuth Token、Tool Webhook 签名密钥均经 `core/security/crypto.py` 加密落库，对外接口仅返回掩码（如 `sk-****a9f2`）。
- 结构化日志（`core/logging.py`）、错误回显及上报到 Langfuse/Trace 的元数据禁止包含明文密钥或 `Authorization` 头。

### 3.5 商城履约幂等契约（`/internal/fulfillment/*`）
- 所有内部履约接口必须校验 `X-Blade-Tenant-Id` 与防重放时间窗内的 HMAC-SHA256 签名。
- `submit` 以 `(blade_tenant_id, fulfillment_id)` 唯一键保证幂等：同参重投回放原持久化结果；同 ID 异参返回 `409 Conflict`（供 Go Bridge 映射 gRPC `AlreadyExists`）；遇到版本不存在、已停售或数量越界等确定性失败时持久化 `NOT_DELIVERED` 与稳定 `failure_code`（触发商城原路退积分）。
- `get` 回查必须同时匹配 `blade_tenant_id`、`fulfillment_id` 与 `buyer_id`，跨租户或跨买家返回 `404`。

### 3.6 电商客服合规与响应率护栏
- 所有生成文本发往渠道前必须经过 `core/guardrails/ecommerce.py` 拦截导流私域（微信/VX/二维码/站外链接）与未经授权的免单/赔付/返现承诺，拦截事件同步写入 `guardrail_events`。
- 情绪识别采用“高危投诉/明确转人工即刻熔断 + 多轮连续负面累计触发升级”，命中后跳过模型调用并生成结构化坐席摘要。
- 模型调用受严格超时预算保护（默认 6 秒），超时立刻走兜底话术/转人工，保住电商平台 3 分钟响应率考核。

---

## 4. 请求与响应契约（按接口面分层）

| 接口面 | 路径前缀 | 响应与分页格式 | 失败处理 |
| :--- | :--- | :--- | :--- |
| **商家控制台 & 坐席** | `/console/*` | 统一信封 `{"code": 200, "success": true, "msg": "操作成功", "data": T}`；分页统一 `IPage`：`{"records": [...], "total": n, "size": s, "current": c, "pages": p}` | 通过 `core/response.py` 全局收敛为 `{"code": <http_status>, "success": false, "msg": "...", "data": null}` |
| **对外可交付 Open API** | `/v1/*` | 开发者标准 REST：成功直接返回资源 JSON（流式为标准 SSE）；批量写入单次上限 100 条 | 真实 HTTP 状态码（`400/401/402/403/404/422/429/500/502`）+ `{"error": {"code": "...", "message": "...", "request_id": "..."}}` |
| **内部履约执行** | `/internal/fulfillment/*` | 扁平 JSON，字段与 `fulfillment.proto` 严格对齐 | 精准 HTTP 状态码（`200/401/404/409/412`）供 Go Bridge 一一映射 gRPC 状态码 |
| **电商平台回调** | `/webhooks/*` | 服从平台官方 ACK 契约（如抖店 `{"code": 0, "msg": "success"}`） | 按平台验签与错误码要求返回 |

### 通用请求与响应约束
- **错误码集中声明**：业务错误码与默认中文文案集中定义在 `core/errors.py`，业务层抛出 `AppError` 或其子类，禁止在路由与服务中散落硬编码错误码。
- **全局异常收敛与脱敏**：`core/response.py` 统一接管 `AppError`、`RequestValidationError`、`HTTPException` 与未捕获 `Exception`；500 内部异常仅在服务端记录结构化日志（附带 `request_id`），绝不向调用方透出原始堆栈、SQL 或上游敏感错误。
- **链路标识与精度安全**：所有 HTTP 响应自动携带 `X-Request-Id`；所有 64 位雪花 ID 在 JSON 响应中统一序列化为 `str`。
- **入参上限与脱敏**：GET 查参数放 Query、POST/PUT 载荷放 JSON Body；分页 `current >= 1`、`1 <= size <= 100`；出口 Pydantic Schema 白名单输出字段，敏感凭证仅返回 `*_masked`。

---

## 5. 编码规范、样式与工程风格

### 5.1 格式化与 Lint
- Python 版本锁定 `3.12`（`.python-version`），包与命令统一由 `uv` 管理。
- 格式化与静态检查以 `pyproject.toml` 中的 `ruff` 规则为准：**100 字符行宽、4 空格缩进、双引号、Python 3.12 现代语法（`UP`）、标准库 / 第三方 / 本地三段自动排序导入（`I`）**。
- 只格式化本次改动涉及的文件，不顺手全仓重排无关文件。

### 5.2 命名规范
- **模块与文件**：`snake_case`（如 `internal_fulfillment.py`、`douyin_feige.py`）。
- **类与数据模型**：`PascalCase`。请求/响应 Schema 以 `Request` / `Payload` / `Response` / `In` / `Out` 结尾；领域异常以 `Error` 结尾（如 `BillingBlockedError`、`FulfillmentConflictError`）。
- **函数、变量与配置**：`snake_case`；模块私有辅助函数前缀单下划线 `_`；常量与业务错误码使用 `UPPER_SNAKE_CASE`。
- **HTTP 路径与 JSON 字段**：REST 路径使用小写复数与 kebab-case（如 `/console/byok-keys`、`/v1/agents/{agent_id}/chat`）；JSON 字段与数据库列统一 `snake_case`。

### 5.3 类型注解与数据契约
- 每个 Python 文件顶部声明 `from __future__ import annotations`。
- 公开函数、类方法、FastAPI 路由和异步生成器完整标注参数与返回类型；使用 Python 3.12 原生语法（`list[str]`、`dict[str, Any]`、`str | None`），不使用旧式 `typing.List`/`Dict`/`Optional`。
- 外部边界入参统一用 Pydantic v2 `BaseModel` + `Field` 校验；内部跨模块流转的值对象使用 `@dataclass(frozen=True)`，避免在 `core/`、`channels/`、`agents/` 间用裸 `dict` 传参。
- 避免滥用 `Any`，仅在明确的动态 JSON 扩展边界（如 `config_json`、`metadata`）使用。

### 5.4 注释与文档字符串
- 每个模块顶部、公开类和核心业务函数提供简洁中文 Docstring（一句话说明职责与约束）。
- 行内注释只解释**为什么这样设计**（安全边界、幂等约束、平台考核红线或兼容取舍），不写重复代码含义的流水账注释。

### 5.5 分层、异步与日志风格
- **薄路由、厚服务**：`apps/api/routers/` 仅做入参校验、鉴权依赖注入、调用下层服务与包装响应，不在路由层编写复杂 SQL 或业务状态机。
- **纯异步 I/O**：数据库、HTTP、Redis、模型网关全链路保持 `async/await`，不在事件循环内调用阻塞 I/O。
- **依赖可注入**：`apps/api/main.py` 维持 `create_app(...)` 工厂模式，核心依赖支持外部注入。
- **结构化日志**：统一使用 `structlog.get_logger(__name__)` 输出 `snake_case` 事件名与键值字段，禁止在业务代码中留存 `print()`。

### 5.6 独立前端与挂件样式约定（Phase 2 落地前端时遵守）
- 商家工作台与人工坐席端统一采用 **Vue 3 + `<script setup lang="ts">` + TypeScript + Vite**，颜色/间距/圆角统一走语义 CSS 变量（Design Tokens），禁止散落硬编码色值或无根作用域的全局样式覆盖。
- 对外嵌入第三方网站的聊天挂件（Widget）必须采用 **Shadow DOM 或 Iframe 样式强隔离**，避免污染宿主站点或受宿主样式破坏；桌面端与移动端均确保输入、发送与转人工入口可达。

---

## 6. 数据库与持久化约定

### 6.1 表分类与基础元数据
建表前先明确表分类，按生命周期配置字段，不机械照搬无用列（不使用 `blade_` 前缀，不引入企业组织 `create_dept` / `DataScope`）：
- **普通租户业务表**（`workspaces`、`agents`、`byok_provider_keys`、`api_keys`、`tool_definitions`、`channel_bindings`、`knowledge_chunks`、`commerce_products`）：
  - 字段顺序保持一致：`id → 核心业务字段 → workspace_id → created_by / created_at / updated_by / updated_at / status / is_deleted`。
  - `id` 使用 `core/ids.py` 生成的 64 位雪花 `BIGINT`（不使用自增）；`created_by` / `updated_by` 为 `BIGINT NOT NULL DEFAULT 0`（系统/履约任务填 `0`，绝不伪造用户归属）；`is_deleted` 为 `SMALLINT NOT NULL DEFAULT 0`（0 正常、1 已删除）；时间列统一 UTC `TIMESTAMPTZ`。
- **全局权益表**（`entitlement_versions`）与 **不可变追加/幂等/审计表**（`fulfillment_records`、`credit_ledger`、`guardrail_events`、`messages`）：按实际生命周期保留精简字段，不附加 `is_deleted` 或 `updated_by`。

### 6.2 写入、唯一约束与并发规则
- 普通更新禁止改写 `id`、`workspace_id`、`created_by`、`created_at`；每次修改刷新 `updated_by` 与 `updated_at`；关联写入前校验父对象存在、同 `workspace_id` 且 `is_deleted = 0`。
- **唯一约束区分复用策略**：永久幂等账本表（如 `fulfillment_records`、`credit_ledger`）使用全表唯一约束；允许逻辑删除后同名重建的业务表（如 `tool_definitions`、`channel_bindings`、`commerce_products`）在 PostgreSQL 使用**部分唯一索引 `WHERE is_deleted = 0`**，不机械把 `is_deleted` 拼进复合唯一键。
- 扣点与订阅更新采用事务边界 + 乐观/悲观并发保护（`credit_accounts.lock_version` 与幂等账本唯一键）；原生 SQL / `pgvector` 混合检索 / 自定义 JOIN 必须显式核对 `workspace_id` 与 `is_deleted = 0` 条件。

### 6.3 ORM 与迁移纪律
- 统一使用 SQLAlchemy 2.0 异步风格（`select(...)`、`Mapped[...]`、`mapped_column(...)`），写操作在服务层收口事务（中间 `flush()`，结束 `commit()`，异常 `rollback()`）。
- 生产环境结构变更统一通过 `alembic/versions/` 增量迁移执行，不在业务请求期间执行 DDL；已发布迁移保持原文件不可变，修正通过新版本完成；在真实 PostgreSQL 验证空库初始化与升级路径。
- ORM 模型保持 `JSON().with_variant(JSONB(), "postgresql")` 等可移植声明，保证自动化测试可在内存 SQLite 下零外部依赖运行。
- 生产环境必须设置 `OIDC_DEV_BYPASS=false`，且不得使用 `.env.example` 中的占位主密钥或签名密钥。

---

## 7. 交付前检查清单与提交规范

每次改动交付前必须满足：
1. 涉及 `core/`、履约、双模计费、护栏、工具或渠道路由的新增/修改，同步补充或更新 `tests/` 异步测试（覆盖正常路径、非法签名/越权、软删除隔离、幂等重放与异常降级）。
2. 执行 `uv run ruff format --check .` 与 `uv run ruff check .` 全部通过（0 错误）。
3. 执行 `uv run pytest -v` 全部通过（0 失败、0 新增告警）。
4. 确认未提交 `.env`、明文密钥或临时测试文件；提交说明采用中文 Conventional Commits 风格（如 `feat: ...`、`fix: ...`、`refactor: ...`、`test: ...`、`docs: ...`），单次提交保持原子化。
