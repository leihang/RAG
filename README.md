# EKBS — 企业知识中枢

部门级 RAG 知识库：文档入库、部门 ACL 检索、钉钉问答与管理台一体。Python / FastAPI / SQLite，无 Docker，macOS 上用 launchd（开发机用同入口脚本）托管四个常驻进程。

```
文档 → 解析 → 分块 → 向量化 → 入库
                              ↓
提问 → 权限过滤 → 混合检索 → 精排 → 生成 → 引用校验
```

## 能力概览

- **入库**：MinerU（PDF/图片）+ Office/文本/代码；解析队列与管理台导入
- **检索**：FAISS 分片 + FTS5，alpha 融合与云端 rerank；表格观测与固定窗分块
- **权限**：部门可见性、密级、C5 闸门；无凭证拒答、越权不泄漏
- **接入**：钉钉 Stream 机器人 + H5；React 管理台（上传、解析、权限、调试）
- **运维**：四服务（api / worker / scheduler / dingtalk）、备份恢复、冒烟与 CI 门禁

## 架构

```mermaid
flowchart LR
  ingest[Ingest] --> worker[worker]
  worker --> db[(SQLite + FAISS)]
  user[User / DingTalk] --> api[api]
  api --> retrieve[Retrieval]
  retrieve --> db
  api --> llm[Cloud LLM]
  dingtalk[dingtalk] --> api
  scheduler[scheduler] --> db
```

| 进程 | 入口 | 职责 |
|------|------|------|
| api | `uvicorn ekbs.main:app` | HTTP API、问答、管理台静态资源 |
| worker | `python -m ekbs.worker` | 解析与入库队列（并发硬约束为 1） |
| scheduler | `python -m ekbs.scheduler` | 定时任务（清理、对账、指标等） |
| dingtalk | `python -m ekbs.stream` | 钉钉长连接适配器 |

## 技术栈

- **运行时**：Python 3.11（开发）、生产布局见 `deploy/`（常为 3.12）
- **服务**：FastAPI、SQLAlchemy + aiosqlite、FAISS、jieba/FTS5
- **模型**（`config/application.cloud.yaml`）：嵌入 `qwen3.7-text-embedding-flash@1024`、精排 `qwen3.7-text-rerank`、生成 `deepseek-flash`；视觉/多模态另见配置
- **前端**：`ekbs-admin-web/`（React + Vite + Ant Design Pro）
- **部署**：launchd plist，密钥仅来自环境 / `~/.ekbs/secrets.env`（权限 600）

## 快速开始

```bash
python3.11 -m venv .venv
.venv/bin/pip install -r requirements.txt -r requirements-dev.txt

cd ekbs-admin-web && npm install && npm run build && cd ..

export EKBS_CONFIG=config/application.dev.yaml
export EKBS_INTERNAL_TOKEN=dev-internal-token   # 仅本地联调

.venv/bin/python -m ekbs.tools.init_db
.venv/bin/python -m ekbs.tools.seed_demo

bash scripts/dev_services.sh start all
bash scripts/dev_services.sh status
```

问答示例（需服务已启动）：

```bash
ALICE=$(sqlite3 var/index/ekbs.db "SELECT user_id FROM ekbs_user WHERE dingtalk_userid='demo_alice';")
curl -s localhost:8000/readyz
curl -s -X POST localhost:8000/api/v1/qa/chat \
  -H 'Content-Type: application/json' \
  -H "X-Internal-Token: $EKBS_INTERNAL_TOKEN" \
  -H "X-Internal-User-Id: $ALICE" \
  -d '{"question":"年假有多少天","stream":false}'
```

真实云端链路：将 `EKBS_CONFIG` 改为 `config/application.cloud.yaml`，并确保已 `source ~/.ekbs/secrets.env`（`dev_services.sh` 会自动加载）。缺密钥应显式失败，勿静默降级。

## 配置与依赖

| 文件 | 用途 |
|------|------|
| `config/application.dev.yaml` | 本地 mock 模型，离线可测 |
| `config/application.cloud.yaml` | 真实云端模型与检索阈值 |
| `requirements.txt` | 运行时依赖 |
| `requirements-dev.txt` | 测试与静态检查（pytest / ruff / mypy 等） |
| `deploy/requirements.txt` | 生产安装清单（权威版本口径） |

配置由环境变量 `EKBS_CONFIG` 指向 YAML；`EKBS_*__*` 可覆盖单项。`pyproject.toml` 的 `dependencies` 故意留空，避免与上述清单双写漂移。

**文档类型**：解析引擎注册于 `ekbs/ingest/parser.py`（`SUFFIX_ENGINES`）。HTTP 上传另受 `limits.file_ext_whitelist` 约束（通常窄于 CLI 批量导入）。

## 测试与门禁

```bash
.venv/bin/python -m pytest tests/ -q          # 当前约 1597 用例；默认不出网
.venv/bin/ruff check .
bash scripts/dev_smoke.sh --with-qa --redline # Schema / 四服务 / 无凭证与越权红线
bash scripts/ci.sh --no-coverage              # 与 GitHub Actions 同口径
bash scripts/github_push_prep.sh              # 推远端前本地预检
```

上线接收检查：`bash scripts/acceptance.sh`（输出 READY / NOT-READY）。

## 仓库结构

| 路径 | 说明 |
|------|------|
| `ekbs/` | 主包（API、入库、检索、权限、钉钉、工具） |
| `ekbs-admin-web/` | 管理台前端 |
| `tests/` | 契约与回归测试 |
| `config/` | 开发 / 云端 YAML |
| `deploy/` | 生产安装、launchd、回滚与 Runbook |
| `docs/spec/` | 实现规格（10–60 编号） |
| `scripts/` | 开发服务、冒烟、CI、演练脚本 |
| `sql/` | Schema（与 `deploy/sql/` 对齐） |

给编码助手的硬约束与改动纪律见 [`AGENTS.md`](AGENTS.md)。

## 安全红线

1. **无凭证不得问答**：相关接口无有效身份应返回 401；钉钉适配器缺凭据/未连接时 `/readyz` 须诚实为不可用。
2. **越权数据不得出现在检索结果**：权限过滤与 C5 闸门不可绕过。
3. **密钥不进仓库**：只放环境变量或本机 `~/.ekbs/secrets.env`；示例见 `config/secrets.env.example`。
4. **`parse.worker_concurrency` 保持为 1**：MinerU 内存峰值叠加会打满机器。

## 文档

| 文档 | 内容 |
|------|------|
| [docs/spec/10-retrieval-permission.md](docs/spec/10-retrieval-permission.md) | 检索与权限 |
| [docs/spec/20-ingest-chunking.md](docs/spec/20-ingest-chunking.md) | 入库与分块 |
| [docs/spec/30-api.md](docs/spec/30-api.md) | API 契约 |
| [docs/spec/40-cloud-models.md](docs/spec/40-cloud-models.md) | 云端模型 |
| [docs/spec/50-dingtalk.md](docs/spec/50-dingtalk.md) | 钉钉接入 |
| [docs/spec/60-model-pricing.md](docs/spec/60-model-pricing.md) | 模型定价 |
| [docs/正式路径-怎么起.md](docs/正式路径-怎么起.md) | 真实云端启动 |
| [deploy/README.md](deploy/README.md) | 生产部署 |
| [变更记录.md](变更记录.md) | 版本变更摘要 |
| [AGENTS.md](AGENTS.md) | 贡献 / Agent 工作约定 |

## 许可证

本仓库未声明开源许可证，保留所有权利。使用、分发或二次开发前请与仓库所有者确认。
