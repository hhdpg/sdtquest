# 知识库与检索改造实施梳理

> 版本：v2.0　｜　日期：2026-12-01
> 依据：`docs/project-design-knowledge-retrieval-review.md` §3.2（知识库层）、
> §3.3（检索层）、§3.4（生成层）、§3.5（评测闭环）
> 本文只做**落地梳理**：把评审方案拆成可执行的改动点、依赖与顺序。
> 不改变评审设计，包括 `detail` 字段（详情层，分块入索引）——保留并按设计实现。

---

## 0. 先明确：评审要的目标状态

```
用户问题（+ 截图 + 历史）
  │
  ▼
① 查询理解（LLM 结构化输出：intent/domain/keywords/sub_queries/need_clarify）
  │
  ▼
② 多路召回（宽进，不设硬阈值）
   Dense：原问句 + 改写 + 子问句 × 多视角向量（问法 / 结论 / 正文分块）
   Sparse：BM25F（title/anchors/one_liner/body 加权）+ 报错串精确通道
  │
  ▼
③ RRF 融合 → 候选 20~30 张，按 card_id 聚合
  │
  ▼
④ 精排：cross-encoder reranker 为主，规则为特征
   final = 0.6·rerank + 0.25·rule + 0.15·rrf
  │
  ▼
⑤ 分级判定：ANSWERED / PARTIAL / NO_MATCH
  │
  ▼
⑥ 上下文：1 主卡 + ≤3 辅卡 + related 一跳 ≤2；标注「主要依据 / 补充」
  │
  ▼
⑦ 生成：按意图选模板，温度 0.2~0.3，部分命中说明「已知 / 缺失」
```

---

## 1. 现状盘点（改之前必须先看清）

### 1.1 卡片 Schema：评审要求的 6 个新字段，0 个落地

| 字段 | 评审用途 | 现状 |
|---|---|---|
| `question_patterns` | 真实口语问法，进「问法视图」向量 | **0/239 张卡有** |
| `error_signatures` | 报错原文，进精确通道（trouble 必填） | 0/239 |
| `scope` | 适用/不适用条件 | 0/239 |
| `preconditions` | 前置条件 | 0/239 |
| `fields` | 字段名→含义 | 0/239 |
| `detail` | 详情层，不限 600 字，分块入索引 | 0/239（字段有，但无人用、且链路没打通） |

**`detail` 当前是死代码**（这点评审文档没有描述，是 2026-12-01 加的半成品）：

| 设计意图 | 实际实现 | 问题 |
|---|---|---|
| detail 分块入索引 | `build_embedding_text()` 不含 detail | 细节问题召回不到 |
| 命中后回填正文 | `context.py:128-132` 有拼接代码 | 死代码：`_metadata_to_item()` 不还原 detail，恒为空 |
| 解除 body 压缩 | 仍校验 600 字 | 问题未解 |

**结论：`detail` 字段保留（按评审设计），但要把整条链路打通。**
不是删除。

### 1.2 索引：仍是一卡一向量

`build_embedding_text()` 输出 `title + one_liner + body + anchors`，
一卡一个向量，**没有多视角**。

### 1.3 检索链

| 环节 | 评审要求 | 现状 |
|---|---|---|
| 查询理解 | LLM 结构化（intent/sub_queries/need_clarify） | 只有追问改写 `query_rewrite`（有历史才触发） |
| 召回 | Dense 无硬阈值，top 20~30 | **Dense 有 0.54~0.58 硬阈值** |
| Sparse | BM25F + 精确通道 | `$contains` OR + 字段加权重排（非 BM25） |
| 精排 | cross-encoder reranker | 九条规则（乘性否决，未降级为特征） |
| 判定 | 三态 ANSWERED/PARTIAL/NO_MATCH | 二态 SUCCESS/NO_MATCH（已加 clarify） |
| 上下文 | 主卡/辅卡/关联分层 | 已做（2026-12-01） |
| trace | 分阶段落库 | 已做（2026-12-01） |

### 1.4 已经做掉的（避免重复劳动）

| 项 | 状态 |
|---|---|
| 相关性用「规则 or 语义」并集 | ✅ |
| Sparse 字段加权重排、修字典序截断 | ✅ |
| 反馈覆盖全部回复 | ✅ |
| 分阶段 trace 落库 | ✅ |
| 真实问答集 `real_cases.py` + `eval_real.py` | ✅ |
| 上下文主/辅分层 | ✅ |
| 提示词六类意图 + 部分命中说明 | ✅ |
| 未命中展示相近卡 | ✅ |
| `related` 一跳扩展 | ✅ |
| 温度统一 0.3 | ✅ |
| 澄清（clarify 分型） | ✅ |
| **仍缺**：Dense 硬阈值未撤、BM25F、reranker、多视角索引、PARTIAL、查询理解、6 个新字段 |

---

## 2. 改动点清单（按评审章节组织）

### 2.1 知识库层（评审 §3.2）

#### ① 卡片 Schema 新增字段

| 文件 | 改动 |
|---|---|
| `src/domain/models/knowledge.py` | `KnowledgeItem` 新增 `question_patterns` / `error_signatures` / `scope` / `preconditions` / `fields` |
| `scripts/card_loader.py` | 从 YAML 读取以上字段并带入 `KnowledgeItem` |
| `scripts/validate_cards.py` | 按卡型设必填：trouble 必须有 `error_signatures`；所有卡 `question_patterns ≥ 5` |
| `data/cards/**` | 239 张卡逐张补 `question_patterns`（工作量最大） |

**`detail` 保留并打通**（见 2.3）。

#### ② 父子结构：body 摘要层 + detail 详情层

```yaml
body: |      # 摘要层，≤600 字，始终进上下文
detail: |    # 详情层，不限 600，按 300~500 字分块入索引；命中块时回填 body + 该块
```

| 文件 | 改动 |
|---|---|
| `scripts/validate_cards.py` | body 上限**只约束摘要层**（保持 600）；`detail` 不限长度 |
| `scripts/card_loader.py` | detail 单独读入，供分块 |

#### ③ 多视角索引（核心）

每张卡生成多个向量，检索后按 card_id 聚合（取最大分）。

| 视角 | 组成 | 解决 |
|---|---|---|
| 问法视图 | `title + anchors + question_patterns` | 用户问法 ↔ 卡问法 |
| 结论视图 | `[模块][卡型] title + one_liner` | 直接用结论匹配 |
| 正文块视图 | `[模块/卡型/title] 前缀 + detail 每 300~500 字一块` | 细节类问题 |

| 文件 | 改动 |
|---|---|
| `scripts/card_loader.py` | 新增 `build_views(card) -> list[View]`，产出 3 类视图 |
| `scripts/build_index.py` | 一卡多向量写入，id 形如 `{card_id}#{view}` |
| `src/rag/vectorstore.py` | metadata 补 `card_id` / `view` / `chunk_index` |
| `src/rag/retriever.py` | **新增按 card_id 聚合**（取最大分，或加权） |

**metadata 补全**：`card_id, type, module, roles, expires_at, owner`
—— 运行时过滤/降权不必每次读磁盘。

#### ④ 补卡策略

- 优先级：trouble（报错原文）> 字段含义 > 配置前置/权限 rule
- 来源：`no_match_reason ∈ {low_relevance, gap}` 的高频问题 + 反馈「没用」
- 每补一批，真实问法加入 `scripts/real_cases.py`

### 2.2 检索层（评审 §3.3）

#### ① 查询理解（合并分类器与改写器）

| 文件 | 改动 |
|---|---|
| `src/rag/query_rewrite.py` | 扩展为 `QueryUnderstanding`：输出结构化 JSON（intent/domain/entities/keywords/error_text/rewritten/sub_queries/need_clarify） |
| `src/rag/retriever.py` | 接收 `sub_queries`，原问句/改写/子问句并行 Dense + 跨查询 RRF |
| `src/analyzer/classifier.py` | 并入查询理解，或保留为 fallback |
| 失败回退 | 任何异常 → 用原文，不阻断 |

#### ② 召回：去掉融合前硬阈值 + BM25F + 精确通道

| 文件 | 改动 |
|---|---|
| `src/rag/retriever.py` | Dense 不再按 0.54~0.58 过滤，只留很低下限防空；候选池 20~30 固定 |
| `src/rag/vectorstore.py` | 新增 BM25F 检索（内存 BM25 + jieba，分词词典取自 anchors/术语卡） |
| 同上 | 精确通道：`error_text`/英文标识/字段名做子串匹配，命中强加分 |

#### ③ 精排：reranker 为主，规则为特征

| 文件 | 改动 |
|---|---|
| `src/rag/reranker.py`（新增） | 接入 cross-encoder（`bge-reranker-v2-m3`，本地部署） |
| `src/rag/card_scoring.py` | 九条规则改为**加减分特征**，不再乘性否决；域隔离改软加分（≥0.6）；标题加权降低 |
| `src/rag/retriever.py` | `final = 0.6·rerank + 0.25·rule + 0.15·rrf` |

#### ④ 分级判定状态机

| 条件 | 状态 | 行为 | 分型 |
|---|---|---|---|
| 无候选 | NO_MATCH | 展示相近 3 卡 + @值班人 | gap |
| 首卡 rerank < T_low | NO_MATCH | 同上 | low_relevance |
| T_low ≤ 首卡 < T_high | **PARTIAL** | 答已知部分 + 说明缺失 + 附相近问题 + **进待补卡队列** | partial |
| 首卡 ≥ T_high | ANSWERED | 正常回答 | — |
| 拒答 | NO_MATCH | 调提示词 | refusal |

| 文件 | 改动 |
|---|---|
| `src/domain/enums.py` | `AnswerStatus` 增 `PARTIAL` |
| `src/services/qa_service.py` | 二态判定改为状态机；PARTIAL 走专门措辞与记录 |
| `T_low/T_high` | 在真实集上画 gold/非 gold 的 rerank 分布定标 |

### 2.3 生成与评测层（评审 §3.4 / §3.5）

#### 上下文组装

- 结构：`【主要依据】1 张 + 【补充】≤3 张 + 【关联】related 一跳 ≤2 张`（**已实现**）
- 补充：按 section 截断，不再截单卡尾部；附带 `card_id` 和卡型

#### 提示词

- 六类意图判断、已知/缺失说明（**已实现**）
- **未实现**：按卡型提供答案骨架（rule→规则/条件/失败表现/怎么办；trouble→原因/处理；flow→步骤/谁处理/时效；glossary→定义/系统叫法/在哪看）

#### 模型与参数

- 温度 0.2~0.3（**已实现 0.3**）
- 分级路由（ANSWERED+简单用 flash，PARTIAL/复合/trouble 用强模型）——**未做**
- 回复附「参考：卡标题」+ 写 `card_id`——部分完成（`card_id` 已进 trace）

#### 评测闭环

| 项 | 状态 |
|---|---|
| 分阶段 trace | ✅ 已做 |
| 真实问答集 | ✅ 已做（20 条；评审要求 200~300 条，需扩样） |
| Recall@20 / Recall@5 指标 | ❌ 未定义 |
| 要点覆盖率（key_facts） | 部分（`golden_cases` 有 key_facts，未接入新链路） |
| 找不到率 / 误答率 / 空答合理率 | ❌ 未定义 |
| 高水平反馈覆盖 | ✅ 已做 |
| 洞察报告 embedding 聚类 | ❌ 仍是前 6 字粗聚类 |

#### 新增：生成后事实校验（P2，先离线）

- 在评测脚本里校验必答字段（入口路径、关键数字、前置条件）

---

## 3. 实施顺序（评审 §4 路线图 + 依赖）

评审给的顺序是 P0 诊断 → P1 止血 → P2 结构 → P3 持续。**P0/P1 大部分已完成**，
下面对应到剩余工作：

### 阶段 A：知识库结构（P2 的 ②③）

| 步 | 内容 | 依赖 | 验证 |
|---|---|---|---|
| A1 | Schema 加 6 个字段（含 detail 打通） | — | 单测 |
| A2 | `question_patterns` 先补一批高价值卡（trouble + 高频未命中） | A1 | 人工抽检 |
| A3 | `card_loader` 产出多视角（问法/结论/正文块） | A1 | 单测 |
| A4 | `build_index` 一卡多向量，id=`{card_id}#{view}` | A3 | 索引块数统计 |
| A5 | **检索按 card_id 聚合** | A4 | 单测 + 真实集 |

> A5 是枢纽：聚合错了前面全白做。

### 阶段 B：检索质量（P2 的 ①④⑤⑥）

| 步 | 内容 | 依赖 |
|---|---|---|
| B1 | 去掉 Dense 融合前硬阈值 + 候选池 20~30 | A5 |
| B2 | BM25F + 精确通道 | A5 |
| B3 | 九条规则降级为特征 | B1 |
| B4 | 接 reranker，`final = α·rerank + β·rule + γ·rrf` | B3 |
| B5 | 查询理解（结构化 JSON + 多查询） | B1 |
| B6 | PARTIAL 分级状态机 + T_low/T_high 标定 | B4 |
| B7 | 提示词按卡型提供答案骨架 | B6 |

### 阶段 C：评测与收尾（P3）

| 步 | 内容 |
|---|---|
| C1 | 真实集扩样到 200~300 条（线上数据积累） |
| C2 | Recall@20/@5、找不到率、误答率指标 |
| C3 | 生成后事实校验（离线） |
| C4 | 模型分级路由 |
| C5 | 洞察报告 embedding 聚类 |

---

## 4. 关键风险

| 风险 | 说明 | 缓解 |
|---|---|---|
| **id 语义从 card_id 变为 `card_id#view`** | 全代码库大量用 `item.id` 当 card_id（retriever 14 处、eval 4 处） | 新增 `item.card_id` 字段，逐步替换；聚合层统一转回 card_id |
| 一卡多向量后候选池被同卡占满 | 未聚合先 RRF，一张卡多视角霸榜 | **聚合必须在 RRF 之前** |
| 多视角索引体积膨胀 | 239 卡 × 3 视角 × 分块 ≈ 1000+ 向量 | GLM 全量重建约 30 秒，可接受；按需增量 |
| reranker 增加延迟 | cross-encoder 本地部署，20 候选 | 先实测延迟；只精排候选池不扩 |
| PARTIAL 误答风险 | 答「部分已知」可能仍然错 | 提示词强制「已知/缺失」；监控误答率 |
| `question_patterns` 补 239 张卡工作量大 | 人工写 | 优先 trouble + 高频未命中卡；可用 LLM 生成后人工抽检 |
| 取消 Dense 硬阈值后误召回上升 | 候选变脏 | 靠 reranker + PARTIAL 判定兜底 |

---

## 5. 验收标准（评审 §3.5 指标体系）

| 指标 | 定义 | 目标 |
|---|---|---|
| Recall@20 | gold 在融合候选中比例 | ≥ 95% |
| Recall@5 | gold 在最终前 5 | ≥ 90% |
| 要点覆盖率 | 答案覆盖 key_facts 比例 | ≥ 80% |
| 找不到率 | 有卡可答却判 NO_MATCH | ≤ 5% |
| 误答率 | ANSWERED 但事实错/张冠李戴 | ≤ 5% |
| 空答合理率 | answerable=false 时正确拒答 | ≥ 95% |
| 回归保护 | 构造集 `eval_cards` | 不回退 178/178 |
| 回归保护 | 真实集 `eval_real` GLM | 不回退 13/15 |

> **评测集的细节级问题必须先建**：现有 `eval_cards` 全是整篇级问题
> （「审批流程是怎样的」），测不出多视角/分块的收益。需补
> `DETAIL_CASES`（「审批超时多久自动终止」这类），否则改造前后分数一样，等于没测。

---

## 6. 与 v1 方案的差异说明

v1 草案曾提议「删除 detail、只维护一份 body 自动切块」。**该方案作废**，
因为它偏离评审原文。本版严格遵循评审设计：

| 项 | v1（作废） | v2（本版，按评审） |
|---|---|---|
| detail | 删除 | **保留**，作详情层，分块入索引 |
| 索引 | 单视角 + 自动切块 | **三视角**（问法/结论/正文块） |
| body 上限 | 600→3000 | **保持 600**（摘要层），长内容进 detail |
| 新字段 | 不加 | 加 `question_patterns` 等 5 个 |
