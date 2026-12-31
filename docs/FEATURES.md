# 功能详解

README 保留最小上手路径，这里展开各项机制。

## 模型后端（完全由你自己配置）

框架**不预设任何厂商端点、订阅或模型名**，所有凭证和地址来自你自己的 `.env` / 环境变量；默认后端是 `api`（任意 OpenAI 兼容端点）：

1. **纯本地模型（隐私优先）**：`MEMORY_HUB_LLM_BACKEND=api` + 本机 Ollama / vLLM 的 OpenAI 兼容地址，见 `examples/local-llm.env.example`，数据不出本机；
2. **自己的 API**：同样走 `api` 后端，填自选服务商的 `MEMORY_LLM_BASE/KEY/MODEL`；支持 `fallback_models` 自动切换与按角色每日调用预算（`MEMORY_HUB_LLM_BUDGET_<ROLE>`）；
3. **opencode CLI（可选适配器）**：显式设置 `MEMORY_HUB_LLM_BACKEND=opencode` 后启用，复制 `deploy/opencode/distill.md` 到 agent 目录，用 `MEMORY_HUB_MODEL` 指定你在 opencode 里配好的模型（可全是本地模型）。

Embedding 为可选项，不配置时检索退回纯关键词通道。`MEMORY_HUB_MODEL_FAMILY` 与 `MEMORY_HUB_FREE_PREFIX` 默认为空，不绑定任何厂商前缀。

## 三层管理员与两类画像

写路径按「影响面」分级，读路径默认只注入两张卡：

- **管理员 A（增量处理）**：新记忆进来才被叫醒，负责降噪、L2 摘要、事件抽取；日常流水判 `trivial`，不碰画像。
- **两类画像**：`core_profile`（长期画像，仅重大变动如职业/住处，带版本历史）＋ `recent_focus`（近期关注/意向，带可配置时效窗口）。普通聊天默认拉这两块（`memory_profile`、`python mh.py profile`），明确问某件事再下钻金字塔找原话。
- **管理员 B（画像维护）**：平时长睡，A 批次末尾出现画像级候选才干活；事件分级记在 `profile_impacts`，意向与既成事实分开（`memory_states`）。
- **管理员 C（复核，三级升级）**：画像级改动拿不准时，`python mh.py critic` 先做确定性原文扫描；仍 `unsure` 且开启 `MEMORY_HUB_CRITIC_AGENT=1` 或 `mh.py critic --agent` 时，启动**只读 Agent**（`roles.install_agents()` / `deploy/opencode/agents/critic.md`，仅放行 7 个记忆读取工具，最多 6 轮）回对话多步取证；每条 `row_id + quote` 由代码逐字复验后才采信；仍不清楚则推送 webhook 并留在待确认清单。全过程写入 `critic_runs`。

## 用户确认与统一写回

系统不把 AI 的推测伪装成用户事实：用户回「对啊 / 就是这样」时，`hub_review.py` 记录 **user_endorsements**（助手原话 + 用户原话 + 强度），并进入 `pending_confirmations`；低置信事件与状态冲突也会入队。

- `python mh.py review --collect [--notify]`：收集信号、输出清单到 `profiles/review_latest.md`；
- `python mh.py review --answer 1 confirm`（或 `reject` / `expire`）：走统一写回器 `hub_writeback.py`——画像级确认写 `memory_states(profile.verified_change)` + `state_change_log`，驳回记 `profile_impacts(rejected)`；低置信事件确认升级 `event_index.confidence`；背书确认后以带出处的「用户确认过的推断」注入相关查询；
- 过期条目自动忽略（默认 14 天）；MCP `memory_review` 默认只返回清单（list/digest），确认/驳回必须由人经 CLI `mh.py review --answer <ID> confirm|reject` 完成（设 `MEMORY_HUB_MCP_REVIEW_DECISIONS=1` 才允许 MCP 决策，且不授予结构化字段写入）。

## 零打扰成长层

`hub_growth.py` + `python mh.py growth`（自动运维每日运行）：从 `mcp_calls.jsonl` 的零命中/耗时/短时间反复召回，以及日常对话里的**自然纠正**自动提炼弱信号、生成 `growth_signals` 与回归评测集、写 `profiles/growth_latest.md`。只有纠正与当前状态冲突时才进待确认队列。**不要求打标、不自动改任何事实或画像**。

## 任务协调（串行、可恢复、可审计）

`hub_coord.py` 给 A/B/C 与人工确认用**同一把全局租约**：同一时刻最多一个管理员持有 `.coord.lock` / `.coord.owner`，忙时跳过并留痕（`coord_events`）。支持心跳与 TTL，崩溃后由下一次运行识别死 PID / 过期租约并恢复；触发标记只在租约内消费一次。统一的 `run_id` 贯穿 `ops_events` 与 `mcp_calls.jsonl`。

## 按需 LLM 宿主（CLI 模式）

默认 `MEMORY_HUB_LLM_HOST_MODE=batch`：平时不留几百 MB 的 opencode 后台；新记忆进来时同步只落轻标记，叫醒器触发一批有界维护任务，批次开始临时起 `opencode serve`，结束或空闲超时自动关闭；起不来自动退到 `standalone`。`api` 模式下不启动任何 opencode 进程。Linux 用 `deploy/systemd/units/memory-hub-wake.path` 监听标记，Windows 由摄取钩子调用 `schtasks`。

## 外部账本桥接（可选，默认关闭）

读快照与写账由独立开关和凭证控制。直连工具目录只展示已配置的能力，SSH 中继再按原有白名单过滤。导入、重放、提炼和画像维护不触发记账。

- `memory_finance_snapshot` 只读取带来源、版本和时间的聚合快照。没有有效快照时，当前金额未知，不能用旧对话推算。
- `finance_record` 默认关闭。调用方为每个独立操作分配唯一 `requestId`，重试必须复用原编号、日期和原始内容。同额的两次购买要用两个编号。单据冲突或回执不明时先核对账本，禁止换号盲重试。
- 必填字段为 `date`、`type`、`account`、`amount_yuan` 和 `requestId`。金额使用人民币元，最多两位小数。收支须传 `category`，备注 `note` 可选。转账、借款和还款须传目标账户 `toId`。还款手续费可传 `fee_yuan`（元）或 `fee`（整数分），两者只能选一项。退款须传原支出字符串编号 `originalId`，由账本核验日期和累计退款。
- 升级前请先更新 MCP 调用方。旧 Python 直调未传编号时保留按内容去重并返回 `legacy_content_key=true`，可能合并同额同内容的独立交易。新集成请显式传编号并使用 `require_operation=True`。

## 接入 MCP

HTTP 端点 `POST /mcp`（JSON-RPC 2.0），需 `Authorization: Bearer <MEMORY_HUB_TOKEN>`；`GET /health` 探活。示例见 `examples/opencode-mcp.json`；也可 stdio 运行 `python mh.py mcp`。

## 本机跑还是云端跑？

| 维度 | 本机（桌面机） | 低配云服务器 |
|---|---|---|
| 算力/内存 | 多核、16–32GB+，适合重算与开发 | 1–2 核 / 1–2GB，适合常驻服务 |
| 可用性 | 随开机/登录 | 24×7 systemd timer + 端点 |
| 数据 | 放副本做实验 | 放权威库和每日备份 |

建议组合：云端作 24×7 权威 MCP 服务，本机用备份副本跑重活与框架迭代，再同步回云端。单机使用则直接本地运行即可（`deploy/windows/register_tasks.ps1` 可注册同类定时任务）。
