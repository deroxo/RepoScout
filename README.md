# RepoScout — GitHub 开源项目需求洞察与参考分析引擎

RepoScout 是一个基于 **Python (FastAPI + 异步爬虫 + SQLite FTS5)** 与现代化 Web 工作台构建的开源项目爬取与分析工具。

当你有新的业务需求或技术选型任务时，只需用自然语言描述目标场景，RepoScout 会自动拆解检索策略、省流爬取 GitHub 候选项目的深度信息，并从**需求匹配度、核心可复用业务模块、系统架构与源码、项目健康度**四个维度生成结构化报告，同时支持**在线源码浏览、AI 源码追问、多项目横向对比矩阵与批量导出**。

## 核心能力

- **需求驱动自动探索（SSE 流式进度 + 中途停止）**：将中文/英文业务需求拆解为多组精准 GitHub 检索词，并发抓取候选工程仓库并实时流式展示分析结果；支持一键过滤 `awesome-*` 榜单与纯教程仓库，以及按近 90 天 / 1 年 / 2 年活跃度筛选。
- **省流爬虫与 TTL 缓存**：README 与根目录依赖清单优先走 `raw.githubusercontent.com` 拉取（**不消耗 GitHub API 核心额度**），低额度时自动进入省流模式；本地缓存支持 24h TTL 过期刷新与单项目强制重新爬取。
- **可点击源码的交互式 Mermaid 架构图**：无论是否配置 LLM，均自动基于真实目录结构生成交互式 Mermaid 系统架构图（支持与 AST 真实依赖图切换）；点击架构节点即可直达对应目录筛选或在线源码预览。
- **本地 SQLite + Tree-sitter 模块依赖图谱 & 抽取边界分析**：按需通过免额度 `raw` 通道解析核心源码（支持 Python / TypeScript / JavaScript / Go / Rust / Java），持久化文件符号、导入依赖边与模块社区独立度到 SQLite；支持一键计算任意模块/文件的抽取依赖切片，并批量附加到 AI 追问中。
- **内置标准 MCP Server（HTTP + Stdio 双传输）**：遵循 MCP JSON-RPC 2.0 规范，暴露 6 个只读/分析工具与项目库资源，可直接在 Cursor / Claude Code / Antigravity 等编程 Agent 中查询本地调研库、架构图与代码切片。
- **双引擎分析（LLM 深度模式 + 本地规则模式 + 连通性测试）**：
  - 未配置 LLM API Key 时开箱即用，使用内置中英文领域词库、依赖识别与目录启发式分析器；
  - 在页面右上角「接口设置」支持 OpenAI / DeepSeek / 通义千问 / OpenRouter / Ollama 快捷配置、一键「**测试连接**」以及复制 MCP 接入配置；若 LLM 调用异常将透明提示降级原因。
- **权威健康度评估体系（0–100 + OpenSSF Scorecard + OpenDigger）**：在 GitHub 活跃度、社区影响力、工程维护与合规治理四个维度基础上，**零 GitHub 配额开销**并发融合 **OpenSSF Scorecard** 安全分项与 **OpenDigger** 月度 OpenRank / Bus Factor（巴士系数）趋势。
- **本地项目库（SQLite FTS5）& 横向对比矩阵**：支持多词全文检索、调研状态标签（`待验证` / `核心复用` / `架构参考` / `已选用`）、个人调研笔记、多视角历史评估记录、2–5 项目横向对比矩阵，以及单项目 Markdown、对比报告 Markdown 与整批结果 CSV / JSON / 汇总 Markdown 导出。

## 接入 RepoScout MCP Server

RepoScout 内置标准 MCP JSON-RPC 2.0 服务端，支持两种接入方式（也可在页面右上角「接口设置」一键复制配置）：

- **Streamable HTTP（随 Web 服务启动）**：`http://localhost:8000/mcp`
- **Stdio 模式**：`python3 -m app.mcp_server`

内置工具：`search_library`、`get_repo_report`、`get_repo_architecture`、`get_repo_file`、`analyze_github_repo`、`compare_repos`，以及资源 `reposcout://library` 与 `reposcout://repo/{owner}/{repo}`。

## 云端一键在线运行（无需本地下载）

[![Open in GitHub Codespaces](https://github.com/codespaces/badge.svg)](https://codespaces.new/deroxo/RepoScout)

1. 点击上方按钮（或在仓库页面点击 **Code → Codespaces → Create codespace on main**）；
2. 等待环境初始化完成（约 30–60 秒），系统会自动安装依赖、启动 `RepoScout`（端口 `8000`）并自动弹出浏览器预览页面；
3. Codespaces 默认注入 `GITHUB_TOKEN`，无需手动申请即可获得高额 GitHub API 配额；如需深度 AI 拆解，可在页面右上角「**接口设置**」填入任意 OpenAI 兼容 API Key。

## 本地快速开始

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

你可以在 `.env` 中配置 `GITHUB_TOKEN`（推荐，将 GitHub API 速率限额从 60 次/小时提升至 5000 次/小时）和 `LLM_API_BASE` / `LLM_API_KEY` / `LLM_MODEL`；也可以直接启动服务后在 Web 页面右上角「接口设置」中可视化填写并测试连接。

### 3. 启动服务

```bash
uvicorn app.main:app --host 0.0.0.0 --port 8000 --reload
```

启动后访问 `http://localhost:8000` 即可使用。

## 运行测试

```bash
pytest -v
```

## 项目结构

```text
├── app/
│   ├── main.py                      # FastAPI 入口、安全响应头、MCP 路由与静态前端挂载
│   ├── mcp_server.py                # 标准 MCP Server（JSON-RPC 2.0 Streamable HTTP + Stdio）
│   ├── config.py                    # 环境变量配置
│   ├── models.py                    # Pydantic 领域、外部健康度、架构图与代码图谱模型
│   ├── database.py                  # SQLite 异步持久层（WAL + 写锁 + FTS5 + 代码图谱表）
│   ├── api/
│   │   └── routes.py                # REST API、SSE 流式检索、代码图谱/切片、追问与批量导出
│   └── services/
│       ├── llm_client.py            # 共享 OpenAI 兼容 LLM 客户端（重试、URL 校验与 JSON 提取）
│       ├── query_planner.py         # 需求拆解与概念分组 GitHub 检索词规划
│       ├── github_crawler.py        # 省流异步 GitHub 爬虫（raw 优先 + 429/403 限流识别 + 非工程过滤）
│       ├── external_metrics.py      # 免额度 OpenSSF Scorecard + OpenDigger（OpenRank/Bus Factor）抓取器
│       ├── health_evaluator.py      # 客观健康度与外部安全/生态融合评估引擎
│       ├── code_graph.py            # Tree-sitter + Python AST 多语言依赖图谱与模块抽取切片
│       ├── analyzer.py              # LLM 深度分析、交互式 Mermaid 架构图生成与代码图谱融合追问
│       └── comparator.py            # 多项目横向对比矩阵与 Markdown / CSV 批量导出
├── web/
│   ├── index.html                   # Web 工作台页面
│   ├── css/styles.css               # 清爽蓝色调现代工作台样式与响应式布局
│   └── js/
│       ├── app.js                   # 主工作台交互、SSE 流控制、代码图谱切片、趋势图与 MCP 配置
│       ├── mermaid-renderer.js      # Mermaid v11 交互式架构图渲染与点击定位源码绑定
│       ├── markdown.js              # 代码块安全 Markdown 与 GFM 表格渲染器
│       └── custom-select.js         # 无障碍自定义浮层下拉组件
└── tests/                           # 单元测试与 API / MCP 集成测试
```