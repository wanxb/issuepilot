# IssuePilot

多智能体 GitHub Issue 自动化开发流水线。

每天自动抓取 GitHub Issue → AI 评估价值 → 你选择开发 → AI 完成代码开发、自测、评审 → 自动提交 PR。人工只做两件事：**决定开发哪个 Issue**，**处理 PR 被关闭的情况**。

---

## 当前状态

核心流水线已完成：Crawler / Agent A / Agent B / Agent C / Agent D / PR Webhook / 学习闭环 / 看板都已落地。

- **Phase 1 MVP：** 已完成，真实 dry run 跑通 Issue → 评估 → 开发 → 评审 → PR 链路
- **Phase 2 稳定性：** 已完成，多语言沙箱、重试兜底、Webhook 回放、看板完善、成本统计已落地
- **Phase 3 质量与扩展：** 已完成，Eval Golden Set、周报、Agent B 能力增强、多 GitHub 账号、黑名单、报告导出已落地
- **Phase 4.1-4.3 抓取优化：** 已完成，领域定向抓取、多模型轮换、低分自动归档已落地
- **当前开发重点：** 运营稳定性与成本控制，例如 LLM 代理止血开关、extra headers 适配、每日自动抓取 issue 上限

详细里程碑以 [Roadmap](ROADMAP.md) 为准。

---

## 工作流程

```
Crawler（每日定时 / 手动 URL）→ Agent D 生成 repo profile
  → Agent A 价值评估 → 看板展示
  → [你] 选择 Issue 开发
  → Agent B 在 Docker 沙箱中开发 + 自测（注入 profile）
  → Agent C 代码评审（对比 profile）
  → 通过：自动提交 PR
  → 未通过：退回 Agent B（最多 3 次循环）
  → Webhook 记录 PR merged / closed / review / comment
  → PR 被关闭：[你] 决定是否重新开发
```

## Agent 与辅助组件

| 组件 | 职责 | 运行方式 |
|------|------|----------|
| **Agent A** | Issue 价值评估（5 维度评分） | Celery Worker + LLM |
| **Agent B** | 代码开发 + 自测（Clone→实现→测试→Commit） | Docker 沙箱 + Claude Code CLI |
| **Agent C** | 代码评审，评审通过后触发 PR 创建 | Celery Worker + LLM |
| **Agent D** | 异步生成 repo profile，供 B/C 注入代码风格与贡献指南 | Celery Worker + LLM |
| **RejectionClassifier** | 将 maintainer review / comment / close 文本分类为结构化退回原因 | Celery Worker + LLM |

---

## 快速开始

```bash
# 配置
cp .env.example .env                    # 填写 GitHub Token 和 LLM API Key
cp backend/config/models.example.yaml backend/config/models.yaml

# 启动基础服务
docker compose up postgres redis -d

# 初始化数据库
cd backend && uv sync && uv run alembic upgrade head
cd ..

# 构建 Agent B 多语言沙箱镜像
bash scripts/build_sandbox_images.sh

# 启动 API（终端 1）
cd backend && uv run uvicorn app.main:app --reload

# 启动 Worker（终端 2）
cd backend && uv run celery -A app.workers.celery_app worker --loglevel=info

# 启动前端（终端 3）
cd frontend && npm install && npm run dev
```

访问 `http://localhost:3000`。

---

## 技术栈

- **后端：** Python 3.11 / FastAPI / Celery / PostgreSQL / Redis
- **前端：** Next.js 14 / TypeScript / shadcn/ui / Tailwind
- **AI：** 多厂商 LLM（统一接口层，支持 Anthropic/OpenAI/DeepSeek 等）
- **沙箱：** Docker（python / node / go / rust / java 镜像）

---

## 文档

| 文档 | 说明 |
|------|------|
| [PRD](docs/PRD.md) | 产品需求与功能定义 |
| [架构设计](docs/ARCHITECTURE.md) | 系统架构、技术选型、Observability |
| [Agent 设计](docs/AGENT_DESIGN.md) | 接口契约、Tool Definition、评分维度 |
| [Agent 运行时](docs/AGENT_RUNTIME.md) | Loop 设计、卡死检测、重试策略 |
| [Evals](docs/EVALS.md) | 评估指标、Golden Dataset、CI 集成 |
| [数据模型](docs/DATA_MODEL.md) | 状态机、实体关系 |
| [API 规范](docs/API_SPEC.md) | REST 端点、WebSocket 事件 |
| [开发指南](docs/DEVELOPMENT.md) | 本地环境、编码规范 |
| [Roadmap](ROADMAP.md) | 迭代计划（含 Agent B PoC 前置验证） |

---

当前阶段：**核心自动化流水线完成，正在做 4.x 运营稳定性、抓取控制和成本控制优化。**
