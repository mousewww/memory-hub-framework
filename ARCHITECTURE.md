# Memory Hub Framework — 架构底

纯 Python 标准库 + 单文件 SQLite 的可移植个人记忆中枢框架。无第三方运行依赖，不含任何用户内容或凭证，可在 Windows 本机与 Linux 云服务器上运行同一套代码。

## 架构图

`mermaid
flowchart TB
    Clients["接入端：opencode / 其他 Agent / mh.py CLI / 源快照"]

    subgraph Entry["入口 / 接口层"]
        Server["cloud_server.py<br/>HTTP · /health · /mcp · Bearer"]
        MCP["mcp_server.py<br/>17 个 MCP 工具 · JSON-RPC"]
        Query["hub_query.py / stdio"]
    end

    subgraph Retrieval["检索与问答"]
        Recall["hub_recall · fast_read<br/>FTS5 + trigram/LIKE + 层间融合"]
        EventSearch["event_build.search<br/>反馈加权 · event_ts 过滤"]
        Assist["hub_feedback · hub_aliases · hub_state_context<br/>memory_tree · embed_index 可选"]
    end

    subgraph Extract["抽取与蒸馏"]
        LLM["hub_llm.py<br/>opencode run --agent distill<br/>限额回退 + 冷却重探"]
        EventBuild["event_build.build<br/>逐字引文 / user-only / 时间校验"]
        Tree["memory_tree · pipeline<br/>分段断点 · L0/L1 合成 · 状态维护"]
    end

    subgraph Ingest["摄取与同步"]
        Sync["sync_cloud.py<br/>增量游标 · 文件锁"]
        Sources["hub_sources.py<br/>多源适配白名单"]
        IngestCore["hub_ingest · hub_noise<br/>content_hash · 冲突留痕 · 噪声标记"]
    end

    subgraph Base["领域底座"]
        Core["hub_core.py<br/>SCHEMA · 版本 · L0 历史 · 时间工具"]
        DB[("SQLite WAL · data/hot-memory.db<br/>L3 原文 · L2 摘要 · L1 主题 · L0 画像<br/>事件索引 · 时序状态 · 金字塔 · 审计")]
    end

    Config["可移植性边界：src/hub_config.py<br/>.env / 环境变量 · 路径 · 模型 · 锁 · 调度 · 时区 · 词表"]
    Ops["调度与运维<br/>systemd timer / Windows 任务计划<br/>auto · backup · health · audit · QC"]

    subgraph Deploy["双端部署拓扑"]
        Cloud["云服务器 Linux<br/>24×7 权威 MCP 服务"]
        Local["本机 Windows<br/>离线重算 / 开发迭代"]
        Cloud <-->|"备份 / 快照同步"| Local
    end

    Clients --> Server --> MCP --> Recall
    MCP --> Query
    Recall --> EventSearch
    Recall --> Assist
    MCP --> LLM
    MCP --> Sync
    LLM --> EventBuild --> DB
    LLM --> Tree --> DB
    Sync --> Sources --> IngestCore --> Core --> DB
    DB -.-> Recall
    DB -.-> EventSearch
    Config -.-> Entry
    Config -.-> Retrieval
    Config -.-> Extract
    Config -.-> Ingest
    Config -.-> Base
    Ops -.-> Extract
    Ops -.-> Ingest
    Ops -.-> Base
    Cloud -.-> Server
    Local -.-> Server

    classDef cfg fill:#fff8ec,stroke:#efd3a3,color:#8a5300;
    classDef ops fill:#f2f8f4,stroke:#c4dfcd,color:#1c623d;
    classDef db fill:#eef2f7,stroke:#c7d2e0,color:#2b4263;
    class Config cfg;
    class Ops ops;
    class DB,Core db;
`

> 图源（单一维护点）：[docs/architecture.mmd](docs/architecture.mmd) · 其余两张：[docs/business-architecture.mmd](docs/business-architecture.mmd) · [docs/runtime-flow.mmd](docs/runtime-flow.mmd)

## 1. 设计边界

```
┌──────────────────────────────────────────────────────────────────┐
│  配置与 OS 适配边界：src/memory_hub/hub_config.py                            │
│  .env / 环境变量 → 路径、模型、端口、锁、调度、时区               │
├──────────────────────────────────────────────────────────────────┤
│  入口层      mh.py (统一 CLI) / cloud_server.py (HTTP + MCP)      │
│  接口层      mcp_server.py (JSON-RPC MCP 工具) / hub_query.py     │
├──────────────────────────────────────────────────────────────────┤
│  检索层      hub_recall.py · fast_read.py · event_build.search    │
│              memory_tree.py · hub_feedback.py · hub_aliases.py    │
│              hub_state_context.py · embed_index.py (可选向量)     │
├──────────────────────────────────────────────────────────────────┤
│  抽取层      hub_llm.py (opencode CLI / HTTP API + 模型回退)      │
│              event_build.py (事件抽取与强校验) · memory_tree.py   │
├──────────────────────────────────────────────────────────────────┤
│  摄取层      sync_cloud.py · receive_snapshot.py · receive_legacy │
│              hub_sources.py · hub_ingest.py · hub_noise.py        │
├──────────────────────────────────────────────────────────────────┤
│  领域底座    hub_core.py (SCHEMA / 版本 / L0 历史 / 时间工具)     │
│              单文件 SQLite WAL：data/hot-memory.db                │
└──────────────────────────────────────────────────────────────────┘
```

源码是标准 Python 包 `src/memory_hub/`（`__init__.py` / `__main__.py` / `cli.py`），内部模块以 `from memory_hub import ...` 互引；根目录 `mh.py` 是薄入口，`pyproject.toml` 提供 `memory-hub` 命令。这样既能 `python mh.py <job>` 直接跑，也能 `pip install -e .` 作为库安装。

## 2. 数据分层（SQLite 表族）

| 层 | 核心表 | 职责 |
|---|---|---|
| L3 原文 | `conversations`, `messages`, `messages_fts` | 逐条消息为唯一事实源；`is_noise/noise_kind` 标记机器噪声但不删原文 |
| L2 摘要 | `l2_digests`, `l2_fts`, `l2_vectors`, `l2_segment_checkpoints` | 会话级蒸馏；长文本连续分段 + 断点续跑 + 引文逐字校验；`manual` 永不覆盖 |
| L1 主题 | `l1_topics`, `l1_fts` | 由 L2 合成主题卡 |
| L0 画像 | `l0_profile`, `l0_profile_history` | 长期字段与版本历史（含变更原因/证据） |
| 事件旁路 | `event_index`, `event_fts`, `event_conv_state`, `event_attempts`, `event_reextract_v21` | 结构化事件；入库强校验（逐字引文、user-only、时间语义、row_ids 收窄） |
| 金字塔 | `memory_nodes`, `memory_nodes_fts`, `memory_leaf_summaries` | domain → cluster → leaf 分层导航与摘要缓存 |
| 时序状态 | `memory_states`, `state_change_log` | `stated_at / effective_from / valid_to` 三层时间语义 |
| 检索反馈 | `retrieval_feedback`, `entity_aliases`, `query_embedding_cache` | 好/坏查询权重、别名扩展、查询向量缓存 |
| 人工确认 | `user_endorsements`, `pending_confirmations` | 「AI 提出 + 用户认同」的双重出处背书；不确定项待确认队列（确认/驳回/撤回），不伪造用户事实 |
| 影响面分级与两层画像 | `profile_impacts`, `recent_focus`, `critic_runs` | 事件按 `trivial / recent_focus / core_profile / uncertain` 分流；长期画像与带时效的近期关注分离；管理员 C 复核留痕 |
| 审计/运维 | `hub_versions`, `hub_receipts`, `hub_sources`, `hub_digest_log`, `sync_cursors`, `v21_ops_state`, `l2_distill_attempts` | 增量同步、冲突留痕、批处理状态 |

时间语义分离：`stated_at`（证据消息时间）、`event_ts`（事件发生时间）、`created_at`（索引生成时间）。

## 3. 核心链路

1. **摄取**：源快照（SQLite 或 JSON 批次）→ `content_hash` 比对 → 单事务写入 → `rule/extract-v2` 占位摘要。省略不推断删除；冲突进 `hub_versions` 留痕。
2. **蒸馏**：`l2_run.py` / `l2_orchestrator.py` → `hub_llm.distill_l2` -> `opencode run --agent distill`（prompt 走 stdin 规避 ARG_MAX）→ 免费档限额自动回退并进入冷却 → 引文逐字校验 → 可选 `embed_index.py` 刷新向量。
3. **事件**：`reextract.py` → `event_build.build` → 引文/角色/时间强校验后入库。
4. **状态与画像**：`state_maint.py` 基于已校验事件维护状态并生成新版 L0。
5. **检索**：`mcp_server.py` 暴露工具；关键词 FTS/trigram/LIKE 融合为主，反馈规则与别名参与打分，语义向量仅在候选不足时作为弱补充（可选）。
6. **运维**：备份 + 恢复演练 + 凭证模式扫描 + 健康探针 + 每日 MCP/质检报告；自动运维有文件锁、并发与内存保护。

## 4. 可移植性设计

- **路径**：全部由 `hub_config` 解析（`MEMORY_HUB_DATA` / `DB` / `INBOX` / `BACKUPS` / `PROFILES` / `LOCK`），默认落在项目根 `data/`，不写死任何机器路径。
- **锁**：`hub_config.file_lock()` 统一封装 `fcntl.flock`（POSIX）与 `msvcrt.locking`（Windows）。
- **进程/内存探测**：`hub_config.other_runners()`、`mem_available_mb()` 双平台实现。
- **调度**：`hub_config.schedule_retry()` 优先 `systemd-run`，Windows 用 `schtasks`，否则优雅跳过。
- **任务协调器**：`src/memory_hub/hub_coord.py` 提供全局单持有者租约（`.coord.lock` + `.coord.owner`）、心跳/TTL 与死 PID 恢复、触发标记幂等消费和 `coord_events` 审计；A/B/C 与人工确认全部串行获取租约，忙时跳过不重试，避免多端或定时器重叠写库。
- **三层管理员与写读分流**：`src/memory_hub/hub_profile.py` 对事件做影响面分级（日常流水不碰画像；意向/近期关注进 `recent_focus` 带时效；重大既成事实走 `core_profile` 版本化；拿不准进 `profile_review`），`src/memory_hub/hub_critic.py` 作为管理员 C 回原对话复核，高置信裁定、否则推送人工核对。读取时 `memory_profile` / `mh.py profile` 默认只给长期画像 + 近期关注，具体问题再下钻金字塔。
- **人工确认闭环**：`src/memory_hub/hub_review.py` 在摄取时识别纯确认回复（「对啊 / 就是这样」），关联紧邻的助手推测，存 `user_endorsements`（双出处、不写进 `event_index`），并把待升级背书、低置信事件、冲突等放入 `pending_confirmations`；`mh.py review` 与 MCP `memory_review` 定期输出清单并回写决定，已确认背书以带出处的「用户确认过的推断」注入 `hub_feedback.load_rules`。
- **按需 LLM 宿主**：`src/memory_hub/llm_session.py` 提供 `opencode_host()` 上下文，支持 `batch`（批次内临时 `opencode serve`，结束/空闲自动关闭，子进程经 `MEMORY_HUB_LLM_SERVER_URL` 复用）、`standalone`（每次 `opencode run --standalone`）、`daemon`（兼容旧常驻服务）；`src/memory_hub/hub_wake.py` 让摄取端只落轻标记并叫醒有界批次，不在同步链路里运行重活。
- **模型**：模型 ID、免费档前缀、新鲜模型家族规则、agent 名全部配置化，不绑定具体厂商。
- **领域词表**：同义词与别名支持从 `MEMORY_HUB_SYNONYMS` / `MEMORY_HUB_ALIASES` JSON 注入，框架本身只带通用默认词。
- **凭证**：只从环境变量或本地忽略文件（`.env` / `embed.env` / `llm.env`）读取，仓库内无密钥。

## 5. 部署拓扑

同一份代码支持两种形态，也可混用：

- **云端常驻（推荐主实例）**：Linux + systemd，公网或内网 MCP 端点 `:8765`，定时器驱动同步/树/向量/备份/自动运维。适合 24×7 可用与多端共享。
- **本机开发或重算**：Windows + 任务计划，`127.0.0.1:8765` 或 stdio MCP，使用独立 `MEMORY_HUB_DATA` 目录。适合大批量蒸馏、审计、框架迭代，结果通过备份/快照回写主实例。
- **混用**：云端保存权威库与常驻服务，本机拉备份在副本上重算并回传；也可两端各自维护独立库。

详见 `README.md` 与 `deploy/`。

## 6. 迭代扩展点

- 新增数据源：在 `hub_sources.py` / `sync_cloud.py` 增加适配器，并加入 `MEMORY_HUB_ALLOWED_SOURCES`。
- 新增 LLM 后端：`hub_llm.py` 保留 `opencode` CLI 与 HTTP API 两条路径，可按同一返回协议扩展。
- 新增 MCP 工具：`mcp_server.py` 中注册工具名与 handler；`receive_snapshot.py` 的中继白名单由 `MEMORY_HUB_RELAY_TOOLS` 控制。
- 新增领域词：外置 JSON 词表，避免把个人/业务词硬编码进框架。
- 测试：全部使用临时 SQLite，`python -m unittest discover -s tests -v` 可在任意平台离线运行。
