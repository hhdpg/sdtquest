"""补卡草稿生成服务。

把「机器人答不上来」的问题转成**骨架草稿**，放进审核队列等人工补全。

设计边界（与 EvolutionService 一致且更严）:
- 只生成「安全结构」：card_id / type / module / title / anchors / 问法 /
  相似卡引用。一句话答案与正文一律留【待补】占位符，**绝不让模型编业务事实**。
- 引擎只写审核队列，**不写 data/cards**。入不入库由人工在看板点「通过」决定。
- 相似卡命中 → mode=amend（建议改老卡，勿重复建卡）；否则 mode=new。

为什么不自动起草正文:
    业务真相以后端为准。模型编的 one_liner/body 若无人工逐条核后端就入库，
    会污染检索库、比缺卡更糟。这里把「模型能安全做的」和「必须人来做的」
    切开，审核负担才可控。
"""

import json
import re
from datetime import datetime
from typing import Protocol

from loguru import logger

from src.domain.ports import GenerateOptions
from src.infrastructure.review_queue import ReviewQueue, fingerprint


class _TextLLM(Protocol):
    """草稿生成所需的最小 LLM 能力（只生成问法，不生成答案）。"""

    async def generate(self, prompt: str, options=None, model: str | None = None) -> str: ...


# 单次夜跑最多生成多少条草稿，避免队列被一次性刷爆
_MAX_DRAFTS_PER_RUN = 20
# 相似问题合并阈值：bge-m3 下同义问法通常 >0.9；0.85 兼顾「换说法」与「不误并」
_MERGE_SIM_THRESHOLD = 0.85
# 把问题转成人可读的 slug：中文无法转，统一用指纹兜底
_SLUG_RE = re.compile(r"[^a-z0-9]+")


def _normalize_q(text: str) -> str:
    """问题归一化（去空白/尾部标点），用于「完全相同」判定。"""
    return (text or "").strip().rstrip("？?。.").replace(" ", "")


# 疑问/语气词：兜底相似判定时剔除，避免「啊/吗/呢/怎么」等影响包含判断
_QUESTION_WORDS = (
    "怎么办", "怎么样", "怎么", "如何", "怎样", "为什么",
    "啥", "吗", "呢", "啊", "呀", "嘛", "？", "?", "。",
)


def _core_phrase(text: str) -> str:
    """提取问题核心短语（去掉疑问/语气词与标点），用于保守的包含式相似判定。"""
    s = (text or "").strip()
    for w in _QUESTION_WORDS:
        s = s.replace(w, "")
    s = re.sub(r"[\s，。,.!！?？~～、；;：:]+", "", s)
    return s


class DraftService:
    """补卡草稿生成服务。

    Attributes:
        review_queue: 草稿审核队列
        llm_client: 固定 LLM 客户端；仅在未传 provider_manager 时使用
        provider_manager: LLM 供应商管理器。传入后每次生成都取**当前**
            provider 的客户端，跟随 /api/llm/switch 运行期切换
        cards_dir: 可选卡片目录，用于判断「是否已有相似卡」
    """

    def __init__(
        self,
        review_queue: ReviewQueue,
        llm_client: _TextLLM | None = None,
        cards_dir: str | None = None,
        embedding_service=None,
        provider_manager=None,
    ):
        """
        初始化草稿生成服务。

        Args:
            review_queue: 审核队列
            llm_client: 固定 LLM 客户端（需有 async generate）。传了
                provider_manager 时本参数退化为兜底（manager 不可用时用）
            cards_dir: 可选卡片根目录
            embedding_service: 可选 EmbeddingService，用于「相似问题合并」的
                语义相似度判定；为 None 时退化为关键词重合（更保守）
            provider_manager: LLM 供应商管理器。与 QAService 同一范式：
                每次取当前 provider 的客户端，避免运行时切换后仍打旧模型。
        """
        self.review_queue = review_queue
        self.llm_client: _TextLLM | None = llm_client
        self.cards_dir = cards_dir
        self.embedding_service = embedding_service
        self.provider_manager = provider_manager

    def _current_llm(self) -> _TextLLM | None:
        """取当前生效的 LLM 客户端（有 manager 时随切换，否则用固定实例）。"""
        if self.provider_manager is not None:
            return self.provider_manager.llm
        return self.llm_client

    async def generate(self, items: list[dict], limit: int = _MAX_DRAFTS_PER_RUN) -> int:
        """
        从一批「未命中」记录生成骨架草稿。

        Args:
            items: [{question, count?, no_match_reason?, ...}]，已按频次排序更佳
            limit: 本次最多生成条数

        Returns:
            实际新增的草稿条数
        """
        created = 0
        for item in items[:limit]:
            question = (item.get("question") or "").strip()
            if len(question) < 4:
                continue
            # 已有终态草稿（通过/拒绝）→ 不再重复生成
            if self.review_queue.is_handled(question):
                continue

            # 先看是否和「待审草稿」相似：相似就合并进那条，不新建（相似问题归类）
            merged_id = await self._merge_into_pending(question, int(item.get("count") or 1))
            if merged_id:
                logger.info("相似问题已合并进待审草稿 | q={} | target={}",
                            question[:24], merged_id)
                continue

            similar = self._find_similar(question)
            try:
                anchors, patterns = await self._propose_terms(question)
            except Exception as e:
                logger.warning("草稿问法生成失败，用兜底 | q={} | error={}", question[:30], e)
                anchors, patterns = [question], []

            mode = "amend" if similar else "new"
            yaml_content = self._render_skeleton(
                question=question,
                count=int(item.get("count") or 1),
                reason=item.get("no_match_reason") or "gap",
                mode=mode,
                similar=similar,
                anchors=anchors,
                patterns=patterns,
            )
            draft_id = f"draft-{fingerprint(question)}"
            ok = self.review_queue.add(
                draft_id=draft_id,
                question=question,
                yaml_content=yaml_content,
                count=int(item.get("count") or 1),
                mode=mode,
                similar_card=similar.get("card_id", "") if similar else "",
                # 反馈来源带 record_id：草稿通过时据此回填评测样本的 gold 卡。
                origin=str(item.get("origin") or "gap"),
                record_id=str(item.get("record_id") or ""),
            )
            if ok:
                created += 1

        logger.info("补卡草稿生成完成 | 输入={} | 新增={}", len(items), created)
        return created

    # ── 相似草稿合并 ────────────────────────────────────
    async def _merge_into_pending(self, question: str, count: int) -> str | None:
        """
        如果新问题与某条待审草稿「语义相似」，就把问法并入那条草稿。

        判定顺序：
        1. 完全相同文本 → 直接视为重复（并入，避免重复计数错乱）；
        2. 有 embedding → 用 bge-m3 余弦相似度，≥阈值视为同一件事；
        3. 无 embedding → 退化为关键词重合（更保守，宁可漏并不可错并）。

        Args:
            question: 新问题
            count: 本次被问次数

        Returns:
            已合并的目标 draft_id；没有相似草稿返回 None
        """
        pending = self.review_queue.list_pending(limit=200)
        if not pending:
            return None

        target = await self._pick_similar_draft(question, pending)
        if target is None:
            return None

        # 把新问法作为额外 anchor 并入该草稿，并累加频次
        if self.review_queue.merge_terms(target["draft_id"], [question], count):
            return target["draft_id"]
        return None

    async def _pick_similar_draft(self, question: str, pending: list[dict]) -> dict | None:
        """
        从待审草稿里挑出与 question 最相似的一条（超过阈值）。

        Args:
            question: 新问题
            pending: 待审草稿列表

        Returns:
            最相似的草稿行，或 None
        """
        q_norm = _normalize_q(question)
        # 1) 完全相同文本优先
        for d in pending:
            if _normalize_q(d.get("question") or "") == q_norm:
                return d

        # 2) 语义相似度（有 embedding）
        if self.embedding_service is not None:
            try:
                # 先关键词粗筛到候选（≤8 条），只对候选做 embedding 精判，
                # 避免每条新问题都 embed 全部待审草稿（O(N×M) 浪费）。
                candidates = self._coarse_filter(question, pending)
                return await self._pick_by_embedding(question, candidates)
            except Exception as e:
                logger.debug("草稿语义合并失败，退关键词 | error={}", e)
        # 3) 关键词重合兜底
        return self._pick_by_overlap(question, pending)

    def _coarse_filter(self, question: str, pending: list[dict], limit: int = 8) -> list[dict]:
        """
        关键词粗筛：按核心短语/字符重合度取候选，供 embedding 精判。

        Args:
            question: 新问题
            pending: 待审草稿
            limit: 候选上限

        Returns:
            按重合度降序的候选草稿（无重合时退回前 limit 条，保证不致空集）
        """
        core = set(re.findall(r"[\u4e00-\u9fff]", question))
        if not core:
            return pending[:limit]
        scored = []
        for d in pending:
            dq = d.get("question") or ""
            d_chars = set(re.findall(r"[\u4e00-\u9fff]", dq))
            scored.append((len(core & d_chars), d))
        scored.sort(key=lambda x: x[0], reverse=True)
        return [d for _, d in scored[:limit]]

    async def _pick_by_embedding(self, question: str, pending: list[dict]) -> dict | None:
        """用 embedding 余弦相似度挑最相似的待审草稿。"""
        import math

        texts = [question] + [(d.get("question") or "") for d in pending]
        vecs = await self.embedding_service.embed_documents(texts)
        if not vecs or len(vecs) != len(texts):
            return self._pick_by_overlap(question, pending)

        def _norm(v):
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            return [x / n for x in v]

        qv = _norm(vecs[0])
        best, best_sim = None, -1.0
        for i, d in enumerate(pending, start=1):
            dv = _norm(vecs[i])
            sim = sum(a * b for a, b in zip(qv, dv))
            if sim > best_sim:
                best, best_sim = d, sim
        return best if best_sim >= _MERGE_SIM_THRESHOLD else None

    def _pick_by_overlap(self, question: str, pending: list[dict]) -> dict | None:
        """
        关键词重合兜底（无 embedding 时）。

        判定：去掉疑问/语气词后的核心串，一方包含另一方即视为同一问题
        （「如何新建订单」vs「如何新建订单啊」）。保守但不误并无关问题。
        """
        core = _core_phrase(question)
        if len(core) < 3:
            return None
        for d in pending:
            other = _core_phrase(d.get("question") or "")
            if len(other) < 3:
                continue
            if core in other or other in core:
                return d
        return None

    # ── 相似卡 ──────────────────────────────────────────
    def _find_similar(self, question: str) -> dict | None:
        """
        用全库卡查重，判断该问题是否已有近似卡（决定 new 还是 amend）。

        复用 CardLookup（与看板补卡查重同源），避免两套打分逻辑漂移。

        Args:
            question: 用户问题

        Returns:
            最相近的卡片 dict（含 card_id/title/module 等），或 None
        """
        try:
            from src.services.card_lookup import CardLookup
        except Exception as e:
            logger.debug("CardLookup 不可用 | error={}", e)
            return None
        lookup = CardLookup(self.cards_dir or "data/cards")
        best = lookup.best(question)
        if not best:
            return None
        # 只把「确实够像」的当相似卡（merge_suggested），避免弱相关也判 amend
        return best if best.get("merge_suggested") else None

    # ── 问法提议 ────────────────────────────────────────
    async def _propose_terms(self, question: str) -> tuple[list[str], list[str]]:
        """
        让 LLM 为问题提议口语问法与锚点（只生成「问题怎么说」，不生成答案）。

        Args:
            question: 用户问题

        Returns:
            (anchors, question_patterns)；LLM 不可用/解析失败时抛异常由上层兜底
        """
        llm = self._current_llm()
        if llm is None:
            raise RuntimeError("未配置 LLM")

        prompt = (
            "你是知识库编辑。用户问了一个问题，请只生成「这个问题还能怎么问」的"
            "不同口语说法，不要回答内容本身，不要编造业务事实。\n"
            "严格输出 JSON：{\"anchors\": [5 个简短关键词或短语], "
            "\"patterns\": [3 句口语化问法]}。中文。\n\n"
            f"用户问题：{question}"
        )
        text = await llm.generate(
            prompt, GenerateOptions(temperature=0.3, max_tokens=300),
        )
        anchors, patterns = self._parse_terms(text)
        # 至少保证 anchors 非空
        if not anchors:
            anchors = [question]
        return anchors, patterns

    @staticmethod
    def _parse_terms(text: str) -> tuple[list[str], list[str]]:
        """
        从 LLM 输出里解析 JSON（容忍包裹在代码块/前后噪声中）。

        Args:
            text: LLM 原始输出

        Returns:
            (anchors, patterns)，解析失败返回 ([], [])
        """
        m = re.search(r"\{.*\}", text or "", re.S)
        if not m:
            return [], []
        try:
            data = json.loads(m.group(0))
        except json.JSONDecodeError:
            return [], []
        anchors = [str(a).strip() for a in (data.get("anchors") or []) if str(a).strip()]
        patterns = [str(p).strip() for p in (data.get("patterns") or []) if str(p).strip()]
        return anchors[:8], patterns[:5]

    # ── 骨架渲染 ────────────────────────────────────────
    @staticmethod
    def _render_skeleton(
        question: str,
        count: int,
        reason: str,
        mode: str,
        similar: dict | None,
        anchors: list[str],
        patterns: list[str],
    ) -> str:
        """
        把问题渲染成带占位符的骨架 YAML（不写盘，只作文本存进队列）。

        Args:
            question: 触发问题
            count: 被问次数
            reason: 未命中分型
            mode: new / amend
            similar: 相似卡（amend 时非空）
            anchors: LLM 提议的问法锚点
            patterns: LLM 提议的口语问法

        Returns:
            YAML 文本
        """
        import yaml

        fp = fingerprint(question)
        card_id = str(similar.get("card_id")) if similar else f"faq-draft-{fp}"
        module = str(similar.get("module")) if similar else "待定"
        title = question[:40]
        data = {
            "card_id": card_id,
            "type": "faq",
            "title": title,
            "one_liner": "【待补：一句话结论，≤80 字，说清结论而非复述问题】",
            "body": (
                "【待补：业务事实正文，≥60 字。请核对 source_ref 指向的"
                "后端/文档，不要凭印象填写】"
            ),
            "anchors": anchors or [question],
            "question_patterns": patterns or [],
            "module": module,
            "source_ref": ["【待补：后端模块或文档出处】"],
            "related": [str(similar.get("card_id"))] if similar else [],
            "owner": "【待补：负责人】",
            "verified_at": datetime.now().strftime("%Y-%m-%d"),
            "expires_at": "【待补：到期日 YYYY-MM-DD】",
        }

        head = (
            f"# 草稿：{'建议并入已有卡' if similar else '疑似缺知识，需补新卡'}\n"
            f"# 触发问题被问 {count} 次 | 分型 {reason} | 指纹 {fp}\n"
        )
        if similar:
            head += (
                f"# 相似卡: {similar.get('card_id')}《{str(similar.get('title',''))[:30]}》\n"
                "# 建议把下面的问法补进相似卡的 anchors，而不是新建这张卡；\n"
                "# 若确认是新知识，把 card_id 改成一个新的唯一值。\n"
            )
        body = yaml.safe_dump(data, allow_unicode=True, sort_keys=False)
        return head + body
