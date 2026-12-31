# Memory Hub Framework

[English](README.md)

一个**可移植、零第三方运行依赖**的个人记忆中枢框架：用单文件 SQLite 存 L0 画像 / L1 主题 / L2 摘要 / L3 原文与结构化事件，通过 HTTP + MCP 对外提供服务；模型后端由使用者自配（默认 OpenAI 兼容 API，可选本地模型或 opencode CLI 适配器）。仓库**不含任何用户数据、凭证或业务词表**。

- 纯标准库（Python ≥ 3.10），Windows / Linux 同构
- 事实强校验：逐字引文、`user-only`、三层时间语义、AI 分析与用户事实分离
- 分层记忆 + 事件台账 + 金字塔 + 检索反馈 + 背书双出处 + 人工确认写回
- 三层管理员、两类画像、零打扰成长、单写者租约、统一 `run_id` 观测
- 15 个核心 MCP 工具（启用财务桥接时另加 2 个可选工具），按配置和中继权限展示 · 离线单元与回归测试 · MIT 许可

## 5 分钟上手

```bash
git clone <your-repo-url> memory-hub-framework
cd memory-hub-framework
python examples/quickstart.py        # 离线演示：入库 → 影响面分级 → MCP 调用（无需任何 key）
python mh.py --init                  # 创建 data/ 并查看解析后的配置
cp .env.example .env                 # 自行填写模型、端口、token
python mh.py serve                   # 启动 HTTP + MCP（默认 127.0.0.1:8765）
python -m unittest discover -s tests -v
```

安装为命令：`pip install --no-deps -e .` → `memory-hub --help`。

### 用 Docker Compose 启动

```bash
cp .env.example .env           # 填写 MEMORY_HUB_TOKEN 与模型地址/密钥
docker compose up -d           # HTTP + MCP 监听 127.0.0.1:8765，数据持久化到 ./data
curl -H "Authorization: Bearer $MEMORY_HUB_TOKEN" http://127.0.0.1:8765/health
```

## 文档

| 主题 | 位置 |
|---|---|
| 功能详解（模型配置、三层管理员、成长层、协调、MCP、账本桥接） | [docs/FEATURES.md](docs/FEATURES.md) |
| 架构底与模块边界 | [ARCHITECTURE.md](ARCHITECTURE.md) |
| Linux 部署（systemd） | [docs/DEPLOY_LINUX.md](docs/DEPLOY_LINUX.md) |
| Windows 部署（任务计划） | [deploy/windows/README.md](deploy/windows/README.md) |
| 业务功能架构图 | [docs/business-architecture.mmd](docs/business-architecture.mmd) |
| 运行时流程图 | [docs/runtime-flow.mmd](docs/runtime-flow.mmd) |
| 代码模块架构图 | [docs/architecture.mmd](docs/architecture.mmd) |
| 配置模板 / 本地模型 / MCP 示例 | [.env.example](.env.example) · [examples/](examples/) |
| 贡献、安全与变更记录 | [CONTRIBUTING.md](CONTRIBUTING.md) · [SECURITY.md](SECURITY.md) · [CHANGELOG.md](CHANGELOG.md) |

## 包结构

```
mh.py                      薄入口（兼容 systemd / 直接运行）
pyproject.toml             包元数据与 memory-hub 命令
src/memory_hub/
  hub_config.py  hub_schema.py  cli.py    配置、加性 Schema、CLI
  core/          SQLite L0-L3、摄取、检索、金字塔、向量、反馈
  llm/           LLM 适配、按需宿主、角色提示词、预算
  events/        事件抽取与检索
  server/        HTTP + MCP 服务与快照接收
  managers/      画像分级、复核 Agent、确认写回、成长、协调、观测
  pipeline/      自动运维、批处理、备份、健康检查、报表
deploy/           systemd / windows / opencode 模板
docs/  examples/  tests/
```

## License

MIT（见 [LICENSE](LICENSE)）。
