# 知识卡长内容承载设计（detail 全链路打通 + 多视角索引）

> 版本：v1.0　｜　日期：2026-12-01
> 上游依据：`project-design-knowledge-retrieval-review.md` §3.2（知识库层）、§3.3（检索层）
> 定位：为「后续会导入更多、更长的知识原数据」做提前设计。
> 结论：**保留 `detail` 详情层并按评审设计实现**，不做「删除 detail、只维护 body 自动切块」的 v1 方案。

---

## 0. 目标与不变量

| 项 | 结论 |
|---|---|
| 长知识载体 | `detail`（详情层），不限长度，按块入索引 |
| 卡片摘要 | `body` 仍是摘要层，≤800 字，始终进 Prompt |
| 搜索单元 | 一个「视图块」（问法 / 结论 / 正文块），一个块一个向量 |
| 判定单元 | 仍是**一张卡**；检索后必须按 `card_id` 聚合 |
| Prompt 单元 | 卡正文（`body`）+ 命中的 `detail` 块，不塞整篇 detail |
| 现有 239 张卡 | 不加 detail 也照常工作（单块回退） |

**不变量 1**：向量库只负责「召回」，正文一律按 `card_id` 从磁盘 YAML 回填。
Chroma 的 metadata 只能存标量，document 也不是正文的可靠来源；把长正文塞进向量库会在换 provider、改卡、重建索引时反复出现「向量文本 A / 展示文本 B」的漂移。

**不变量 2**：聚合发生在融合之前。否则一张长卡的多块会占满候选池，把其他卡挤掉（评审 §4 风险表已列）。

---

## 1. 现状：长知识为什么装不下

三处断点，缺一处长知识就不可用：

| # | 位置 | 现状 | 后果 |
|---|---|---|---|
| 1 | `scripts/card_loader.build_embedding_text()` | 只拼 `title+one_liner+body+anchors`，**不含 detail** | 细节问题搜不到答案 |
| 2 | `scripts/build_index.py` | 一卡一个向量，id = `card_id` | detail 没有向量，永远是死角 |
| 3 | `src/rag/vectorstore._metadata_to_item()` | 不还原 detail | `context.py:130` 的 detail 回填恒为空（死代码） |

另有两处约束在数据上已经顶格：20 张卡 body 已到 600 字上限，54 张 ≥550 字；后端 `knowledge/` 有 388KB 规则、操作手册共 148KB 原始 Markdown，都进不了现在的单卡 600 字。

---

## 2. 目标知识模型

一张卡从「一个 intent」升级为「摘要 + 详情 + 结构化事实」三层：

```yaml
card_id: order-flow-approval
type: flow
title: 订单审批流程是怎样的？下单后什么时候发出？
one_liner: 下单命中审批规则就进待审批，审批通过后才真正向顺丰下单。

body: |                     # 摘要层 ≤800，始终进 Prompt
  ...一句话结论 + 关键路径...

detail: |                   # 详情层，不限长度，按标题切块入索引
  ## 审批规则匹配维度
  按成本类型、订单类型、付款方式匹配……
  ### 超时与驳回
  超时 N 小时自动驳回……

question_patterns:          # 真实口语问法 → 问法视图向量
  - 为什么我的订单一直在待审批
  - 审批多久没处理会怎样
  - 订单审批通过后多久发出

error_signatures: []        # 报错原文 → 精确通道（trouble 必填）
scope:                      # 适用/不适用，软过滤 + 生成时判断
  applies: [已开通审批规则的店铺]
  not_applies: [未配置审批规则]
preconditions: []           # 前置条件（「为什么没有这个字段」的答案）
fields: []                  # 字段名 → 含义（字段类问题答案载体）
related: [order-rule-approval-auto-reject, order-task-create]
```

新增 5 个字段的统一落地方式（用户已确认「schema 先全加、内容渐进」）：
- 模型、loader、校验先全部支持，字段可空；
- 校验只对**已填**的做类型检查，缺 `question_patterns` 只提示不阻断；
- 逐卡补内容，首批优先 trouble 与高频未命中卡。

`detail` 与 `body` 的分工是**硬约束**：`body` 写给「先看结论」的人，`detail` 写给「要查细节」的人。细节不再被压缩进 body，这是解决评审 Q1（body 600 vs 预算 3000）的根。

---

## 3. 视图与分块

### 3.1 三类视图

| 视图 | 组成 | 解决 |
|---|---|---|
| `qa` 问法视图 | `title + anchors + question_patterns` | 用户口语 ↔ 卡问法，字面不重合 |
| `summary` 结论视图 | `[module][type] title + one_liner` | 直接用结论匹配 |
| `detail` 正文块视图 | `[module/type/title]` 前缀 + 第 k 块 | 细节类问题 |

`qa` 视图**不含 body**：body 是答案，混进问法视图会稀释语义。正文块覆盖答案内容。

### 3.2 分块算法（标题优先 + 超长再切）

```
切块入口：chunk_text(detail or body, max_chars=500, overlap=80)

1. 按 Markdown 标题（## / ### / ####）切成小节，标题行随所属正文走；
2. 小节 ≤ max_chars → 直接成块；
3. 小节超长 → 按空行切段落，段落仍超长 → 按句号/分号切；
4. 相邻块保留 overlap 字尾，避免切断跨块事实；
5. 每块前缀 [module/type/title › 标题路径]，让块脱开卡片也能被读懂。
```

回退规则：`detail` 为空时，对 `body` 切块，保证正文内容在块粒度可检索。

### 3.3 示例

`detail` 有 3 个小节 → `qa` 1 个向量 + `summary` 1 个向量 + `detail` 3~5 个向量。
239 张卡按「平均 1 个 detail 块」估算约 700 向量，按全量 detail 估算上限约 2000，GLM 全量重建仍是一次命令的事。

---

## 4. 数据模型与存储契约

### 4.1 向量库：id 与 metadata 的新约定

| 项 | 旧 | 新 |
|---|---|---|
| 向量 id | `card_id` | `{card_id}#{view}`，detail 块再加 `#c{index}`，如 `order-flow-approval#detail#c2` |
| metadata.card_id | 无 | **必填**，聚合与磁盘回填的唯一键 |
| metadata.view | 无 | `qa` / `summary` / `detail` |
| metadata.chunk_index | 无 | 正文块序号，其余视图为 -1 |
| metadata.chunk_title | 无 | 块标题路径，回填时给 Prompt 用 |
| metadata.type / module | 无（运行时现读磁盘） | 写入，供过滤与无磁盘降级 |
| metadata.expires_at | 无 | 写入，供过期降权 |
| document | 整卡 `to_document_string()` | **只存该视图块的文本**（不含正文全文） |

> `KnowledgeItem.id` 保持 `card_id` 语义不变；视图 id 只存在于向量库层，由 loader 产出的「视图对象」携带。这样现有大量 `item.id == card_id` 的代码（retriever 14 处、eval 4 处）不用改。

### 4.2 视图对象

新增轻量结构（放 `scripts/card_loader.py`，或独立 `src/domain/models/card_view.py`）：

```python
@dataclass
class CardView:
    vector_id: str        # {card_id}#{view}[#cN]
    card_id: str
    view: str             # qa | summary | detail
    chunk_index: int      # -1 表示非正文块
    chunk_title: str
    text: str             # 向量化文本（含前缀）
    metadata: dict
```

`build_views(card) -> list[CardView]` 是唯一产出点，`build_index.py` 与 `test_e2e.py` 都调用它，避免再次漂移。

### 4.3 正文回填（替代向量库 document）

检索到候选后，**按 `card_id` 从磁盘全库取原始卡**，构造返回给 Prompt 的 `KnowledgeItem`：

- `retriever` 已有 `_load_corpus()`（全库缓存）+ `expand_related` 里已经按 card_id 从磁盘取 `to_knowledge_item()` 的先例，直接复用；
- `KnowledgeItem` 新增 `detail_hits: list[str]`，只装本次命中的 detail 块文本（按 chunk_index 排序），不装整篇 detail；
- `context.py` 回填改为：`body` + 命中的 `detail_hits`（不再是 `detail` 全文）。

好处：换 embedding、改卡、重建索引都不会让「展示正文」和「向量」不一致；Chroma 里 document 变小，索引体积可控。

---

## 5. 检索链改造（最小必要集）

只做让长知识「搜得到 + 回填对」必需的改动；reranker / BM25F / 查询理解不在本轮。

```
查询
 ├─ Dense × N 视图（qa / summary / detail 共享一个 collection，直接 top N）
 ├─ Sparse（沿用 $contains，字段加权重排，文档字段扩到视图文本）
 ↓
 跨视图按 card_id 聚合  ← 本轮新增（枢纽）
   · 同卡多块取最高分，记录命中块
   · qa / summary / detail 的分数可直接比较吗？→ 不同视图语义尺度不同，
     统一用「视图内名次」聚合：先各视图内排序，再按 RRF 合并到 card 粒度
 ↓
 规则重排（九条规则不变，输入从「卡」变「聚合后的卡 + 最高块分数」）
 ↓
 related 一跳 → 上下文组装（body + detail_hits）
```

**按名次聚合而非直接比分数**：qa 视图的余弦分与 detail 块的分部不可比；用 RRF 在「卡」粒度融合各视图名次，和现有 `_rrf_merge` 一致。实现上等于：把每个视图的 topN 当作一路「结果列表」，列表元素是 `(card_id, 该卡在此视图的最高分)`，再跨视图 RRF。

**阈值**：Dense 融合前硬阈值本轮不动（评审 R1 属检索层，另行处理）；为支持长知识，detail 视图**取分同卡最高块**，不因个别块低分把整卡裁掉。

---

## 6. 生成层

- 上下文结构不变（主要依据 / 补充 / 关联），单卡内容改为 `body + detail_hits`；
- 预算按 section 截断：body 优先保证，detail_hits 在剩余预算里按 chunk_index 顺序追加，超预算时标注「（更多细节未展开）」；
- `card_id` 与 `view` 写入 trace，便于事后归因「这条答案来自哪一块」。

---

## 7. 校验与治理

`scripts/validate_cards.py` 调整：

| 项 | 调整 |
|---|---|
| `body` | 上限放宽到 800（摘要层），错误文案改为「请把细节拆到 detail」 |
| `detail` | 不限长度；软上限 8000 字，超出提示建议拆卡而非拆块 |
| `question_patterns` | 已填则 ≥3 条、每条 ≤40 字；未填只提示（内容渐进） |
| `error_signatures` | `type: trouble` 且已填 detail 时建议配 ≥1 条 |
| `scope` / `preconditions` / `fields` | 类型校验（dict / list），不做必填 |

---

## 8. 验收标准

| 指标 | 定义 | 目标 |
|---|---|---|
| 视图块数 | 每卡 qa/summary/detail 块数统计 | 与卡数比例可解释 |
| Recall@10（块级） | gold 卡的任一视图块进候选 | ≥95% |
| Recall@5（卡级） | 聚合后 gold 卡在最终前 5 | 不回退现有真实集（13/15） |
| 细节召回 | `DETAIL_CASES`（如「审批超时多久自动终止」）gold 命中 | 改造后显著优于改造前 |
| 回填正确率 | Prompt 里 detail 块 = 命中块，不含未命中块 | 100% |
| 回归保护 | `eval_cards` 178/178、`eval_real` GLM 不回退 | 不回退 |

> 前提：先补 `DETAIL_CASES`。现有 `eval_cards` 全是整篇级问法（「审批流程是怎样的」），测不出分块收益；不补则改造前后分数一样，等于没测。

---

## 9. 风险与缓解

| 风险 | 缓解 |
|---|---|
| 一卡多向量后同卡霸榜 | **聚合必须在融合前**（§5 枢纽） |
| 视图分数不可比 | 按视图内名次 + RRF 聚合，不比原始余弦分 |
| 索引体积膨胀 | Chroma document 只存块文本；正文走磁盘；重建仍是一次命令 |
| 分块切断语义 | 标题优先切、超长按段落/句号切、保留 overlap |
| detail 与 body 重复给模型 | 回填时 `body` 与 `detail_hits` 去重（内容包含判断） |
| 239 卡补 detail 工作量大 | 字段可空、渐进补；首批 trouble + 高频未命中 |

---

## 10. 任务拆分（一步一步来，每步可独立验证）

阶段 A 只打通 detail 全链路；阶段 B 是多视角与聚合；阶段 C 是内容与评测。A 做完就能验证「长知识能不能被搜到」，再决定要不要上 B。

### 阶段 A：detail 全链路（最小可验证闭环）

| 步 | 内容 | 文件 | 验证 |
|---|---|---|---|
| A1 | `KnowledgeItem` 加 5 个新字段 + `detail_hits`；`CardView` 结构 | `src/domain/models/knowledge.py`、`card_view.py` | 单测：模型序列化 |
| A2 | `chunk_text()`：标题优先 + 超长再切 + overlap + 块前缀 | `scripts/card_loader.py`（或新建 `chunking.py`） | 单测：长 detail 切块数/边界 |
| A3 | `build_views(card)` 产出三类视图 | `scripts/card_loader.py` | 单测：视图数与 id 格式 |
| A4 | `build_index.py` / `test_e2e.py` 改用 `build_views` 写多向量；metadata 补全 | `scripts/build_index.py`、`scripts/test_e2e.py`、`src/rag/vectorstore.py` | 建库后块数统计 |
| A5 | `_metadata_to_item` 还原 `card_id/view/chunk_index`；**检索按 card_id 聚合**（RRF 在卡粒度） | `src/rag/vectorstore.py`、`src/rag/retriever.py` | 真实集不回退 + 单测 |
| A6 | 回填：按 `card_id` 从磁盘取卡，组装 `body + detail_hits` | `src/rag/retriever.py`、`src/rag/context.py` | 单测：命中块进 Prompt |
| A7 | `validate_cards.py` 按 §7 调整 | `scripts/validate_cards.py` | 现有 239 卡校验通过 |

> A5 是枢纽，聚合错了 A2~A4 全白做；A6 完成才有可观测的收益。

### 阶段 B：多视角质量（A 稳定后）

| 步 | 内容 | 依赖 |
|---|---|---|
| B1 | `question_patterns` 补首批（trouble + 高频未命中卡），进 qa 视图 | A4 |
| B2 | 视图级名次 RRF 调参（qa/summary/detail 权重） | A5 |
| B3 | 精确通道：`error_signatures` 子串匹配强加分 | B1 |
| B4 | detail 视图过期卡降权（读 `expires_at` metadata） | A4 |

### 阶段 C：评测与内容

| 步 | 内容 |
|---|---|
| C1 | 补 `DETAIL_CASES`（细节级问法），否则测不出分块收益 |
| C2 | 真实集扩样到 200~300 条 |
| C3 | 首批长卡：trouble（报错原文进 `error_signatures`）+ 操作手册长节（`detail` 存完整步骤） |
| C4 | 离线生成后校验（入口路径、关键数字、前置条件是否出现） |

---

## 11. 与其它方案的边界

| 方案 | 处置 |
|---|---|
| v1「删除 detail、body 自动切块」 | **作废**，偏离评审原文 |
| 「body 上限放到 3000」 | **不采用**：body 是摘要层，放大就回到「整篇塞单卡」的老问题 |
| reranker / BM25F / 查询理解 | 不在本文范围，属检索层（评审 §3.3），另列 |
| 按角色过滤、`related` 扩展 | related 已实现；角色过滤留待 `roles` 生效阶段 |

---

## 12. 已定决策

1. `CardView` 放 `src/domain/models/card_view.py`（领域模型，retriever 也要引）。
2. `chunk_text` 放 `src/rag/chunking.py`（建库与检索共用）。
3. 阶段 A 首次重建走**全量切块**：`detail` 为空时对 `body` 切块，所有卡都产出 qa / summary / detail 三类视图，一次到位。

全量切块下的额外注意：
- `qa` / `summary` 视图对每张卡恒有 1 个，`detail` 视图至少 1 个（body 回退），因此每卡最少 3 个向量；
- body 回退块与 `summary` 视图可能高度重复（body 首段≈one_liner），回填时要按内容包含去重；
- 重建后用块数统计确认：`块数 ≈ 卡数 × (2 + detail/body 块数)`，偏差过大说明切块参数有误。

---

## 13. 阶段 A 实施结果（2026-12-01）

### 13.1 已落地

| 步 | 内容 | 文件 |
|---|---|---|
| A1 | `KnowledgeItem` 加 5 新字段 + `detail_hits`/`view`/`chunk_index`；`CardView` | `src/domain/models/{knowledge,card_view}.py` |
| A2 | `chunk_text` 标题优先切 + 超长再切 + overlap | `src/rag/chunking.py` |
| A3 | `build_views` 产出 qa/summary/detail；`to_knowledge_item` 带新字段 | `scripts/card_loader.py` |
| A4 | `build_index`/`test_e2e` 写多向量；`add_views` + metadata 补全 | `scripts/build_index.py`、`src/rag/vectorstore.py` |
| A5 | 检索按 card_id 聚合（视图名次 RRF）；sparse 按卡去重 | `src/rag/retriever.py`、`src/rag/vectorstore.py` |
| A6 | `_hydrate_from_corpus` 从磁盘回填正文；`context` 只回填命中 detail 块 | `src/rag/retriever.py`、`src/rag/context.py` |
| A7 | `validate_cards` 按 §7 调整；239/239 通过 | `scripts/validate_cards.py` |
| A8 | 19 条多视角单测；GLM 全量重建 809 向量 | `tests/unit/test_rag/test_multiview.py` |

### 13.2 度量与归因（GLM embedding-3）

| 指标 | 改造前（单向量 239） | 改造后（多视角 809） |
|---|---|---|
| 构造集 `eval_cards` | 178/178 | **178/178** |
| 真实集聚合 Dense top5 | 13/15 | **13/15**（无退化） |
| 真实集端到端 top1 | 13/15 | **12/15** |
| 不可答误确认 | 0/5 | 0/5 |

**改造后回退 1 条，归因在规则重排层，不在多视角：**
- 案例：`下单接口报错，appid为3425`，gold `sdt-api-create-order-fail-reasons` 的 Dense 排第 1（0.808），
  但九条规则给竞争卡 40.85、gold 仅 6.81，压到第 8 名被 top5 截掉。
- 多视角把 gold 与竞争卡的相似度差从 0.046 压缩到 0.025，正好低于 `RAG_DENSE_PROTECT_MARGIN=0.03`，
  重排保护未触发。margin 扫描 0.02~0.05、crushed-out 兜底均无法同时救回两条平局卡的其它案例——
  根因是**规则层偏好标题字面匹配**（评审 R4 / Q3），属阶段 B。

**结论：阶段 A 的目标（长知识可检索、可回填、召回不退化）已达成。**
端到端 top1 的 1 条回退由规则重排导致，应作为阶段 B（规则降级为特征）的输入，不在 A 阶段调参掩盖。



## 14. body 上限 600→800 + detail 进入摘要视图（2026-12-14）

问题清单 #13：`detail` 仅 17/246 张卡在用，而 `body` 已顶格（55 张 ≥550、2 张恰好 600）。
长流程知识只能拆多张卡、靠 `related` 一跳补。

改动：
- `body` 上限 600 → 800（`src/services/card_validation.py`），给「一段完整流程」留出空间；
- `summary` 视图在标题 + 一句话答案后追加 `detail[:200]`（`src/rag/card_loader.py`），
  让「答案写在 detail 里」的长卡在摘要侧也能被语义召回（仅影响向量文本，不进 Prompt）；
- 新增 `card_warnings`：`body ≥550` 且无 `detail` 的卡给出「建议下沉 detail」提示
  （`validate_cards.py` 打印但不计入失败，保持 CI 通过）。
