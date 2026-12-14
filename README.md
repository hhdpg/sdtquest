# 钉钉智能问答机器人

基于本地大模型的 RAG 问答系统,为钉钉群提供智能问答服务。

## 功能特点

- 🤖 **智能问答**: 基于 RAG (检索增强生成) 技术,提供准确的操作指南和问题解答
- 📚 **知识库自动构建**: 自动解析 Vue 2 前端代码,提取操作知识并构建知识库
- 🔍 **混合检索**: 结合 Dense + Sparse 向量检索,提高检索准确率
- 💬 **钉钉集成**: 通过钉钉 Stream 模式实现实时消息收发
- 📊 **统计分析**: 自动统计问题分类,生成日报

## 技术栈

- **后端框架**: FastAPI + Uvicorn
- **LLM 运行时**: Ollama (qwen3.5:9b)
- **Embedding 模型**: bge-m3
- **向量数据库**: ChromaDB
- **代码解析**: Tree-sitter + BeautifulSoup4
- **钉钉 SDK**: dingtalk-stream

## 快速开始

### 1. 安装依赖

```bash
# 使用 uv 安装依赖
make install

# 或者直接使用 uv
uv sync
```

### 2. 配置环境变量

```bash
# 复制环境变量示例文件
cp .env.example .env

# 编辑 .env 文件,填写钉钉配置
vim .env
```

### 3. 启动 Ollama 服务

```bash
# 确保 Ollama 已安装并运行
ollama serve

# 拉取所需模型
ollama pull qwen3.5:9b
ollama pull bge-m3
```

### 4. 启动应用

```bash
# 开发模式(热重载)
make dev

# 或者生产模式
make run
```

应用将在 `http://localhost:8000` 启动。

### 5. 运营控制台

面板随应用一起启动，浏览器打开 **`http://localhost:8010/ops`**（端口同 `make run`）：

- **总览**：问答量、成功率、满意度、未命中与环比，分类分布、高频问题、系统健康
- **问答明细**：按状态/分型/关键字筛选，点开看完整检索链路、Prompt 与接地校验
- **知识运营**：补卡待审（表单化编辑、查重并入、通过/拒绝）、集合版本热切换、重建索引
- **运行指标**：检索/问答/精排 p95、各指标中文释义与期望值

写操作（补卡通过、重建索引、集合切换/删除）默认只允许本机访问；经反向代理暴露时，
请由网关鉴权并置 `OPS_ALLOW_REMOTE_WRITE=true`。

**开发环境自动重启**：`make run` / `make dev` 启动时，进程会记录源码指纹并每 3 秒比对
一次（`src`、`config`、`.env`）。检测到真实内容变更、且语法检查通过后自动重启，
避免后台旧进程与新代码错位。关闭方式：`.env` 置 `APP_AUTO_RESTART=false`。
`/health/detailed` 的 `code` 字段会给出 `started` / `current` / `stale`，
面板左下角状态灯在「后端比代码旧」时直接提示并等待重启完成。

## 切换 LLM 供应商（本地 / 远程）

支持本地 Ollama 与远程智谱 GLM 两套模型，可随时切换。

**1. 配置**

```bash
# .env
LLM_PROVIDER=local          # 启动时默认用哪个：local / glm
GLM_API_KEY=your_key_here   # 用 glm 时必填，申请: https://bigmodel.cn
GLM_MODEL=glm-4-flash-250414
```

**免费模型选型（实测 2026-11）**

| 模型 | 能力 | 稳定性 | 结论 |
|---|---|---|---|
| glm-4.7-flash | 30B SOTA，最强 | ❌ 高峰期限流严重（连续 3 次 429）| 作降级备选 |
| glm-4-flash-250414 | 够用 | ✅ 稳定（每次 <2s）| **默认** |
| glm-4.5-flash | 中等 | ❌ 限流严重 | 作降级备选 |
| glm-z1-flash | 推理型 | 输出含 `<think>` 标签 | 不建议 |

已内置 **429 自动降级**：主模型被限流时按 `GLM_FALLBACK_MODELS`
顺序切换，任一成功即返回（实测 0.9 秒内完成降级）。
另默认关闭思考模式（`GLM_THINKING=false`），避免推理过程吃光输出配额。

**2. 两套索引必须分别构建**

两个模型的向量维度与语义空间不同，不能共用一份索引：

```bash
make build-index                 # 本地 bge-m3 → knowledge_base
make build-index provider=glm    # GLM embedding-3 → knowledge_base_glm
make build-index provider=all    # 两份都建
```

**3. 运行时切换（无需重启）**

推荐按**场景预设**切换——一个选择同时决定对话模型与向量模型，避免
「切了对话模型，向量还是另一套量纲」的误解：

```bash
curl localhost:8000/api/llm/status                       # 当前 provider / 预设 / 索引条数
curl localhost:8000/api/llm/presets                      # 三个场景的可用性与目标集合
curl -X POST localhost:8000/api/llm/switch \
     -H 'Content-Type: application/json' \
     -d '{"preset":"高质"}'                                # 省心 / 高质 / 兜底
```

| 场景 | 对话模型 | 向量模型 | 适用 |
|---|---|---|---|
| 省心 | 本地 Ollama | 本地 bge-m3 | 无外网依赖、零 API 费用 |
| 高质 | GLM 免费模型 | 本地 bge-m3 | 默认形态，能力更强且不用另建索引 |
| 兜底 | GLM | GLM embedding-3 | 本机 Ollama 整体不可用 |

仍支持只切对话模型（`-d '{"provider":"glm"}'`，发散字段与 preset 二选一）。
目标索引为空会返回 409 并提示先建库（可加 `"force":true` 强制）。

> 运行时切换只影响当前进程，重启后以 `.env` 的 `LLM_PROVIDER` / `EMBEDDING_PROVIDER` 为准。
> 生效阈值与是否被 `.env` 覆盖，可在 `GET /health/detailed` 的 `retrieval_config` 查看。

## 项目结构

```
dingtalk-qa-bot/
├── src/                        # 源代码
│   ├── api/                    # API 路由
│   ├── bot/                    # 钉钉机器人模块
│   ├── services/               # 业务服务层
│   ├── domain/                 # 领域模型
│   ├── rag/                    # RAG 检索模块
│   ├── parser/                 # 代码解析模块
│   ├── llm/                    # LLM 服务模块
│   ├── analyzer/               # 问题分析模块
│   ├── infrastructure/         # 基础设施层
│   ├── shared/                 # 公共模块
│   ├── main.py                 # 应用入口
│   └── config.py               # 全局配置
├── scripts/                    # 独立脚本
├── tests/                      # 测试
├── data/                       # 数据目录
└── docs/                       # 文档
```

## 开发指南

### 运行测试

```bash
# 运行所有测试
make test

# 运行单元测试
make test-unit
```

### 代码检查

```bash
# 代码风格检查
make lint

# 代码格式化
make format
```

### 知识库构建

知识以 `data/cards/**/*.yaml` 为唯一真相源，建索引：

```bash
# 本地 bge-m3 建索引
make build-index

# 远程 GLM embedding-3 建索引
make build-index provider=glm
```

新增/修改知识请直接改卡片 YAML，然后重建索引。

## 文档

- [开发任务清单](docs/dev-tasks.md)
- [代码架构设计](docs/code-architecture.md)
- [概要设计文档](docs/design-dingtalk-qa-bot.md)

## 许可证

MIT License
