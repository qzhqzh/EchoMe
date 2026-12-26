# EchoMe 开发路线图

个人数字档案已实现首批隔离开发路径。按[档案契约](personal-archive.md)验证聊天、日志、文档、跨来源事件、时态事实、成员摘要和便携恢复。详见[对照结果](evals/archive-20261226.md)。下一步为限定来源与独立身份的真实试点。暂未开放自动采集、实名成员配置或生产迁移。

**v1.10.0 之后的主线改进**包括知识工作台首版，覆盖项目/问题、独立知识与关系、Page、证据、审核刷卡、实际成果与跨会话 MCP 复用。验收与已知边界见 [实施契约](knowledge-workbench.md)。

> v1.4、v1.7 和 v1.8 的历史记录分别见
> [v1.4 实施计划](next-update-plan-2026-08.md)、
> [v1.7 发布与安全验收](next-version-plan-v1.7.md)和
> [v1.8 实施记录](next-version-plan-v1.8.md)。下方 Phase 0-6 保留原始设计，
> 其中的未勾选项、命令和预计时间均不作为当前待办或使用说明。

## 当前实际进度（2026-12-26）

EchoMe 已进入 v1.10.0 发布后的维护与能力完善阶段。稳定包、主线源码和运行实例需要分别核对。

- **当前稳定版本**：`echome v1.10.0`；版本记录见 [GitHub Releases](https://github.com/qzhqzh/EchoMe/releases)
- **已验证本机生产 schema** 为 revision `021`（2026-12-26）。当前源码 Alembic head 为 `022`，其他部署须通过 runtime health 核实
- **源码能力契约**：`echome.capabilities.v13`；新安装显式使用 `core` profile，共 20 个工具；未设置 profile 的历史客户端保留 `full`
- **当前策略状态**：Context Policy 默认 shadow；readiness 只判断 canary 资格，不能自动开启 enforce
- **Hub**：认证与多用户隔离、Memory CRUD/混合检索、项目身份与 workspace 组合、sync/render、review、market、admin、embedding 和 rate limit
- **CLI**：记忆管理、`scenario`、`init/login/sync/review/market/doctor/seed/update/status/version` 及 `mcp install/serve`；配置文件注入支持 Claude Code 和 Codex
- **MCP Server**：默认任务入口 `echome_context`；full profile 提供 summary-first、Project Knowledge、Impact、Event、Preflight、Sleep 与 evidence-backed Reflect
- **Project Knowledge**：不可变制品 revision、chunk/FTS/vector 索引、约束版本与关系、时态查询、Context Compiler、Project Events 和受控复核
- **Web Console**：Memory/Project/高频场景工作台，以及 Diagnostics 下的图观测、检索调试、Context Runs/Outcomes、Memory Eval 和 31 条五能力 Project Context Quality Eval
- **当前源码新增**：逐条场景资料与校正历史、SOP 证据门槛，以及独立流程版本、持续事项、租约与运行记录；持续检查由外部执行器触发，详见 [场景说明](scenarios.md)
- **v1.8 已交付**：项目真相门禁、Context Outcome 完成契约、五能力 Eval、evidence-backed Reflect 和 Hub 敏感内容防线
- **发布后主线改进**：项目身份发现、Git identity 预览确认、active aliases 恢复等；包版本相同不代表运行中的 MCP 已加载这些能力

## 当前能力边界与待办入口

[Memory Gate 试点](memory-gate.md)已有 Codex 轻量读取入口、可选模型判断和本地提案箱。草稿默认不采集，须人工确认版本和使用范围才能写入 Hub。自动发现已过滤会话工作日志，详见[真实任务回放](evals/discovery-20261226.md)。这些源码能力的可用性取决于各端实际安装和配置。

本次 issue 复核、开发顺序与验收条件见 [开发优先级（2026-09-12）](development-priorities.md)；该文档记录本轮 9 项实现与验证结果，合并及发布状态以 GitHub 为准，部署状态需核对实际运行版本。

- Hub 是权威存储。`echome sync` 将 Hub 渲染结果写入客户端配置；文件式 local-vault `push/pull` 仍是保留命令，会返回未实现。
- L0/L1 静态渲染在预算内选择记忆，超出时跳过条目；不会自动修改记忆 layer。完整输出还包含引导段，不能把正文预算当作最终响应硬上限。
- 项目 context 支持 workspace 继承和路径选择；静态 `sync/render` 未复用 workspace/路径选择；带项目参数的排除规则已统一，全局文件会省略带项目例外的规则。
- 已实现的质量门禁不等于所有客户端、真实任务和故障恢复路径都经过端到端验证。
- 当前待办以 [GitHub Issues](https://github.com/qzhqzh/EchoMe/issues) 中的复现与验收条件为准；历史计划里的勾选状态不能用来判断 issue 是否仍需执行。
- 文档更新时运行版本真相与 [文档契约检查](development-checks.md)；具体行为仍需核对源码，部署状态通过 `echome_runtime_health` / `echome_capabilities` 核实。

以下为历史路线图，保留原文，不代表当前完成度。

## 总体目标

用最短路径实现：**一台新机器上，一条命令恢复"我的 AI 协作现场"**。

---

## Phase 0 — 技术选型 & 项目骨架（0.5 天）

### 目标
搭建可运行的空项目结构，CI 跑通。

### 产出
- [x] 仓库结构确定
- [ ] Hub: FastAPI + SQLAlchemy + Alembic + Docker Compose
- [ ] CLI: Typer + httpx + Rich
- [ ] MCP Server: mcp-python SDK 集成
- [ ] pyproject.toml / uv 工作流
- [ ] GitHub Actions: lint + type check

### 技术决策
| 决策 | 选型 | 备选 |
|---|---|---|
| Hub 框架 | FastAPI | Django (太重) |
| ORM | SQLAlchemy 2.0 async | Tortoise ORM |
| 数据库 | PostgreSQL 16 + pgvector | - |
| CLI 框架 | Typer | Click (Typer 基于它) |
| MCP SDK | mcp (官方 Python) | 自己实现协议 |
| 包管理 | uv | poetry |
| 部署 | Docker Compose | K8s (过重) |

---

## Phase 1 — Hub 核心（3 天）

### 目标
Hub 能跑，记忆能 CRUD，搜索能用。

### 任务
- [ ] 数据库 schema + Alembic 迁移
- [ ] memories CRUD API (POST/GET/PUT/PATCH/DELETE)
- [ ] projects CRUD API
- [ ] POST /memories/search (关键词搜索，先不做向量)
- [ ] Bearer Token 认证中间件
- [ ] POST /sync/push + /sync/pull
- [ ] POST /render (按 target + layer 渲染)
- [ ] Docker Compose (app + postgres + redis)
- [ ] 基础测试 (pytest + httpx async client)

### 验收标准
- `curl` 能完成记忆的创建、查询、搜索
- Docker Compose 一键启动

---

## Phase 2 — CLI 核心（2 天）

### 目标
本地可用，能同步到 Hub，能渲染到 Claude Code / Codex。

### 任务
- [ ] `echome init` — 创建 ~/.echome/ + 配置 Hub URL + Token
- [ ] `echome login` — 验证连接
- [ ] `echome add` — 交互式创建记忆
- [ ] `echome list` — 列出记忆 (--type --layer --tag)
- [ ] `echome edit <id>` — 调起 $EDITOR 修改
- [ ] `echome search <query>` — 调 Hub 搜索
- [ ] `echome push` / `echome pull` — 同步
- [ ] `echome detect` — 检测当前目录的 AI CLI 类型
- [ ] `echome sync` — 渲染 L0/L1 到目标文件
- [ ] `echome status` — 显示注入状态
- [ ] `echome eject` — 移除注入
- [ ] Target adapter: ClaudeCodeTarget (CLAUDE.md marker 注入)
- [ ] Target adapter: CodexTarget (AGENTS.md marker 注入)

### 验收标准
- 在一个新目录下 `echome sync`，能看到 CLAUDE.md 被正确渲染
- `echome push` + 另一台机器 `echome pull` + `echome sync` = 完整恢复

---

## Phase 3 — MCP Server（2 天）

### 目标
AI CLI 能通过 MCP 协议查询和写入记忆。

### 任务
- [ ] `echome mcp serve` — stdio 模式 MCP server
- [ ] Tool: echome_search
- [ ] Tool: echome_get
- [ ] Tool: echome_list_by_type
- [ ] Tool: echome_remember (写入 pending)
- [ ] Tool: echome_get_project_context
- [ ] Hub 不可达时降级到本地 vault
- [ ] Claude Code mcp.json 自动配置命令
- [ ] 端到端测试：Claude Code 中实际调用

### 验收标准
- 在 Claude Code 中输入"我提 PR 有什么规范"，AI 自动调 echome_search 并给出答案
- 说"以后 commit 都用 conventional commits"，AI 调 echome_remember，`echome review` 能看到

---

## Phase 4 — 向量搜索 + 审核流程（2 天）

### 目标
搜索质量提升，AI 写入有完整审核链。

### 任务
- [ ] Hub: embedding 计算（创建/更新记忆时异步算）
- [ ] Hub: 混合搜索（向量 + 关键词 + tag）
- [ ] Hub: 审核 API (GET /review/pending, POST /review/{id}/approve|reject)
- [ ] CLI: `echome review` — 交互式审核待确认记忆
- [ ] CLI: `echome review --approve-all` / `--reject-all`
- [ ] Token 计算 + L0/L1 自动降级

### 验收标准
- 语义搜索"代码格式化用什么工具"能匹配到"Python 用 ruff"
- AI 写入 → pending → 用户 approve → 下次 sync 生效

---

## Phase 5 — 体验打磨（2 天）

### 目标
日常使用无摩擦。

### 任务
- [ ] `echome install --from <hub-url>` — 新机器一键恢复
- [ ] `echome doctor` — 环境自检
- [ ] `echome import --from claude.md` — 从已有文件导入
- [ ] `echome export --format markdown` — 导出全部记忆
- [ ] 旁路文件模式：`.echome/project-rules.md`
- [ ] `echome project link <id>` — 绑定当前目录到项目
- [ ] 配置文件支持 token 限制自定义
- [ ] CLI 补全 (bash/zsh/fish)
- [ ] PyPI 发布 `echome`

### 验收标准
- 新机器：`pip install echome && echome install --from https://hub.example.com` → 3 分钟内完全恢复
- 每天正常使用无 bug

---

## Phase 6+ — 远期方向（按需）

| 方向 | 说明 | 优先级 |
|---|---|---|
| SSE MCP 模式 | 远程 MCP，不需要本地进程 | P1 |
| 更多 Target | Cursor (.cursor/rules/)、Kiro (.kiro/steering/)、Aider | P1 |
| Web Console | 浏览器查看/编辑记忆 | P2 |
| 自动学习 | 从对话分析中提取偏好 | P2 |
| Memory Sleep + Observability | 手动触发记忆整理预案，用户确认后归档旧记忆，并在 Web Console 观测变更、关系图和检索调试 | P2 |
| 多租户 | 用户注册、JWT、数据隔离 | P2 |
| 团队空间 | 共享 workflow 记忆 | P3 |
| 浏览器插件 | 回到 discuss.md 的原路线 | P3 |
| 知识图谱 | 记忆之间关联 | P3 |
| Mobile App | 随时查看/编辑记忆 | P4 |

---

## 时间线总览

```
Week 1:  Phase 0 + Phase 1 (骨架 + Hub 核心)
Week 2:  Phase 2 + Phase 3 (CLI + MCP Server)
Week 3:  Phase 4 + Phase 5 (向量搜索 + 打磨)
Week 4+: Phase 6 (按需迭代)
```

预计 **3 周**达到日常可用状态。

---

## 成功指标

| 指标 | 目标 |
|---|---|
| 新机器恢复时间 | < 5 分钟 |
| 每天手动干预次数 | 0（sync 后无需再贴规范） |
| MCP 搜索命中率 | > 80%（用户需要的记忆能被找到） |
| AI 误写率 | < 10%（pending 中被 reject 的比例） |
| 记忆总量增长 | 每周 +3~5 条（自然增长，不是负担） |
