# EchoMe 记忆检索设计

> 2026-12-26 更新了自动发现和向量检索说明。需要历史上下文时使用 `echome_context`。summary-first 是 full profile 中的专业浏览流程。工具可用性以实际 capabilities 和 `tools/list` 为准。

## 目标

EchoMe 的记忆会持续增长，尤其是项目级记忆、历史决策和工作流规则。检索设计的目标不是“返回尽可能多的全文”，而是让 AI 能稳定找到相关记忆，并只把当前任务需要的内容加载进上下文。

## 问题

早期实现主要依赖 `echome_search(query, top_k)` 直接返回少量全文结果。这个方式在记忆较少时足够，但记忆变多后会出现几个问题：

- `top_k` 太小会漏掉后写入的具体记忆。
- `top_k` 太大或返回全部全文会让上下文变乱，降低回答质量。
- 泛化规则、早期高相似度记忆容易长期占据结果位。
- AI 很难知道“还有哪些候选记忆没有被返回”。

## 默认方案：按任务获取上下文

新安装默认使用 core profile：

```text
首次使用或不确定工具
  -> echome_capabilities
任务缺少会影响判断的历史信息，或用户明确要求回忆
  -> echome_context(task, project_hint, changed_paths)
  -> 查看 evidence / conflicts / unknowns / answerability
  -> 必要时 echome_memory_explain(memory_id)
有明确帮助或纠正的证据（可选）
  -> echome_memory_feedback 或 echome_context_outcome
无明确信号
  -> 直接继续工作，不需要 no_signal 收尾
```

`echome_context` 根据任务及项目线索选择 personal、project、impact 或 temporal 路径。auto 模式未解析项目时降级为全局个人记忆；显式项目模式仍返回身份恢复结果。没有相关记忆时不为凑结果扩大查询。未知项目不触发自动登记，也不要求用户先确认记忆；先按当前代码、配置与对话证据继续。只有用户要求项目登记/身份维护，或者项目专属写入确实需要确定归属时，才处理身份问题。

默认入口同时发现最多 4 条相关知识库/场景引用，给出简短摘要和展开参数，不注入整份知识树。引用只表示可能相关，展开后再核验；compact 下优先保留强约束，再按剩余空间返回引用。引用检索失败不阻断已有个人/项目上下文。历史查询不混入当前知识引用。

引用发现采用保守词法匹配：多词任务中的 AI、模型等宽泛词不单独触发召回；优先标题/别名，正文需要连续的较长词组或邻近的独立词，避免长文中零散词汇制造命中。没有足够信号就返回空列表。这不保证语义相关或完整召回，精确枚举仍使用知识 Query。

Memory search 与 personal context 使用共享的有界向量 + 词法召回，embedding 不可用时可降级为词法。项目 Context Compiler 还组合制品、约束、事件、派生视图以及图/时间证据；两者不能用同一个简单评分公式解释。详细参数和静态渲染区别见 [记忆模型](memory-model.md)。

### 轻量发现与范围隔离

通用知识引用查询在匹配前排除 `category=work` 且 `source_ref` 以 `paseo-echome:` 开头的人员与会话工作日志。保留普通工作项、显式整理的事实和指定场景读取。客户端应区分 `runtime.knowledge_lookup=unavailable` 和成功执行后没有引用的情况。

记忆候选由 PostgreSQL 计算余弦距离，应用层合并受范围约束的向量与词法结果。两路都不传回未使用的向量列。自动发现接口默认取 3 条记忆，排查漏项时可单独传入 `limit=5`。知识引用有独立预算。详见[回放结果和选型依据](evals/discovery-20261226.md)。

### 按证据调整记忆条数

主线 Codex Hook 在同一次请求中发送 `limit=3` 和 `adaptive_limit=4`。服务端复用已按用户、项目与排除范围筛过的候选池，保留原有排序，不额外请求嵌入或重新搜索。

- 常规名额中，弱相关的全局记录需有相符的主题证据。应用名不同但正文具有同一设备或事项编号时仍可保留。向量服务不可用时，保留原有词法兜底。核心记录、L0 和防护规则不因弱匹配而被删减。
- 同标题同正文的普通副本、已明确标记被替代的普通记录不重复交付。没有根据年龄直接淘汰旧规则，原始记录和审核状态不变。
- 在常规名额之后最多再检查 5 个已有候选。补充项需有向量支持，覆盖已选标题或标签中最具体的一组标识，与同一标识下的记录共享额外标签，并且能印证任务和已选标题或标签中的另一条线索。只有项目同名不足以获得补充名额。
- Hub 的响应字节预算和 Hook 的字符预算均优先让补充项退出，避免影响普通引用、完整习惯卡和原有警示。显式检索、历史查询和不传 `adaptive_limit` 的调用沿用原行为。

对比方法与样本边界见[自适应检索验收](evals/adaptive-discovery-20261226.md)。

Codex 自动入口使用独立的只读 discovery 索引：先清理客户端附带文本，再用 cwd / 安全 Git origin 定位已登记项目，查询全局及匹配项目的记忆。它不编译完整项目约束；需要规则时依 `project_reference` 展开。自动去噪不修改显式 search/context 的召回，明确召回与强语义同义表达保留。验证需同时检查真实无关命中、已知有用引用及全文展开，不能把结果数量下降或 HTTP 成功当作实际收益。

### 记忆候选去噪

- 英文和技术词使用一致的 SQL / Python 词边界，`ai` 不再命中 `detail`，`git` 不再误触发 `digital` 的别名扩展。
- “我们、当前、查询”等对话填充词不计相关度；具体任务中的 AI、模型、项目等宽泛词不能单独支撑词法召回。宽泛词与具体词同时命中时仍可参与排序。
- 对向量和词法召回的并集重新计算词法证据，避免向量命中因未进入 SQL 词法候选而漏计分。
- 默认源分数门槛为 `0.30`；缺少足够词法证据的向量结果需达到 `0.50`。显式设置 `min_score < 0.30` 仍可请求宽召回，更高门槛继续生效。融合后的 `0.7 × 向量 + 0.3 × 词法` 是排序分，不是正确率，也不是 `min_score` 的比较对象。
- 无足够信号时返回空结果，不为凑满 `top_k` 加入弱相关项。trace 提供实际门槛与过滤数量，方便回放解释。

`0.50` 是结合当前 BGE-M3 语料回放采用的初始边界，不保证消除邻近主题，也不是跨模型通用阈值。候选仍需按需展开核验。此改动不增加模型调用、外部依赖或记忆写入。

## full profile：summary-first

需要浏览较多候选、手动选择精读条目时，显式启用 full profile，再使用 **summary-first**：先返回记忆摘要索引，再按 UUID 精读全文。该流程不要求默认 core 客户端调用未暴露的工具。

```text
AI 需要上下文
  -> echome_search_summary(query/project/type)
  -> 读取候选摘要索引
  -> 选择相关 UUID
  -> echome_get_memories(memory_ids=[...])
  -> 必要时 echome_memory_explain(memory_id)
  -> 只加载选中的全文
```

## 记忆图增强

普通检索回答“哪些记忆可能相关”，记忆图查询回答“这条记忆是否可靠、从哪里来、替代了什么、旁边还有什么”。它们不是替代关系：

- `echome_search_summary` / `echome_search`：发现候选记忆。
- `echome_get_memories` / `echome_get`：读取候选全文。
- `echome_memory_explain`：在使用某条记忆前检查来源、替代关系、相邻记忆和 temporal assessment。
- `echome_memory_neighbors`：围绕某条记忆展开局部图，适合构造稳定的项目上下文。
- `echome_temporal_candidates`：列出可能需要复核的记忆，不修改状态；长期未访问不会被单独视为过时，搁置项目会单独归类。
- `echome_memory_feedback` / `echome_memory_feedback_batch`：在记忆被使用后记录有效性信号，不直接修改记忆状态。

AI 先判断当前证据是否足够；缺少相关历史时再获取任务上下文并按需精读。当关键记忆可能过时、发生冲突或存在替代关系时，再调用记忆图工具做稳定性检查。当前用户指令与已验证的当前事实优先于历史记忆。


## 触发策略

EchoMe 在首轮和后续轮次都采用 **按需触发、已有上下文复用**：

- **需要才查**：用户要求找回历史，或缺少的偏好、既往决策、项目约定会改变当前判断时，调用 `echome_context`，传入已知项目线索。首次使用或不清楚工具时再读 `echome_capabilities`。
- **已有则复用**：当前对话已经有足够上下文时，继续使用；新信息缺口、冲突或时效疑点出现时才重新查。通用问答、信息齐全的独立修改不需要查询。
- **直接应用**：只精读相关条目；无需例行复述规范、让用户确认记忆或在每次编辑/测试前 preflight。影响方案、发现冲突或需要澄清时才说明。
- **无命中即停止**：没有相关记忆、项目未知或工具不可用时按当前证据继续，不盲目扩大搜索、不静默创建项目。full profile 的摘要浏览同样遵循此规则。
- **有证据再反馈**：确认记忆产生帮助、需要纠正或与当前事实冲突时可反馈；不能判断就不报，缺失反馈不代表失败。保留 `no_signal` 兼容能力，但不要求任务结束时例行提交。

这些是 Agent 的使用策略；Hub 不会监听每轮聊天。另可显式安装 [Codex 自动入口](memory-gate.md#codex-自动入口linux--macos-试点)，在客户端按需加载适用习惯和小范围候选索引，并复用会话内已交付内容。安装与信任后才生效，默认无模型调用，不要求用户逐轮确认。独立的 `echome gate` 仍只输出建议，不自行读写记忆。

## MCP 工具分工

| Tool | 用途 |
|---|---|
| `echome_capabilities` | 返回 EchoMe MCP 能力目录、工具分组、推荐工作流；AI 不确定怎么用 EchoMe 时先调用 |
| `echome_context` | 缺少相关历史时的查询入口，自动选择个人/项目上下文路径 |
| `echome_runtime_health` | 检查运行中的版本、schema、依赖与 profile |
| `echome_context_outcome` | 有明确信号时，可选为 Context Run 追加幂等结果 |
| `echome_search_summary` | 返回紧凑候选索引：编号、UUID、标题、类型、标签、更新时间和简短摘要 |
| `echome_get_memories` | 按 UUID 批量读取选中记忆全文 |
| `echome_search` | 保留给明确、小范围的语义搜索 |
| `echome_get` | 单条记忆精读，兼容旧用法 |
| `echome_memory_explain` | 解释单条记忆的来源、替代关系、相邻记忆和 temporal assessment |
| `echome_memory_neighbors` | 返回围绕单条记忆的局部图，供 AI 扩展项目上下文 |
| `echome_temporal_candidates` | 只读列出可能需要复核的时间敏感记忆 |
| `echome_memory_feedback` | 记录单条记忆的有效性反馈，不自动修改记忆状态 |
| `echome_memory_feedback_batch` | 任务结束时批量记录多条记忆的有效性反馈 |

表中的摘要、精读、邻居、时态候选和批量反馈等专业工具需要 full profile；core 的准确列表见 [MCP 规范](mcp-spec.md)。摘要与按类型工具默认显式筛选 active；Memory search 与 context 默认有效集合包含 active + ai_review。

## 能力发现

EchoMe 不假设用户或 AI 记得工具名。MCP server 同时提供三种发现入口：

- Tool：`echome_capabilities`，适合所有支持 tools 的客户端，返回 JSON 能力目录。
- Prompt：`echome_retrieval_workflow`，适合支持 MCP prompts 的客户端，返回标准检索工作流提示。
- Resource：`echome://capabilities`，适合支持 MCP resources 的客户端，返回同一份能力目录。

如果客户端只支持 tools，默认让 AI 先调用 `echome_capabilities`；如果客户端支持 prompts/resources，可以把 `echome_retrieval_workflow` 或 `echome://capabilities` 作为系统级上下文注入。

## 检索调试与日志

Hub 记录检索调试日志，用于排查“AI 为什么找到/没找到某条记忆”：

- `echome_context` 可记录 Context Run，并返回按需提交的 completion contract；outcome 与 policy effect 保留为可追溯结果信号。
- full profile 的 `echome_search_summary` 会记录 query、轻量检索命中数、semantic fallback 是否触发、Top 结果和中间步骤。
- Web `/logs` 提供“记忆检索调试器”，可以输入 query、期望 memory id，查看 expected rank、Top 结果和 retrieval steps。
- Web `/eval` 用固定样例做快速回归；`/logs` 更适合临时排查真实查询。

这套日志是观测信号，不会自动改变记忆状态。若用户确认某条记忆有用/过时/冲突，再通过 feedback 机制记录有效性信号。

## 为什么不用数字编号直接取记忆

摘要结果会显示编号，方便人和 AI 讨论“第 1、2、5 条”。但 MCP 工具调用本身是无状态的，服务端不知道下一次调用里的 `1,2,5` 对应哪一次摘要结果。

因此工具层只接受 UUID：

1. `echome_search_summary` 输出编号和 UUID。
2. AI 根据编号选择相关条目。
3. AI 调用 `echome_get_memories` 时传对应 UUID。

这样避免引入 summary session、缓存过期、跨会话串页等状态复杂度。

## 使用规则

- 缺少的项目规范、历史决策或用户偏好会影响当前任务时，调用 `echome_context`；已有上下文足够时复用。
- full profile 中需要浏览更多候选时，再调用 `echome_search_summary`。
- 只对相关摘要条目调用 `echome_get_memories`。
- 如果摘要里没有相关记忆，不要为了凑结果盲目扩大搜索。
- full profile 中非常明确的小范围问题可以直接调用 `echome_search`。
- 使用一条关键记忆做项目判断前，优先调用 `echome_memory_explain` 检查是否稳定、是否 time-sensitive、是否被整理/替代。
- 当用户纠正记忆、AI 明确依赖了某条记忆，或任务结束时能判断记忆是否有用/过时/冲突，调用 `echome_memory_feedback` 记录信号；不要每轮都打扰用户。

## 当前状态

- 已实现 `echome_capabilities`、`echome_retrieval_workflow` prompt 和 `echome://capabilities` resource。
- 已实现 `echome_search_summary`。
- 已实现 `echome_get_memories`。
- 已实现 `echome_memory_explain`、`echome_memory_neighbors`、`echome_temporal_candidates`。
- 已实现 `echome_memory_feedback`、`echome_memory_feedback_batch` 和 Web 观测页反馈按钮。
- 已实现 retrieval logs 和 Web `/logs` 检索调试器。
- 已将渲染到 AGENTS/CLAUDE 的 MCP 默认指令切换为 capability discovery + `echome_context`，保留 full profile 的 summary-first。
- 已实现 Context Run、Context Outcome、runtime health 和相同请求键的加密只读缓存降级；缓存不是本地 vault 同步。
- Hub 列表接口支持 `query` 轻量过滤，用于摘要索引。
