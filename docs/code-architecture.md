# 钉钉智能问答机器人 — 代码架构设计文档

> **版本**: v1.0  
> **日期**: 2026-06-15  
> **状态**: 初稿  
> **关联文档**: 《钉钉智能问答机器人系统 — 概要设计文档》

---

## 目录

- [1. 文档说明](#1-文档说明)
- [2. 架构风格](#2-架构风格)
- [3. 技术选型](#3-技术选型)
- [4. 项目结构](#4-项目结构)
- [5. 分层架构](#5-分层架构)
- [6. 模块设计](#6-模块设计)
- [7. 核心设计模式](#7-核心设计模式)
- [8. 接口设计](#8-接口设计)
- [9. 数据模型](#9-数据模型)
- [10. 配置管理](#10-配置管理)
- [11. 错误处理](#11-错误处理)
- [12. 日志规范](#12-日志规范)
- [13. 测试策略](#13-测试策略)
- [14. 编码规范](#14-编码规范)
- [15. 依赖管理](#15-依赖管理)
- [16. 附录](#16-附录)

---

## 1. 文档说明

### 1.1 目的

本文档定义钉钉智能问答机器人的代码架构设计规范，包括目录结构、分层策略、设计模式、编码规范等内容，作为后续开发的指导依据。

### 1.2 适用范围

本文档适用于本项目全部后端代码的设计与开发，前端代码解析部分仅涉及解析器的设计，不涉及前端代码本身的改造。

### 1.3 术语定义

| 术语 | 说明 |
|------|------|
| Bot Service | 钉钉机器人服务，负责消息收发 |
| RAG | Retrieval-Augmented Generation，检索增强生成 |
| Knowledge Base | 知识库，由代码解析和手动文档构建 |
| Embedding | 将文本转换为向量表示的过程 |
| ChromaDB | 本地向量数据库 |
| AST | Abstract Syntax Tree，抽象语法树 |

---

## 2. 架构风格

### 2.1 整体风格：分层架构 (Layered Architecture)

采用经典的 **分层架构** 风格，按职责将代码划分为若干层次，每层仅依赖其下层，禁止反向依赖和跨层调用。

```
┌─────────────────────────────────────────────────────┐
│                  Presentation Layer                  │
│            (API 路由、钉钉消息入口)                    │
│                  ↓ 依赖                              │
├─────────────────────────────────────────────────────┤
│                  Application Layer                   │
│            (业务用例编排、流程控制)                     │
│                  ↓ 依赖                              │
├─────────────────────────────────────────────────────┤
│                   Domain Layer                       │
│         (核心业务逻辑、领域模型、规则)                  │
│                  ↓ 依赖                              │
├─────────────────────────────────────────────────────┤
│               Infrastructure Layer                  │
│      (数据库、向量库、Ollama、钉钉API、文件IO)         │
└─────────────────────────────────────────────────────┘
```

**分层规则**：

| 规则 | 说明 |
|------|------|
| 上层可调用下层 | API 层 → Application 层 → Domain 层 → Infrastructure 层 |
| 下层不可调用上层 | Infrastructure 层不可直接调用 API 层 |
| 同层可互相调用 | 同一层内的不同模块可以互相引用 |
| Domain 层无外部依赖 | 核心业务逻辑不依赖任何框架和外部库的具体实现 |

### 2.2 设计原则

| 原则 | 说明 |
|------|------|
| **单一职责** | 每个类/模块只负责一件事 |
| **依赖倒置** | 高层模块依赖抽象接口，不依赖具体实现 |
| **接口隔离** | 对外暴露最小化的接口，内部实现可自由替换 |
| **开闭原则** | 对扩展开放（新增检索策略、新增解析器），对修改关闭 |
| **约定优于配置** | 统一的目录命名、文件命名、类命名规范 |

### 2.3 模块化策略

按 **业务功能** 划分模块，每个模块内部自包含完整的分层结构：

```
modules/
├── bot/          # 钉钉机器人模块
├── rag/          # RAG 检索模块
├── llm/          # LLM 服务模块
├── analyzer/     # 问题分析模块
└── knowledge/    # 知识库管理模块
```

---

## 3. 技术选型

### 3.1 后端框架

| 组件 | 选型 | 版本 | 用途 |
|------|------|------|------|
| 语言 | Python | >=3.11 | 开发语言 |
| Web 框架 | FastAPI | >=0.110 | HTTP 服务、API 路由 |
| ASGI 服务器 | Uvicorn | >=0.27 | 运行 FastAPI |
| 异步任务 | asyncio + asyncio.Queue | 内置 | 消息队列、并发控制 |
| 定时任务 | APScheduler | >=3.10 | 定时汇总任务 |

### 3.2 AI & RAG

| 组件 | 选型 | 用途 |
|------|------|------|
| LLM 运行时 | Ollama | 本地模型服务 |
| 生成模型 | qwen3.5:9b | 文本生成 |
| Embedding 模型 | bge-m3 | 文本向量化 |
| RAG 框架 | LlamaIndex | 检索管道编排 |
| 向量数据库 | ChromaDB | 向量存储与检索 |

### 3.3 代码解析

| 组件 | 选型 | 用途 |
|------|------|------|
| AST 解析 | tree-sitter + tree-sitter-vue | Vue SFC 解析 |
| HTML 模板 | beautifulsoup4 | 辅助解析 template 部分 |
| JS/TS 解析 | tree-sitter-javascript / tree-sitter-typescript | script 部分解析 |

### 3.4 数据存储

| 组件 | 选型 | 用途 |
|------|------|------|
| 关系数据库 | SQLite (sqlite3 内置) | 问答日志、统计分析 |
| 向量数据库 | ChromaDB | 知识库向量索引 |
| 缓存 | 内存字典 (LRU Cache) | 相似问题缓存 |

### 3.5 工具库

| 组件 | 选型 | 用途 |
|------|------|------|
| 数据校验 | Pydantic v2 | 数据模型定义和校验 |
| 日志 | loguru | 结构化日志 |
| 配置管理 | pydantic-settings | 环境变量管理 |
| HTTP 客户端 | httpx | 异步 HTTP 请求 (Ollama API) |
| 钉钉 SDK | dingtalk-stream | 钉钉 Stream 模式 |
| 依赖管理 | uv | 包管理 |

---

## 4. 项目结构

### 4.1 目录结构

```
dingtalk-qa-bot/
│
├── pyproject.toml                      # 项目配置、依赖声明
├── .env                                # 环境变量 (不提交到 Git)
├── .env.example                        # 环境变量示例
├── Makefile                            # 常用命令快捷方式
├── README.md                           # 项目说明
│
├── src/                                # ===== 源代码根目录 =====
│   │
│   ├── main.py                         # 应用入口，启动服务
│   ├── config.py                       # 全局配置定义 (Pydantic Settings)
│   │
│   ├── api/                            # ── Presentation 层 ──
│   │   ├── __init__.py
│   │   ├── app.py                      # FastAPI 应用实例
│   │   ├── deps.py                     # 公共依赖注入
│   │   └── routes/                     # API 路由
│   │       ├── __init__.py
│   │       ├── health.py               # 健康检查 /health
│   │       ├── chat.py                 # 对话接口 (调试用)
│   │       └── analytics.py            # 统计分析接口
│   │
│   ├── bot/                            # ── 钉钉机器人模块 ──
│   │   ├── __init__.py
│   │   ├── handler.py                  # Stream 消息处理器
│   │   ├── sender.py                   # 消息发送
│   │   ├── router.py                   # 机器人启动/连接管理
│   │   └── session.py                  # 会话上下文管理
│   │
│   ├── services/                       # ── Application 层 ──
│   │   ├── __init__.py
│   │   ├── qa_service.py              # 问答服务 (核心编排)
│   │   └── analytics_service.py        # 分析汇总服务
│   │
│   ├── domain/                         # ── Domain 层 ──
│   │   ├── __init__.py
│   │   ├── models/                     # 领域模型
│   │   │   ├── __init__.py
│   │   │   ├── question.py             # 问题模型
│   │   │   ├── answer.py              # 回答模型
│   │   │   ├── knowledge.py           # 知识条目模型
│   │   │   └── conversation.py        # 会话模型
│   │   ├── enums.py                    # 枚举定义
│   │   ├── exceptions.py              # 领域异常
│   │   └── ports.py                    # 端口接口定义 (依赖倒置)
│   │
│   ├── rag/                            # ── RAG 模块 ──
│   │   ├── __init__.py
│   │   ├── pipeline.py                # RAG 主流程编排
│   │   ├── embedding.py               # bge-m3 Embedding 封装
│   │   ├── retriever.py               # 混合检索器
│   │   ├── reranker.py                # 重排序 (可选扩展)
│   │   ├── context.py                 # Prompt 上下文组装
│   │   └── vectorstore.py             # ChromaDB 封装
│   │
│   ├── parser/                         # ── 代码解析模块 ──
│   │   ├── __init__.py
│   │   ├── vue_parser.py              # Vue 2 SFC 解析器
│   │   ├── router_parser.py           # Vue Router 路由解析
│   │   ├── store_parser.py            # Vuex Store 解析
│   │   ├── component_parser.py        # Element UI 组件提取
│   │   ├── api_parser.py              # Axios API 调用解析
│   │   └── builder.py                 # 知识库文档构建器
│   │
│   ├── llm/                            # ── LLM 服务模块 ──
│   │   ├── __init__.py
│   │   ├── client.py                   # Ollama 客户端
│   │   ├── prompts/                    # Prompt 模板
│   │   │   ├── __init__.py
│   │   │   ├── qa.py                   # 问答 Prompt
│   │   │   ├── enrichment.py          # 知识丰富 Prompt
│   │   │   └── classify.py            # 问题分类 Prompt
│   │   └── templates.py               # 模板管理器
│   │
│   ├── analyzer/                       # ── 问题分析模块 ──
│   │   ├── __init__.py
│   │   ├── classifier.py              # 问题分类器
│   │   ├── summarizer.py              # 问题汇总
│   │   └── reporter.py                # 报告生成
│   │
│   ├── infrastructure/                 # ── Infrastructure 层 ──
│   │   ├── __init__.py
│   │   ├── database.py                # SQLite 连接管理
│   │   ├── repositories/              # 数据仓储实现
│   │   │   ├── __init__.py
│   │   │   ├── question_repo.py       # 问答记录仓储
│   │   └── external/                  # 外部服务适配器
│   │       ├── __init__.py
│   │       ├── dingtalk_client.py     # 钉钉 API 客户端
│   │       └── ollama_adapter.py      # Ollama 适配器
│   │
│   └── shared/                         # ── 公共模块 ──
│       ├── __init__.py
│       ├── utils.py                   # 通用工具函数
│       ├── cache.py                   # LRU 缓存
│       └── constants.py               # 全局常量
│
├── scripts/                            # ===== 独立脚本 =====
│   ├── build_index.py                 # 卡片 → 多视角向量索引
│   ├── seed_classifier.py             # 分类器种子数据
│   └── ...                            # 评测/抽取/运维脚本
│
├── data/                               # ===== 数据目录 =====
│   ├── knowledge/                      # 知识库原始文件
│   ├── chroma_db/                      # ChromaDB 持久化
│   ├── analytics.db                    # SQLite 分析数据库
│   └── cache/                          # 临时缓存
│
├── tests/                              # ===== 测试 =====
│   ├── conftest.py                    # pytest 全局 fixture
│   ├── unit/                          # 单元测试
│   │   ├── test_parser/
│   │   ├── test_rag/
│   │   ├── test_llm/
│   │   └── test_services/
│   ├── integration/                   # 集成测试
│   │   ├── test_qa_pipeline.py
│   │   └── test_bot_flow.py
│   └── fixtures/                      # 测试数据
│       ├── sample_vue_project/        # 模拟 Vue 项目
│       └── sample_knowledge/          # 模拟知识库
│
└── docs/                               # ===== 文档 =====
    ├── design-dingtalk-qa-bot.md       # 概要设计文档
    └── code-architecture.md            # 本文档
```

### 4.2 目录职责说明

| 目录 | 职责 | 可依赖 |
|------|------|--------|
| `src/api/` | HTTP 路由、请求参数校验、响应序列化 | services, domain |
| `src/bot/` | 钉钉 Stream 消息收发 | services, domain |
| `src/services/` | 业务用例编排，串联多个模块 | domain, rag, llm, analyzer, infrastructure |
| `src/domain/` | 核心模型、枚举、异常、端口接口 | (不依赖任何其他层) |
| `src/rag/` | 检索管道：Embedding、向量检索、上下文组装 | domain, llm (仅接口) |
| `src/llm/` | Ollama 客户端封装、Prompt 管理 | domain, config |
| `src/analyzer/` | 问题分类、统计汇总、报告生成 | domain, infrastructure |
| `src/infrastructure/` | 数据库、外部服务的实际实现 | domain |
| `src/shared/` | 跨模块共享的工具和常量 | (不依赖业务模块) |

---

## 5. 分层架构

### 5.1 各层详细职责

```
┌─────────────────────────────────────────────────────────────────┐
│  Presentation Layer (src/api, src/bot)                          │
│  ─────────────────────────────────────────────────────────────  │
│  · 接收 HTTP 请求 / 钉钉 Stream 消息                             │
│  · 参数校验 (Pydantic)                                          │
│  · 调用 Application 层服务                                       │
│  · 格式化响应 (JSON / 钉钉 Markdown)                             │
│  · 不包含业务逻辑                                                │
├─────────────────────────────────────────────────────────────────┤
│  Application Layer (src/services)                               │
│  ─────────────────────────────────────────────────────────────  │
│  · 编排一个完整的业务用例                                         │
│  · 例: QAService.process_question() 编排                        │
│    分类 → 检索 → 组装Prompt → LLM生成 → 记录日志                  │
│  · 事务控制 (数据库写入)                                          │
│  · 不包含核心规则，只做流程串联                                     │
├─────────────────────────────────────────────────────────────────┤
│  Domain Layer (src/domain)                                      │
│  ─────────────────────────────────────────────────────────────  │
│  · 领域模型: Question, Answer, KnowledgeItem, Conversation      │
│  · 枚举: QuestionCategory, KnowledgeType                        │
│  · 业务规则: 问题分类规则, 检索阈值判断                            │
│  · 端口接口: LLMClient, VectorStore, MessageSender              │
│  · 纯 Python，不依赖任何框架                                     │
├─────────────────────────────────────────────────────────────────┤
│  Infrastructure Layer (src/infrastructure, src/rag, src/llm)    │
│  ─────────────────────────────────────────────────────────────  │
│  · 数据库: SQLite 连接、Repository 实现                           │
│  · 向量库: ChromaDB 操作封装                                     │
│  · 外部服务: Ollama API 调用, 钉钉 API 调用                       │
│  · 文件 IO: 代码文件读取, 知识库文件读写                           │
└─────────────────────────────────────────────────────────────────┘
```

### 5.2 依赖关系图

```
api/ ──────→ services/ ──────→ domain/
  │               │                ↑
  │               ↓                │
  ├──→ bot/ ───→ rag/ ────────→ domain/
  │               │                ↑
  │               ↓                │
  │            llm/ ───────────→ domain/
  │               │                ↑
  │               ↓                │
  └──→ services/ ──→ infrastructure/ ──→ domain/
                         │
                         ↓
                     shared/
```

**关键约束**:
- `domain/` 不 import 任何其他模块，仅定义接口 (Protocol)
- `infrastructure/` 实现 `domain/` 中定义的接口
- `services/` 通过接口依赖，运行时注入具体实现

---

## 6. 模块设计

### 6.1 钉钉机器人模块 (src/bot)

**职责**: 钉钉 Stream 消息的接收和发送

```
src/bot/
├── handler.py       # 消息处理器，接收@消息，调用 qa_service
├── sender.py        # 消息发送，支持文本/Markdown/卡片
├── router.py        # Stream 连接管理，自动重连
└── session.py       # 会话上下文，维护多轮对话
```

**类设计**:

```python
class BotHandler:
    """钉钉消息处理器"""
    def __init__(self, qa_service: QAService, session: SessionManager):
        ...
    async def on_message(self, message: DingTalkMessage) -> None:
        """收到消息的入口"""
        ...

class MessageSender:
    """消息发送器"""
    async def send_text(self, conversation_id: str, text: str) -> None: ...
    async def send_markdown(self, conversation_id: str, title: str, text: str) -> None: ...
    async def update_message(self, message_id: str, new_content: str) -> None: ...

class SessionManager:
    """会话管理，LRU 淘汰过期会话"""
    def get_history(self, conversation_id: str) -> list[Message]: ...
    def add_message(self, conversation_id: str, message: Message) -> None: ...
    def clear(self, conversation_id: str) -> None: ...
```

### 6.2 RAG 模块 (src/rag)

**职责**: 检索管道，从知识库中检索相关内容并组装 Prompt

```
src/rag/
├── pipeline.py       # RAG 主流程: 检索 → 排序 → 组装
├── embedding.py      # bge-m3 向量化封装
├── retriever.py      # 混合检索 (Dense + Sparse + RRF)
├── reranker.py       # 重排序 (扩展点)
├── context.py        # Prompt 上下文组装器
└── vectorstore.py    # ChromaDB 操作封装
```

**类设计**:

```python
class RAGPipeline:
    """RAG 主流程编排"""
    def __init__(self, retriever: HybridRetriever, context: ContextAssembler):
        ...
    async def query(self, question: Question, category: QuestionCategory) -> RAGResult:
        """
        执行检索流程:
        1. 根据问题类型选择检索策略
        2. 混合检索 (Dense + Sparse)
        3. RRF 融合排序
        4. 组装上下文
        """
        ...

class HybridRetriever:
    """混合检索器"""
    def __init__(self, vectorstore: ChromaVectorStore, embedding: EmbeddingService):
        ...
    async def retrieve(self, query: str, top_k: int, threshold: float) -> list[KnowledgeItem]:
        """
        执行混合检索:
        - bge-m3 Dense 向量检索
        - bge-m3 Sparse 关键词检索
        - RRF 融合排序
        """
        ...

class ChromaVectorStore:
    """ChromaDB 封装，实现 domain 中定义的 VectorStore 接口"""
    ...

class ContextAssembler:
    """将检索结果组装为 LLM Prompt"""
    def assemble(self, question: str, docs: list[KnowledgeItem], 
                 history: list[Message], category: QuestionCategory) -> str:
        ...
```

### 6.3 代码解析模块（已下线）

原 `src/parser/`（Vue 2 代码解析 → 知识条目）与其脚本 `scripts/parse_code.py`、
`scripts/build_knowledge.py`、`scripts/import_docs.py` 已于 2026-12-07 整体移除。
知识改由人工维护的 `data/cards/**/*.yaml` 卡片承载，用 `make build-index` 建向量索引。

### 6.4 LLM 服务模块 (src/llm)

**职责**: 封装 Ollama API 调用和 Prompt 管理

```
src/llm/
├── client.py            # Ollama HTTP 客户端
├── templates.py         # Prompt 模板加载和管理
└── prompts/
    ├── qa.py            # 问答场景 Prompt
    ├── enrichment.py    # 知识丰富场景 Prompt
    └── classify.py      # 问题分类场景 Prompt
```

**类设计**:

```python
class OllamaClient:
    """Ollama API 客户端，实现 domain 中定义的 LLMClient 接口"""
    def __init__(self, base_url: str, model: str):
        ...
    async def generate(self, prompt: str, options: GenerateOptions) -> str:
        """文本生成"""
        ...
    async def embed(self, texts: list[str]) -> list[list[float]]:
        """批量向量化 (bge-m3)"""
        ...
    async def generate_stream(self, prompt: str, options: GenerateOptions) -> AsyncIterator[str]:
        """流式生成"""
        ...
```

### 6.5 问题分析模块 (src/analyzer)

**职责**: 问题分类、统计汇总、报告生成

```
src/analyzer/
├── classifier.py    # 问题分类 (规则 + 可选 ML)
├── summarizer.py    # 问题汇总统计
└── reporter.py      # 汇总报告生成
```

### 6.6 基础设施层 (src/infrastructure)

**职责**: 数据库、外部服务的具体实现

```
src/infrastructure/
├── database.py                  # SQLite 连接池、初始化
├── repositories/
│   └── question_repo.py         # 问答记录 CRUD
└── external/
    ├── dingtalk_client.py       # 钉钉开放平台 API
    └── ollama_adapter.py        # Ollama 适配器 (如果需要额外封装)
```

**Repository 模式**: 数据访问统一通过 Repository 接口，业务层不直接写 SQL。

```python
# domain/ports.py 中定义接口
class QuestionRepository(Protocol):
    def save(self, record: QuestionRecord) -> None: ...
    def find_recent(self, days: int, limit: int) -> list[QuestionRecord]: ...
    def count_by_category(self, days: int) -> dict[str, int]: ...

# infrastructure/repositories/question_repo.py 中实现
class SQLiteQuestionRepository:
    """SQLite 实现"""
    def save(self, record: QuestionRecord) -> None:
        with self.conn:
            self.conn.execute("INSERT INTO ...", (...))
```

---

## 7. 核心设计模式

### 7.1 依赖注入 (Dependency Injection)

通过 Python Protocol (结构化子类型) 实现接口与实现解耦：

```python
# src/domain/ports.py — 定义接口
from typing import Protocol

class LLMClient(Protocol):
    async def generate(self, prompt: str, options: GenerateOptions) -> str: ...
    async def embed(self, texts: list[str]) -> list[list[float]]: ...

class VectorStore(Protocol):
    async def add(self, items: list[KnowledgeItem]) -> None: ...
    async def search(self, query: list[float], top_k: int) -> list[KnowledgeItem]: ...

class QuestionRepository(Protocol):
    def save(self, record: QuestionRecord) -> None: ...
    def find_recent(self, days: int) -> list[QuestionRecord]: ...

class MessageSender(Protocol):
    async def send_markdown(self, conversation_id: str, title: str, text: str) -> None: ...
```

```python
# src/main.py — 组装依赖 (Composition Root)
from src.llm.client import OllamaClient
from src.rag.vectorstore import ChromaVectorStore
from src.infrastructure.repositories.question_repo import SQLiteQuestionRepository
from src.services.qa_service import QAService

def create_app() -> FastAPI:
    # 1. 创建基础设施实例
    llm_client = OllamaClient(base_url=settings.OLLAMA_URL, model=settings.MODEL)
    vectorstore = ChromaVectorStore(persist_dir=settings.CHROMA_DB_DIR)
    question_repo = SQLiteQuestionRepository(db_path=settings.ANALYTICS_DB)

    # 2. 组装服务
    qa_service = QAService(
        llm=llm_client,
        vectorstore=vectorstore,
        question_repo=question_repo,
    )

    # 3. 注入到路由
    app = create_fastapi_app()
    app.state.qa_service = qa_service
    return app
```

### 7.2 策略模式 (Strategy Pattern)

用于 RAG 检索策略和代码解析策略的可插拔扩展：

```python
# 检索策略
class RetrievalStrategy(Protocol):
    async def retrieve(self, query: str, top_k: int) -> list[KnowledgeItem]: ...

class DenseRetrieval:
    """bge-m3 稠密向量检索"""
    ...

class SparseRetrieval:
    """bge-m3 稀疏关键词检索"""
    ...

class HybridRetriever:
    """组合多个策略，RRF 融合"""
    def __init__(self, strategies: list[RetrievalStrategy]):
        self.strategies = strategies
    ...
```

### 7.3 管道模式 (Pipeline Pattern)

RAG 流程采用管道模式，每个步骤可独立测试和替换：

```python
class RAGPipeline:
    def __init__(self, steps: list[PipelineStep]):
        self.steps = steps

    async def run(self, input: Question) -> RAGResult:
        result = input
        for step in self.steps:
            result = await step.execute(result)
        return result

# 组装管道
pipeline = RAGPipeline(steps=[
    ClassifyStep(),         # 问题分类
    RetrieveStep(),         # 混合检索
    AssembleContextStep(),  # 上下文组装
    GenerateStep(),         # LLM 生成
    FormatStep(),           # 格式化输出
])
```

### 7.4 仓储模式 (Repository Pattern)

数据访问通过 Repository 抽象，隔离数据库实现细节：

```python
# 业务层通过接口使用
class QAService:
    def __init__(self, question_repo: QuestionRepository, ...):
        self.question_repo = question_repo

    async def process(self, question: Question) -> Answer:
        ...
        # 保存问答记录
        self.question_repo.save(QuestionRecord(...))
```

### 7.5 工厂模式 (Factory Pattern)

知识构建中的解析器工厂，根据文件类型选择解析策略：

```python
class ParserFactory:
    @staticmethod
    def create_parser(file_type: str) -> FileParser:
        parsers = {
            ".vue": VueSFCParser(),
            ".js": JavaScriptParser(),
            ".ts": TypeScriptParser(),
            ".json": JSONConfigParser(),
        }
        return parsers.get(file_type, NullParser())
```

---

## 8. 接口设计

### 8.1 API 路由设计

| 方法 | 路径 | 说明 | 请求体 | 响应 |
|------|------|------|--------|------|
| GET | `/health` | 健康检查 | - | `{ "status": "ok" }` |
| POST | `/api/chat` | 对话接口 (调试用) | `{ "question": "...", "conversation_id": "..." }` | `{ "answer": "...", "sources": [...] }` |
| GET | `/api/analytics/summary` | 问题汇总 | `?days=7` | `{ "total": 50, "categories": {...} }` |
| GET | `/api/analytics/top-questions` | 高频问题 | `?days=7&limit=10` | `{ "questions": [...] }` |

> 注：原 `/api/knowledge/*` 系列接口已于 2026-12-07 下线；知识以 `data/cards/**/*.yaml` 为唯一真相源，用 `make build-index` 建索引。

### 8.2 核心服务接口

```python
class QAService:
    """问答服务 — 核心业务编排"""

    async def ask(self, question: str, conversation_id: str) -> Answer:
        """
        处理用户提问的完整流程:
        1. 会话上下文获取
        2. 问题分类
        3. RAG 检索
        4. Prompt 组装
        5. LLM 生成
        6. 回答后处理
        7. 日志记录
        """
        ...

```

> `KnowledgeService`（代码解析/文档导入建库）已于 2026-12-07 下线，知识以 `data/cards/**/*.yaml` 为唯一真相源。
