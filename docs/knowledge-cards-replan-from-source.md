# 顺店通知识卡重规划（基于面客资料库原始数据）

> 版本：v1.0　｜　日期：2026-12-01
> 输入：钉钉「顺店通-面客资料库」文件夹（26 份原始文件）逐份盘点
> 已有的长内容承载能力：见 `knowledge-card-longform-design.md`（detail 分块 + 多视角索引已落地）
> 定位：**面客 + 客服答疑**。新建「服务开通」一组卡；敏感信息不入卡。

---

## 1. 结论先行

现有 239 张卡是「面客操作视角」，对**操作手册、报错**覆盖良好；但原始资料里有三块知识**没进卡或严重不足**：

| 缺口 | 原始资料 | 现有卡 | 影响 |
|---|---|---|---|
| **A. 服务开通流程** | 同城开通、企微授权、APPID 申请、付费功能开通、WMS 对接、商户开通、测试环境申请 | 4~9 张，零散 | 客服/售前最常被问「怎么开通/找谁/要什么材料」，答不出 |
| **B. 报错未结构化** | 客服 FAQ 16 类 + 同城 8 条服务覆盖报错 | 报错内容 23/23 已入卡正文，但 `error_signatures` **0/239 填** | 精确通道（子串强匹配）用不上，报错原文淹没在正文里 |
| **C. detail 深度** | 操作手册有 278 个四级小节（平均 149 字，最长 1431 字） | body 顶 600 字，20 张已满 | 细节问题（超时多久、要哪些字段）答得浅 |

同时有**两类资料不能按面客卡直接吸收**：
- **售卖视角**（产品简介 ×2、定价表、功能清单）→ 只提炼「版本差异/能做什么」的结论卡，不入定价明细；
- **敏感数据**（系统地址、生产/测试账号密码）→ **一律不入卡**。

---

## 2. 原始资料逐份盘点

| # | 文件 | 类型 | 知识价值 | 处置 |
|---|---|---|---|---|
| 1 | 顺店通操作手册-1202 | docx 80KB | 主操作手册，已解析 | 已入卡；补 detail 长节 |
| 2 | 顺店通常见问题集-客服 | docx | **16 类报错原文+原因+处理** | 补 trouble 卡 + error_signatures |
| 3 | 商户开通与订阅关联手册 | docx 17KB | **运营平台**开通商户流程 | ⚠ 运营视角→客服「怎么开通」回答用 |
| 4 | 开通同城急送常见问题 | xlsx | **8 条服务覆盖报错原文** | 补同城 trouble 卡 |
| 5 | 同城急送下单指引 | pptx | 下单操作 | 已有 sdt-task-tc-order，补 detail |
| 6 | 同城急送服务操作指引 | docx | 同城服务配置操作 | 已有 19 张，补 detail |
| 7 | 同城急送功能申请开通流程 | pptx | **同城开通流程** | 服务开通组 |
| 8 | 工单及数据看板方案 | pptx | 工单业务方案（偏方案） | 提炼流程卡 |
| 9 | 工单模块操作手册 | pptx | **工单操作台/客服/小程序操作** | 补工单 task/flow 卡 |
| 10 | 功能服务申请开通指引 | docx | **APPID/测试环境/付费功能开通（邮件流程）** | 服务开通组（脱敏） |
| 11 | 企业微信授权指引 | docx | **企微授权逐步操作** | 补企微 detail |
| 12 | 连锁门店场景码方案 | pptx | 场景码方案（偏方案） | 已有场景码卡，补 detail |
| 13 | 智能监控介绍 | pptx | 监控方案（偏介绍） | 已有 7 张，补 detail |
| 14 | 产品简介 0909 | pptx | 售卖视角 | 仅提炼版本/能力结论 |
| 15 | 产品简介 260526 | pptx | 售卖视角（新版） | 同上，覆盖旧版 |
| 16 | 定价表 20260320 | xlsx | **价格明细** | 不入卡（敏感/易变） |
| 17 | 功能清单 261020 | xlsx | 功能/版本/售卖映射 | 提炼版本能力卡，不入明细 |
| 18 | 系统地址和体验账号 | docx | **账号密码/内网地址** | **一律不入卡** |

> 视频、售前名单、外发脱敏材料等无文本知识，跳过。

---

## 3. 新知识体系（一卡一意图，按受众分层）

```
data/cards/
├── order/    订单域（35）           业务人员：下单/审批/运单
├── sdt/      顺店通通用（170）       业务人员：系统管理/业务配置/开放接口/同城
├── settle/   结算、cost/成本、adi/阿迪、perf/绩效、hr/人事
└── setup/    ★新增「服务开通」     客服/售前：怎么开通、找谁、要什么材料
```

### 3.1 新增 setup/ 组（约 12~16 张）

| 卡 | 类型 | 解决的问题 |
|---|---|---|
| `setup-flow-city-service` | flow | 同城急送服务开通完整流程（谁开、顺序、配置项） |
| `setup-trouble-city-coverage` | trouble | 同城「服务覆盖更新」8 条报错（error_signatures） |
| `setup-flow-wecom-auth` | flow | 企微授权逐步操作（补现有 2 张卡的 detail） |
| `setup-flow-appid-apply` | flow | 开放接口 APPID/密钥申请（脱敏：只说找谁、要什么，不给账号） |
| `setup-flow-test-env` | flow | 测试环境对接申请（脱敏） |
| `setup-flow-paid-feature` | flow | 付费功能开通（智能监控/同城/调度/合单/财务…） |
| `setup-flow-wms-docking` | flow | 外部 WMS 对接设置 |
| `setup-flow-merchant-open` | flow | 商户开通（客服视角：客户问「怎么开账号」怎么答，不写运营内部细节） |
| `setup-rule-version-capability` | rule | 各版本（标准/专业/高级/旗舰）含哪些能力 |
| `setup-glossary-onboarding` | glossary | 开通相关术语（APPID/顾客编码/月结卡号/组织编码） |

> 运营平台内部细节（治水提需求、邮件收件人、账号密码）不进卡正文；只保留「客户问怎么开通时，告诉他走什么流程、找谁要材料」这一层。

### 3.2 补强现有卡（不新增卡）

| 动作 | 对象 | 方式 |
|---|---|---|
| 补 `error_signatures` | 全部 30 张 trouble + 新增同城/工单 trouble | 从 FAQ / 同城报错集抽报错原文 |
| 补 `question_patterns` | 高频未命中卡（trouble + 各域 top 卡） | 用户口语问法 ≥3 条 |
| 补 `detail` | body 已顶 600 的 20 张 + 工单/监控/企微卡 | 从手册对应小节搬细节，解除压缩 |
| 补工单卡 | 工单操作台/客服/小程序 | 3~5 张 task/flow |

---

## 4. 字段落地（沿用长内容设计）

| 字段 | 本轮用法 |
|---|---|
| `detail` | 手册长节原文搬入，按标题切块入索引（已实现） |
| `error_signatures` | 报错原文；trouble 必填；进精确通道（阶段 B） |
| `question_patterns` | 口语问法；high 价值卡先补 |
| `preconditions` | 「开通前要准备什么」（setup 卡核心） |
| `scope` | applies/not_applies（如「已开通同城的客户」） |
| `fields` | 开通类字段含义（顾客编码、月结卡号、组织编码） |

---

## 5. 敏感信息红线

| 内容 | 处置 |
|---|---|
| 生产/测试地址、账号、密码 | **不入卡**，不入 detail，不入 question_patterns |
| 内部邮箱、收件人 | 不入卡正文；卡里只写「找售前/项目组」 |
| 价格明细 | 不入卡 |
| 治水链接、运营平台内部路径 | 客服卡不写；若必须，写「运营平台」泛称 |

> 校验脚本加一条：body/detail 命中 `密码`/`密码：`/`@sf-express.com`/`ceshi`/内网域名 → 报错阻断。

---

## 6. 实施顺序

### 阶段 S1：报错结构化（收益最快、最确定）
1. 客服 FAQ 23 类报错已全部入卡正文，但都在 body 里——**把报错原文抽到 `error_signatures`**（30 张 trouble 全量）；
2. 同城 8 条服务覆盖报错 → 新建 `setup-trouble-city-coverage`；
3. 校验 trouble 卡 `error_signatures` 必填；精确通道（阶段 B）接入后直接生效。
> 注：这一步不改正文内容，只把已有的报错原文结构化成可精确匹配的字段，风险低、见效快。

### 阶段 S2：服务开通组
1. 建 `setup/` 目录，按 §3.1 建 10 张卡（flow/trouble/glossary）；
2. 从开通指引/企微/同城 PPT 抽 `preconditions` + `detail`；
3. 脱敏检查 + 校验脚本红线。

### 阶段 S3：detail 深化
1. 20 张满 600 字的卡，把细节搬到 detail；
2. 工单/监控/企微卡补 detail；
3. 重建索引，`DETAIL_CASES` 验证细节召回。

### 阶段 S4：售卖视角收口
1. 产品简介/功能清单 → 1 张 `setup-rule-version-capability`；
2. 定价不入卡。

---

## 7. 验收

| 指标 | 目标 |
|---|---|
| trouble 卡 error_signatures 覆盖率 | 100% |
| setup/ 卡数 | ≥10 |
| body 满 600 的卡 | 降到 0（细节进 detail） |
| 真实集（含新问法）top1 | 不回退当前基线，新增开通类问法可答 |
| 敏感信息扫描 | 0 命中 |

---

## 8. S1 执行结果（2026-12-01）

### 已落地
- 23 张 trouble/异常相关卡补 `error_signatures`（报错原文严格取自客服 FAQ / 同城报错集 / 业务规则）；
- 新建 `setup-trouble-city-coverage`（同城「服务覆盖更新」7 条报错原文）；
- `build_views` 把 `error_signatures` 并入 **qa 视图文本 + metadata**——此前只在磁盘回填用、检索不到；
- 重建 GLM 索引：240 卡 / 813 向量；`validate_cards` 240/240 通过。

### 验证
| 指标 | 结果 |
|---|---|
| 报错原文精确召回（6 条抽样） | **6/6** |
| eval_real 真实集 top1 | 80%（与 S1 前一致，无回退） |
| eval_cards 构造集 | 178/178 |
| 单测（含新增 error_signatures 用例） | 20/20 |

### 未填的 7 张 trouble（如实记录，不造假）
`order-trouble-no-permission` / `sdt-api-error-code-retryable` / `sdt-api-fee-push-trouble` /
`sdt-trouble-miniapp-loading` / `sdt-api-order-created-but-failed` / `sdt-api-shop-push-trouble` /
`hr-trouble-no-type` —— 这些是「现象/排查流程」类，正文里没有可精确匹配的单条报错原文，
强行填会污染字段语义。待后续从真实日志补到具体报错串再填。

> 精确通道（阶段 B：error_signatures 子串强匹配）尚未接入检索链路，本轮只把字段补齐并入 qa 视图；

---

## 9. S2 执行结果（2026-12-01）

### 盘点修正
原计划建 10 张 setup 卡，实际盘点发现有 6 类**已有卡**（较薄），真正缺的只有 3 类：

| 原计划卡 | 实际处置 |
|---|---|
| 同城开通 / 企微授权 / APPID / 商户开通 / WMS / 版本能力 | **已有卡**，不重复新建 |
| 测试环境申请 | **新建** `setup-flow-test-env` |
| 付费功能开通 | **新建** `setup-flow-paid-feature` |
| 开通术语 | 已被现有卡覆盖，不建 |
| 同城服务覆盖报错 | S1 已建 `setup-trouble-city-coverage` |

### 已落地
- 新建 2 张卡：`setup-flow-test-env`、`setup-flow-paid-feature`（均脱敏：只说找谁、要什么材料，不含账号密码/内部邮箱）；
- 补 detail：`sdt-flow-tc-service-setup`（同城功能权限配置：勾选返回运单号、店铺ID/经纬度两项、怎么判断配置通过）、`sdt-task-wecom-auth`（部门地址两种模式、可见范围两种方式）；
- 重建 GLM 索引：242 卡 / 824 向量；`validate_cards` 242/242 通过。

### 验证
| 指标 | 结果 |
|---|---|
| 开通类问法召回（6 条抽样） | **6/6** |
| eval_real 真实集 top1 | 80%（无回退） |
| eval_cards 构造集 | 178/178 |
| 单测 | 133 通过 |

### 未做的事（如实记录）
- 版本能力卡、WMS 卡正文已完整，未补 detail（避免重复/价格敏感）；
- 测试环境申请卡只到「找项目组、要什么材料」的粒度，**不含真实账号密码**（红线）。

---

## 10. S3 执行结果（2026-12-01）

### 计划修正（重要）
原计划「把 20 张满 600 字卡的细节搬进 detail」——**盘点后发现前提是错的**：
这 20 张卡内容完整、无压缩痕迹（结尾都是完整句，只有正常交叉引用），
机械拆分只会破坏「结论先行」的正文结构。真正被漏掉的长知识是
**操作手册里有、但没进卡的小节**。

### 已落地
| 动作 | 卡 | 内容 |
|---|---|---|
| 补 detail | `sdt-rule-order-option-limit` | 下单规则「数据展示方式 8 种」+ 下单页面特殊设置 + 港澳台寄递 |
| 补 detail | `order-glossary-order-fields` | 普通快递信息字段逐一释义（POS/运单号/付款方式/业务类型/物品/重量…） |
| 补 detail | `sdt-task-wecom-auth` | 两个必勾项（成员基本信息+敏感信息）+ 两处可见范围一致 + 完整收尾 |

### 顺带修复：多视角聚合策略缺陷
S3 给企微卡补 detail 后被切成多块，暴露出旧聚合策略的问题：
**按视图名次 RRF 累加**会让 detail 块多的卡靠「视图数量」刷分，反超单视图更相关的卡
（实测：企微卡 7 个 detail 块盖过相似度更高的 gold 标签卡，eval_real 掉到 73%）。

修正为：**以「该卡最高视图相似度」为主序，多视图命中数仅作同分 tiebreaker**。
修正后 eval_real 恢复 80%，标签卡回退消失。

### 验证
| 指标 | 结果 |
|---|---|
| 细节类问法召回（含新增 detail） | 6/6 |
| eval_real 真实集 top1 | 80%（无回退） |
| eval_cards 构造集 | 178/178 |
| 单测 | 134 通过（全量仅 1 条历史 session 失败，与本改动无关） |

### 未做的事（如实记录）
- 20 张满 600 卡片**未机械拆分**——它们不缺细节，强拆是负优化；
- 细节类问题 Dense 召回正确，但部分被**规则重排压制**（如「下单页面特殊设置」raw rank 0 却掉出 top3）——属阶段 B 的规则降级，S3 不越界。

---

## 11. S1–S3 自检：发现并修复的 3 个 bug（2026-12-01）

回检 S1–S3 全部改动，发现 3 个真实缺陷（均已修复 + 补回归单测）：

| # | 位置 | 问题 | 影响 | 修复 |
|---|---|---|---|---|
| 1 | `vectorstore._metadata_to_item` | `TYPE_MAP.get(raw, KnowledgeType(raw))` 的默认参数被 Python **eager 求值**，`KnowledgeType("task")` 抛 ValueError 被 except 吞掉 | 所有视图记录的 type 静默退化为 MANUAL（卡型过滤/重排失真） | 改为 `if raw in TYPE_MAP` 显式判断 |
| 2 | `chunking.chunk_text` | overlap 跨小节边界也加尾 | 相邻小节串味（「企微授权」块混进「月结账号」内容） | overlap 只在同一小节内生效，换节重置 |
| 3 | `main._check_index_consistency` | 仍假设「卡数 == 向量数」 | 一卡多向量后每次启动都误报「索引未同步」error 日志（242 卡 vs 829 向量） | 改为「向量数 ≥ 卡数」，只有少于卡数才报缺失 |

修复后重跑：eval_real 80%、eval_cards 178/178、140 条 RAG 单测通过。
（最后一轮细节抽查遇 GLM embedding 余额耗尽 429，属账户额度问题，非代码缺陷。）

---

## 12. Embedding 切换到本地 bge-m3（2026-12-01）

### 背景
GLM embedding-3 余额耗尽（429）。核实：**对话模型 `glm-4-flash` 免费，收费的是 `embedding-3`**——两者是不同模型，用户此前把"GLM 免费"当成了包括 embedding。

### 实测对比（同一 15 条真实集）
| embedding | 阈值 | 可答 Top-1 | 误确认 | 成本 |
|---|---|---|---|---|
| GLM embedding-3 | 0.59 | 12/15 | 0/5 | 按 token 收费 |
| bge-m3（本地） | 0.52 | **11/15** | **0/5** | **0** |

**召回层二者持平**（gold 进 Dense top5 均 13/15）。差的 1 条：
- `新建运单` → gold Dense 就没召回（知识缺口，换 embedding 救不了，GLM 也一样）
- `appid` → Dense 排第 1 但被规则重排压下去（阶段 B 问题，与 embedding 无关）

### 架构改造：embedding 与对话 provider 解耦
原 `LLM_PROVIDER` 把对话模型和 embedding 绑死。新增 `EMBEDDING_PROVIDER`（留空跟随 LLM_PROVIDER）：
- `LLMProviderManager` 新增 `embedding_provider`；`embedding` / `collection` 走它，`llm` 走对话 provider；
- 相似度阈值（`_using_glm` / `_dense_confirm_threshold`）改判 **embedding_provider**；
- 上下文窗口预算（`context.py`）仍跟对话 provider（GLM 大窗口）；
- `/api/llm/switch` 只切对话模型，索引校验改用 embedding 集合。

### 当前配置（.env）
```
LLM_PROVIDER=glm                 # 对话 glm-4-flash（免费）
EMBEDDING_PROVIDER=local         # embedding 本地 bge-m3（零成本）
RAG_DENSE_CONFIRM_THRESHOLD=0.52 # bge-m3 多视角标定
```
> 注意：若部署环境注入了旧的 `RAG_DENSE_CONFIRM_THRESHOLD`，会覆盖 .env——当前工具会话就出现过注入 0.48。

### 验证
- 端到端：bge-m3 检索 + GLM 生成跑通，答案正常；
- 全量单测 581 通过（仅 1 条历史 session 失败，无关）；
- 本地建库 32 秒，无 API 限流。

---

## 13. 手册 278 节逐一对照补 detail（2026-12-01）

### 方法
解析操作手册正文（`系统功能操作说明` 之后），切成 88 个有实质内容（≥80 字）的小节；
逐节与现有卡比对覆盖度，分三类：**57 节已有对应卡、29 节疑缺、2 节可补 detail**。
从 29 节里筛出**高价值业务细节**（排除新增/查询/删除账号组织这类通用 CRUD）。

### 已落地
| 动作 | 目标卡 | 内容 |
|---|---|---|
| 补 detail | `sdt-task-approval-settings` | 三种审批模式（全组织/分组织/指定固定人） |
| 补 detail | `sdt-task-shop-manage` | 电子面单授权三步（购买应用/token/刷新）+ 新增配置字段 |
| 补 detail | `sdt-task-scenario-code` | 二维码字段 + 下载编辑删除 + 云打印机绑定 |
| 补 detail | `order-task-config-options` | 账单自定义字段传值 + 逻辑控制入口 |
| 补 detail | `sdt-flow-quick-receipt` | PC 首页快速收单入口 + 月结付款/门店调拨关联 |
| **新建卡** | `order-rule-logic-control` | 下单选项逻辑控制（字段联动规则） |

> 跳过：手工合并、WMS、收单主流程——现有卡已完整，重复补无意义。

### 验证
| 指标 | 结果 |
|---|---|
| 新增细节问法召回（7 条） | **7/7** |
| eval_real top1 | 73%（无回退） |
| eval_cards 构造集 | 99%（177/178，1 条为规则重排对新增相关卡的正常波动，线上 Top-3 内） |
| validate_cards | 243/243 |
| 单测 | 140 通过 |

### 说明
- eval_cards 是**纯规则打分基线**（不走向量库），新增卡/锚点会让相关卡字面竞争，属阶段 B（规则降级为特征）要解决的问题；
- 线上向量检索链路（bge-m3）下两条争议题的 gold 都在 Top-5 内，未真实丢失。
- 手册里"疑缺"的其余节多为系统管理类 CRUD（增删改查账号/组织），问答价值低，按约定不做。

---

## 14. 抽检"已有卡"节，补标题有但 detail 不全的卡（2026-12-01）

### 方法
63 个"标题已命中卡"的节，对比"节内容实词"在对应卡 body+detail 的覆盖率，人工核对低覆盖节。

### 补了 7 张 detail（都是卡有主干、缺细节）
| 卡片 | 补的细节 |
|---|---|
| `sdt-rule-data-security` | 三类查询权限粒度（寄件地址簿/移动端订单/PC 订单） |
| `order-glossary-value-added` | 官方 9 项增值服务（基础保/定额保/密钥认证/包装/微派…） |
| `order-glossary-order-types` | 每种下单类型的寄件/收件字段规则 + 成本类型↔收件信息填充关系 |
| `sdt-task-month-paycode` | 月结付款码入口 + **5 分钟有效期** |
| `sdt-flow-requisition` | 要货单三字段（收货信息/发货仓库需仓库标签/商品） |
| `sdt-glossary-monitoring-monthly-card` | 月结卡**新增后默认停用**，启用/停用规则 |
| `sdt-task-order-tag` | 组织标签（查询标签/合单标签）与订单标签的区别 |

### 验证
| 指标 | 结果 |
|---|---|
| 新增细节问法召回（7 条） | 6/7（1 条 gold 在 Dense top2、被规则重排压到第4，召回未丢） |
| eval_real top1 | 73%（无回退） |
| eval_cards | 177/178（同 S13，规则层字面竞争） |
| validate_cards | 243/243 |
| 单测 | 140 通过 |

> 有 detail 的卡从 9 张增至 16 张。仍有个案被规则重排压制（阶段 B 待解决）。
