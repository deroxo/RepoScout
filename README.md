# RepoScout — GitHub 开源项目需求洞察与参考分析引擎

RepoScout 是一个基于 **Python (FastAPI + 异步爬虫 + SQLite)** 与现代化 Web 工作台构建的开源项目爬取与分析工具。

当你有新的业务需求或技术选型任务时，只需用自然语言描述目标场景，RepoScout 会自动拆解检索策略、并发爬取 GitHub 候选项目的深度信息，并从**需求匹配度、核心可复用业务模块、系统架构与技术栈、项目健康度**四个维度生成结构化报告，同时支持多项目横向对比矩阵与 Markdown 导出。

## 核心能力

- **需求驱动自动探索（SSE 流式进度）**：将中文/英文业务需求拆解为多组精准 GitHub 检索词，并发抓取候选仓库并实时流式展示分析结果。
- **指定仓库 URL 直连分析**：支持直接粘贴 1–10 个 GitHub 仓库链接或 `owner/repo`，围绕指定视角做深度拆解。
- **多维度深度信号爬取**：自动抓取元数据、语言占比、README、前两层目录树、关键依赖清单（`package.json` / `pyproject.toml` / `go.mod` / `Cargo.toml` / `Dockerfile` 等）、近期提交活跃度与发版记录。
- **双引擎分析（LLM 深度模式 + 零成本本地规则模式）**：
  - 未配置 LLM API Key 时开箱即用，使用内置中英文领域词库、依赖识别与目录启发式分析器；
  - 在页面右上角「引擎配置」或 `.env` 中接入任意 OpenAI 兼容接口（OpenAI / DeepSeek / 通义千问 / OpenRouter / Ollama）后，自动升级为 LLM 深度业务拆解与架构分析。
- **客观健康度评分体系（0–100）**：从开发活跃度、社区影响力、工程维护质量（测试 / CI / Docker / Issue 比例）和开源合规治理（MIT/Apache vs GPL/AGPL 商用友好度）透明打分。
- **本地项目库 & 横向对比矩阵**：所有分析结果持久化在本地 SQLite，支持搜索筛选、收藏沉淀、多选 2–5 个项目一键生成横向对比矩阵与选型建议，并导出单项目 / 对比 Markdown 调研报告。

## 快速开始

### 1. 安装依赖

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

### 2. 配置环境变量（可选）

```bash
cp .env.example .env
```

你可以在 `.env` 中配置 `GITHUB_TOKEN`（推荐，将 GitHub API 速率限额从 60 次/小时提升至 5000 次/小时）和 `LLM_API_BASE` / `LLM_API_KEY` / `LLM_MODEL`；也可以直接启动服务后在 Web 页面右上角「引擎配置」中可视化填写。

### 3. 启动服务

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

启动后访问 `http://localhost:8000` 即可使用。

## 运行测试

```bash
pytest
```

## 项目结构

```text
├── app/
│   ├── main.py                      # FastAPI 入口与静态前端挂载
│   ├── config.py                    # 环境变量配置
│   ├── models.py                    # Pydantic 领域与接口模型
│   ├── database.py                  # SQLite 异步持久化层
│   ├── api/
│   │   └── routes.py                # REST API 与 SSE 流式检索接口
│   └── services/
│       ├── query_planner.py         # 需求拆解与 GitHub 检索词规划
│       ├── github_crawler.py        # 异步 GitHub 爬虫（元数据/README/目录树/依赖）
│       ├── health_evaluator.py      # 客观健康度评估引擎
│       ├── analyzer.py              # LLM 深度分析 + 本地启发式分析引擎
│       └── comparator.py            # 多项目横向对比矩阵与 Markdown 报告导出
├── web/
│   ├── index.html                   # Web 工作台页面
│   ├── css/styles.css               # 样式与响应式布局
│   └── js/app.js                    # 前端交互、SSE 流解析与状态管理
└── tests/                           # 单元测试与 API 集成测试
```