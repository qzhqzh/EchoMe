# 个人数字档案

首要使用者是协助本人的 AI。它需要答清楚四件事。**谁在什么时候说了什么，后来发生了什么，今天还能相信哪部分，谁有权知道。** 从 v1.11.0 起可在独立授权下使用，升级后默认关闭。只处理本人明确选定的资料，不后台扫描，不把访客、同一账号下的其他成员或项目协作者视作档案读者。

## 先用合成资料验收

在 Linux 项目目录、已安装 Docker 和 uv 的环境运行。先确保本机已备好 `pgvector/pgvector:pg16` 镜像。脚本禁止现场自动拉取镜像，全程不读取真实会话和工作日志。

```bash
uv sync --locked --extra dev
uv sync --project hub --locked --extra dev
uv run --locked python scripts/archive_lab.py
```

脚本使用临时 HOME、独立数据库和临时身份，在回环地址动态选端口。成功时有四行 `PASS` 和一份含三条记录的结果。脚本退出后回收所建容器和目录。默认无向量服务，按词检索。此时原有的普通上下文接口可能提示嵌入服务不可用。已有本地 BGE-M3 时可加 `--embeddings`，它只连接 `127.0.0.1:20002`。加 `--serve` 会在验证后保留前台服务，输出本轮健康地址和单独启动读者 MCP 的命令，按 Ctrl+C 结束试验。临时凭据最长有效一天。

想直接检查数据组织，可在同一环境运行以下命令。输出目录必须尚未创建。加 `--benchmark` 会在两个独立的空档案中分别验证检索题。需要复核混合检索时再加 `--embeddings`。

```bash
uv run --locked python scripts/archive_lab.py --example ./archive-example --benchmark
```

本次会保留指定的合成示例目录。打开 `archive-example/README.md`，从一次退盘追溯到两段聊天、工作日志和收货联。8 条记录共 9 个版本，`questions.json` 保存七组专用读者的实际查询和返回。事件本身无需项目，照样可以引用项目中的单据。重新执行需另选新目录。

## 一次退盘如何进入档案

在虚构的仓储示例中，用户报告已退还六块测试盘并转移资料，另一位成员提议共享单据，第三份日志说校验尚未完成。三份材料按原有来源和版本单独保存。把它们关联到一次事件，允许项目列表为空。用户报告退回六块盘，迁移目的地和验收状态仍待核实。成员的提议不能转成用户的同意。若后来有人更正路径，查当时的记录与查今天的路径应得到不同答案。

```text
原始资料
  ├─ 聊天 A / 消息 u1（用户原话） ────┐
  ├─ 聊天 B / 消息 a3（成员建议） ────┼─ 事件 E1（无项目）
  └─ 工作日志 / 条目 body（核验记录） ─┘      ├─ 已知和待核实项
                                           └─ 可单独批准的成员摘要

当前依据
  ├─ 设备的备份路径 / 旧生效时间 → 原始资料的精确版本
  └─ 设备的备份路径 / 新生效时间 → 更正消息的精确版本
```

### 如何组织

| 层 | 保存内容 | 实际读取 |
| --- | --- | --- |
| 原始资料 | `chat`、`journal`、`document` 的可见条目、发言角色、时间、位置、可选原件字节和 SHA-256 | 先定位发言，再展开上下文和原件。文本快照不等同于整份源文件 |
| 事件 | `event` 以稳定的记录键、版本、条目 ID 引用多个来源，附时间、人物、设备、主题、项目和未知项 | 从事件回到具体发言，从原文反查引用它的事件或事实 |
| 事实与个人判断 | `fact` 用 `state_key` 和生效时间串起历次变动。`insight` 保存可撤回的推断 | 历史原文与可用现状分别查询。推断不会变成确认或长期偏好 |
| 协作 | 对具体成员发布单条、限时、带来源版本的人工摘要，另记取回和显式回执 | 成员不能查看私人原件。更正、过期、撤回后不再提供旧摘要 |

同一版本归到多个目录时不复制正文。版本按所有者、记录键、修订号寻址，来源系统与原始对象 ID 也按所有者查重。修订保留快照。同样的话在不同时间说两次属于两次经历。附件按所有者和内容摘要去重，跨所有者不提供存在性探测。

- `browse` 按资料或事件的发生时间排列，也可按 UTC 月份、人物、设备、主题、项目、类型分组。项目为空可以用 `unassigned=true` 找到。
- `timeline` 按发言和条目的原时间排序，跨月长会话不会丢失后续发言。时间区间左闭右开，要求显式时区，原时间偏移保存在快照中。
- 查“我第一次是什么时候提起的”时，先用 `recall` 找可能的措辞，再对选中的原文字词使用 `timeline`。可选 `query` 是不超过 80 个字符的原文子串，区分大小写，百分号与下划线均按原字符查找。重叠片段只算一条发言。结合 `role=user` 和 `order=oldest` 返回已归档最新快照中最早的逐字命中。未接入的资料、其他措辞和早期修订仍需另查。查完整设备编号时使用 `recall`，带中文的路径建议用空格或标点和正文隔开。
- `recall` 和 `get` 分开。先给命中片段和精确引用，需要时再取上下文。输入、索引和通知都只在当前授权范围内查询。
- `state` 分开回答“某日实际适用”和“当时已经知道”。每次真正发生的变化用同一 `state_key` 和新的记录键，更正同一次记载则沿原键新增修订。新记录先到、旧日志后到不会反转生效先后。来源改版时旧结论需要复核。同一生效时刻存在并列主张时返回冲突，需要新证据消解。过期、争议、撤回和未获证实的报告都不会使旧值重新生效。

## 谁能读

| 调用身份 | 允许操作 |
| --- | --- |
| 普通账号、管理员、Hub 应急令牌、项目令牌 | 无个人档案权限 |
| `owner` | 独立 CLI 的预览、执行、查阅、取附件、发布、撤回、回执检查、最小访问日志、导出、恢复、重建 |
| `reader` | 受信任的本人专用进程，按需读取该所有者全部归档文本、目录、来源与历史，无写入或附件下载权限 |
| `member` | 仅查当前身份收到的有效摘要，显式确认取回过的单条摘要 |

服务未配置或处于调试模式时返回 404。独立授权文件不可读或无效时拒绝服务。使用 `Authorization: Bearer <独立档案令牌>`，共享 Hub 凭据不能代替它。每次请求重新读取授权，在提交前再核对。只在受信任的独立实例启用，关闭 SQL 参数日志、请求正文采集和其他调试代理。归档内容是证据，不能用来授权执行、发送资料、改变权限或授予新的访问权。

**同一个操作系统账户可以任意读取彼此的文件时，0600 无法隔离这些进程。** 试验可验证各自持有不同令牌的 API 边界，无法证明同一机器上任意执行代码的成员不能拿到别人的令牌。真实试点前应在独立的系统身份、受限进程或可信代理中保管凭据。不要把所有者密钥或读者配置放到共享目录、公共 MCP 服务、项目仓库或普通代理的工作区。同一标识不得转给新成员。

### 运行配置

- Hub 的 `ECHOME_ARCHIVE_GRANTS_FILE` 默认空。授权文件是绝对路径下、服务用户拥有的 0600 普通文件，不能为符号链接。内容为 JSON 数组，各项为 `sha256`、`owner`、`actor`、`role`、`expires_at`。所有者与成员名称使用稳定的 ASCII 标识。每个所有者与调用人组合只能出现一次。令牌为 `eca_` 加至少 32 个随机字节的无填充 URL 安全编码，服务文件只保存完整令牌的 SHA-256 小写十六进制值。按身份单独发放，原子替换授权文件可停用或轮换。仅在明确获得授权后配置真实权限。
- 客户端的 `ECHOME_ARCHIVE_PROFILE` 指向调用者独占的 0600 绝对路径 JSON 文件，含 `url`、`role`、`token`，可选 `member_hints`。客户端仅接受显式端口的 `http://127.0.0.1` 或 `http://[::1]`，不跟随跳转，不使用环境代理。`role` 只收窄客户端工具，服务端按令牌独立判定。独立 stdio 进程只绑定 `reader` 或 `member`，配置变更后需要重启该进程。共享 Streamable HTTP 不绑定档案身份。
- 成员可选择 `member_hints=true`。仅在取得当前、可用、项目已明确或无需解析的 `echome_context` 后，查询与任务触发词匹配的未确认摘要，最多两条。历史时间查询、预算不足、不可用和缓存回退都不附加。普通 Hook、通用记忆检索和知识库不自动查询私人资料。
- `ECHOME_ARCHIVE_EMBEDDINGS_ENABLED` 默认关闭。打开后仍要求 `ECHOME_EMBEDDING_URL` 为数字回环地址，使用现有 1024 维服务。容器名、外部地址和代理不会被当作本地服务。未配置时使用 PostgreSQL GIN 和中文重叠词组，向量不可用会报告降级。更换模型、启用向量或服务恢复后按需执行 `echome archive reindex`。

## 选定资料和提交

以下命令只适用于试验或已授权的数据范围。`prepare` 完全在本机执行，要求目标文件不存在。先检查选中的文本、原始 ID、参与者、时区、未纳入块和附件，再提交预览。`preview` 会把候选正文送达指定 Hub，并记录操作类型，不写入档案版本。操作人确认后使用原预览摘要执行。相同输入重试不会添加新版本，预览之后的冲突返回 409。每批在一个事务里完成，索引或写入失败不会留下半批资料。

```bash
echome archive prepare selected.jsonl chat.json --kind codex --title '迁移讨论' --device QZ-007
echome archive prepare work.md log.json --kind journal --title '迁移日志' \
  --native-id journal-2022-12-25 --at '2022-12-25T16:00:00+08:00' --author '记录员' --device QZ-007
echome archive preview chat.json
echome archive apply chat.json --plan "$REVIEWED_PLAN"
```

`codex` 选取原生 JSONL 里的可见用户与助手文字。保留消息 ID、轮次、原始行号和模型。逐轮一对一配对 `event_msg` 和 `response_item` 镜像，不拼接同轮多次发言。可用 `--turn` 缩小选择。单轮快照和全会话快照的来源范围不同，不应把二者同时作为完整副本重复导入。系统指令、工具内部输出、隐藏推理和非文本块不导入。已有脚手架按已知标识排除，仍须检查预览，无法可靠识别所有转述和生成内容。

`journal` 与 `document` 接收 UTF-8 正文，保留换行。指定 `--original` 才同时归档单个原文件字节。不会尝试从 PDF、图像、音频或聊天附件自动提取内容。二进制原件不执行，敏感内容检测无法识别所有秘密，导入范围应排除凭据和无权保存的资料。

每批最多 128 份记录，传输上限 12 MiB。每份最多 2,048 条文字、规范化记录约 3 MB、单附件约 5 MB、不同附件合计 6 MB。单条最多 50 万字符。超出时缩小选择，按批次重试。当前保存可见原文快照和可选原件，尚无全盘扫描或增量同步守护进程。

### 事件与事实的输入

`prepare` 输出也可与其他来源一起组成 `records`。下例所引的来源和条目必须真实存在，且版本正确。`confirmed` 要求有用户原话，`verified` 要求有日志作者或工具证据。服务检查结构和来源角色，具体语义由审核人核对。

```json
{
  "records": [{
    "key": "return-1",
    "kind": "event",
    "title": "合成退盘事件",
    "occurred_at": "2022-12-25T16:00:00+08:00",
    "labels": {"devices": ["QZ-007"], "topics": ["资料迁移"]},
    "status": "reported",
    "summary": "用户报告已退回六块盘，资料迁移过。",
    "unknowns": ["目的地", "恢复验证"],
    "evidence": [
      {"key": "chat-1", "revision": 1, "entry": "u1"},
      {"key": "log-1", "revision": 1, "entry": "body"}
    ]
  }]
}
```

如需发布，所有者用 `echome archive publish notice.json` 指定 `key`、`revision`、`recipient`、`summary`、`triggers` 和 `expires_at`。仅允许有依据且当前可用的事件或事实。摘要人工作出，不自动附带原文 ID、反向链接、附件或姓名。期限最多 90 天且不得超过该成员的授权到期时间。该机制为按需拉取，无法证明对方已经阅读。`fetched_at` 只代表接口取回，`acknowledged_at` 代表该成员明确回执。`echome archive revoke NOTICE_ID` 停止未来取回，已读或被外部保存的内容无法远程收回。

## 接口和读法

统一使用 `POST /api/v1/archive/{operation}`，数据放 JSON 正文。返回 `archive=echome.archive.v1`、`action`、`evidence_only=true` 和 `data`。操作包括 `read`、`preview`、`apply`、`attachment`、`publish`、`ack`、`revoke`、`export`、`restore`、`reindex`。输入字段见[严格契约](../hub/app/schemas/archive.py)。不接受调用方自行声明身份或静默忽略不适用的过滤条件。

`echome archive read` 从文件或 stdin 接收以下 JSON。专用 MCP 的 `echome_archive_read` 使用相同参数。成员工具只提供 `inbox`，另有 `echome_archive_ack` 接收 `notice_id` 和 `confirmed=true`。所有者管理与导入操作未暴露为 MCP 工具。

| 问题 | 请求示例 |
| --- | --- |
| 我当时怎么说 | `{"action":"recall","query":"那批盘怎么处理的","role":"user","expected_sources":["chat","journal"]}` |
| 看那句话的上下文 | `{"action":"get","key":"chat-1","revision":1,"entry":"u1","surrounding":2}` |
| 指定月内最早的发言 | `{"action":"timeline","after":"2022-12-01T00:00:00+08:00","before":"2023-01-01T00:00:00+08:00","order":"oldest"}` |
| 我最早提到“备份目标”的原话 | `{"action":"timeline","role":"user","query":"备份目标","order":"oldest","limit":1}` |
| 所有无项目设备 | `{"action":"browse","unassigned":true,"facet":"devices"}` |
| 各月有多少个已归档的无项目事件 | `{"action":"browse","kind":"event","unassigned":true,"facet":"month"}` |
| 按标签找相关资料 | `{"action":"browse","labels":{"devices":["QZ-007"]}}` |
| 标题含“迁移”的资料 | `{"action":"browse","query":"迁移"}` |
| 哪些地方修订过 | `{"action":"history","key":"chat-1"}` |
| 当时已知什么 | `{"action":"state","state_key":"qz007.backup","as_of":"2022-12-25T08:00:00Z","known_at":"2022-12-26T08:00:00Z"}` |
| 仅查本人的相关提示 | `{"action":"inbox","query":"核对 QZ-007","unread":true}` |
| 所有者检查实收 | `{"action":"receipts","key":"return-1"}` |

召回片段最多 240 字符，使用返回的 `ref` 加 `action=get` 读取精确原文，按 `next_offset` 继续。部分来源缺失会在 `coverage.missing` 中显示。已存快照的存在仅表示已有资料，不证明来源完整或实时可用。默认无支持时返回空列表，显式 `explore=true` 可在没有命中时另列最多三条 `unverified_leads`，仅供逐条核对。不得将相似度当置信概率、把无命中当从未发生或将历史同意扩大到当前动作。

## 长期保存与恢复

```bash
echome archive export personal.jsonl
echome archive verify personal.jsonl --sha256 "$SAVED_DIGEST"
echome archive unpack personal.jsonl personal-tree --sha256 "$SAVED_DIGEST"
echome archive repack personal-tree recovered.jsonl --sha256 "$SAVED_DIGEST"
cmp personal.jsonl recovered.jsonl
```

`SAVED_DIGEST` 是导出时单独保存的流校验值，覆盖头部和全部版本行，不含末尾校验行。它与整份文件的 `sha256sum` 不同。导出固定逻辑末位，逐个读取不可变版本。文件是明文，请在合适的受保护介质上保存。校验值检测损坏，无法替代可信来源、独立副本和恢复演练。

```text
personal-tree/
├── catalog.json               当前版本入口和标识映射
├── versions/000000000001.json 来源、时间、版本、证据与原始文件名
├── texts/<sha256>.txt         可直接阅读的 UTF-8 原文
├── attachments/<sha256>.bin   按内容摘要保存的附件原件
└── views/
    ├── unassigned.json        未挂项目的记录键
    ├── history.json           记录键和修订号到具体版本文件的映射
    ├── references.json        最新结论指向被引用的原始版本文件和条目
    ├── state_key.json         同一状态的先后记载，需按生效时间和证据判定
    └── 其余六个 JSON 视图      月份、类型、人物、设备、主题、项目
```

离线工具按生成的数字与摘要命名文件，原始文件名从不用于落盘路径。`views` 为派生数据。重新打包只依赖目录清单头、版本和正文对象。用独立工具保存和恢复的实测见[验收记录](evals/archive-20261226.md)。

在已获授权的**空目标**配置独立的所有者身份后，执行 `echome archive restore recovered.jsonl --sha256 "$SAVED_DIGEST"`。先校验整包，再逐版本按原顺序恢复。中断可重跑，仅允许已存在的相同前缀。恢复完成前不向读者开放。再次导出并对比，必要时 `echome archive reindex`。目录、关系、版本和原件随记录恢复。访问凭据、已发摘要、回执与访问日志不随档案搬迁。撤权以当前授权文件为准。历史删除、备份清除和法律保留未实现，需要另行确认范围，不能靠撤回通知替代删除。

## GEN-04 与回退

| 迁移编号／脚本 | 对象和变化 | 历史数据去向和默认值 | 环境及状态 | 核验 | 恢复办法 |
| --- | --- | --- | --- | --- | --- |
| [022](../hub/alembic/versions/022_private_evidence_archive.py) | 从 021 依次新增访问日志、附件、版本、通知和段落五表及其索引与引用 | 不变更旧表、外键和索引，不回填旧记录。新表为空，能力默认关闭 | 在一次性 PostgreSQL 16 + pgvector 空库及带旧记录的验证库验收。各部署以实际 schema 为准 | 旧记录整行摘要、原外键和原索引保持一致。空表可退回 021 再升级。存在访问日志后退回被拒绝，数据保留 | 未提交时由事务回滚。有数据时清空档案授权文件配置并重启对应 Hub，停用客户端配置，保留五表。不要直接删表 |

仓库 Compose 的 Hub 启动命令会运行 `alembic upgrade head`。应用新源码到生产前需单独确认结构升级、备份与恢复、独立身份和真实资料范围。普通软件回退保留档案表和旧记录。使用旧应用时，保留能够识别 022 的迁移目录或单独启动应用，避免旧版迁移器解析未知版本。关闭入口不会清理磁盘上的快照、附件与备份。
