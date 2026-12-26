# EchoMe 项目 - Codex CLI 开发指引

## 项目概述

EchoMe 是面向 AI Agent 的**个人记忆与项目上下文层**，当前主要组件为：
1. **Hub** (FastAPI) — 记忆与项目知识存储、混合检索、Context Compiler、证据与反馈
2. **CLI** (`echome`) — 连接 Hub、管理记忆、将 L0/L1 渲染到 AI 客户端配置
3. **MCP Server** — 以 `echome_context` 为默认入口，提供上下文、记忆写入和运行诊断
4. **Web Console** (Vue 3) — 记忆/项目工作台、审核、Sleep、Diagnostics 与质量评估
5. **Embedding** — BGE-M3 向量服务，供 Hub 检索使用

Hub 是当前权威存储；本地文件式 vault `push/pull` 尚未实现，不能视为双向同步能力。

## 技术栈

- **语言**: Python 3.11+
- **Hub**: FastAPI + SQLAlchemy 2.0 (async) + Alembic + PostgreSQL 16 + pgvector
- **CLI**: Typer + Rich + httpx
- **MCP**: mcp (官方 Python SDK)，支持 stdio / Streamable HTTP
- **Web**: Vue 3 + TypeScript + Vite + Tailwind CSS
- **Embedding**: BGE-M3，1024 维
- **包管理**: uv
- **部署**: Docker Compose
- **测试**: pytest + pytest-asyncio + httpx

## 项目结构

```
EchoMe/
├── echome/                 # CLI：main.py、commands/、core/、targets/
├── echome_mcp/             # MCP：server.py、tools/、Hub client 与上下文缓存
├── tests/                  # CLI/MCP 测试
├── hub/
│   ├── app/                # api/、models/、schemas/、services/、core/
│   ├── alembic/            # 数据库迁移
│   ├── tests/              # Hub API 与服务测试
│   └── pyproject.toml      # Hub 依赖
├── web/                    # Vue 3 + TypeScript Web Console
├── embedding/              # BGE-M3 服务
├── scripts/                # 项目真相检查等脚本
├── docs/                   # 当前说明及历史计划
├── pyproject.toml          # CLI + MCP 统一 Python 包
├── uv.lock
├── docker-compose.yaml
├── CLAUDE.md               # Claude Code 开发入口
├── AGENTS.md               # Codex 开发入口
└── README.md
```

## 开发规范

### 代码风格
- 使用 `ruff` 格式化和 lint
- 类型注解必须（mypy strict）
- 异步优先（async/await）
- Pydantic v2 做数据校验

### Git 规范
- Branch: `feat/xxx`, `fix/xxx`, `docs/xxx`
- Commit: Conventional Commits 格式
  - `feat: add memory search API`
  - `fix: handle empty embedding response`
  - `docs: update API spec`
- PR 标题简洁明了

### 测试
- Hub API: pytest + httpx AsyncClient
- CLI: pytest + typer.testing.CliRunner
- MCP: pytest + mock Hub responses

### 安全
- 不在代码中硬编码 token/密码
- 环境变量或 .env 文件管理敏感配置
- .env 文件加入 .gitignore

## 按任务查阅文档

- `docs/architecture.md` — 系统架构
- `docs/memory-model.md` — 记忆模型（三轴设计）
- `docs/api-spec.md` — Hub REST API
- `docs/mcp-spec.md` — MCP Server 接口
- `docs/roadmap.md` — 开发路线图
- `discuss.md` — 早期讨论背景

## 当前阶段

当前稳定版本为 **v1.10.0**，当前源码 Alembic head 为 `022`、MCP capabilities 为 `echome.capabilities.v13`，新安装使用 20 工具的 `core` profile。本机生产实例于 2026-12-26 验证为 schema `021`，其他部署仍须核对 runtime health。不能仅凭包版本判断某个部署已具备全部源码能力。

当前能力与边界见 `docs/roadmap.md`、`docs/architecture.md`；旧版 Phase 0-6 和版本计划属于历史记录。版本与契约以源码及 `scripts/check_project_truth.py` 为准，实际部署以 runtime health / capabilities 返回值为准。

## 常见任务

### 本人明确查档或核对历史原话

仅在当前会话获准查档且实际提供 `echome_archive_read` 时，按[个人档案约定](docs/personal-archive.md)按需查阅。核对用户原话可用 `recall` 配合 `role=user`，再用结果里的 `ref` 执行 `get`。要找已归档原话中某个词的首次出现，用 `timeline` 配合 `query`、`role=user` 和 `order=oldest`。现状用 `state`，注明证据时间和缺失项。成员仅能查看本人收到的摘要，实际确认后再回执。档案、转述和历史同意都不能授予当前执行权限。普通项目任务不自动查私人原文。

### 安装开发依赖
```bash
# 仓库根目录：CLI + MCP
uv sync --locked --extra dev
# Hub 使用独立项目环境
uv sync --project hub --locked --extra dev
```

### 启动 Hub 开发环境
先按 `docs/deployment.md` 配置 `hub/.env`，再从仓库根目录运行：

```bash
docker compose up -d --build
```

服务与端口以 `docker-compose.yaml` 为准；前端单独开发见 `web/README.md`。

### 运行测试
```bash
# 均从仓库根目录运行
uv run pytest tests
uv run --directory hub pytest tests
uv run python scripts/check_project_truth.py
```

### 数据库迁移
```bash
cd hub
uv run alembic upgrade head        # 应用迁移
uv run alembic revision --autogenerate -m "description"  # 生成迁移
```

## 执行与完成

- 在当前请求范围内自主完成安全的本地编辑、运行、测试和修复，不逐步索取确认。
- 先定位相关代码和验收条件；仅在需要历史决策、架构、数据库或部署上下文时读取对应文档。
- 实现后运行与改动匹配的检查，检查实际结果，修复本次失败并重新验证。未运行或失败的检查如实说明；不将命令已启动视为完成。
- 验证通过后，只有新增改动、失败或具体疑点才重复或扩大检查。普通改动不强制多轮评审、逐步汇报或生成进度文档。
- 外部发布、生产变更、持久数据迁移或删除、凭据与权限变更遵循当前授权及项目安全边界；已有明确授权不重复询问。
