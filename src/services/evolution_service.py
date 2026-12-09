"""自我进化洞察服务模块。

从群内问答记录里发现「机器人回答不了」的问题，并分型归类，形成夜间洞察报告。

三类未命中，处理方式完全不同:
- refusal（检索命中却被拒答）：知识其实在库里，是提示词/作答环节误伤，
  优先调优即可救回，不需要补知识。
- low_relevance（检索到候选但未确认相关）：多半是**已有卡**的问法没覆盖，
  优先改老卡的 title/anchors，而不是新建。
- gap（检索无结果）：库里真的没有，需要补卡片。

报告还会对每条问题做一次「疑似已有卡」旁证：用全库卡片做关键词打分，
分数够高说明卡其实存在、只是检索没召回/没确认，应改卡或调检索而非补新卡。

设计边界:
- 本服务只做「发现问题 + 归类 + 出报告」，**不自动写知识卡**。
  业务真相以后端为准，自动生成卡片会污染检索库，必须人工审核后入库。

聚类策略:
- 优先用 embedding 语义聚类把同义问法归组（「怎么下单」「如何新建订单」同类），
  按被问频次排序，先补高频问题；
- 未注入 embedding 服务时回退到「问题前 N 字」的粗聚类（保底可用）。
"""

import math
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Protocol

from loguru import logger


class _InsightRepo(Protocol):
    """洞察所需的问题仓储能力（结构性子类型，不强制继承）。"""

    def no_match_breakdown(self, days: int = 7) -> dict[str, int]: ...

    def list_no_match(
        self, days: int = 7, limit: int = 200, reason: str | None = None,
    ) -> list[dict]: ...

    def list_useless_feedback(self, days: int = 7, limit: int = 200) -> list[dict]: ...


class _Embedder(Protocol):
    """洞察所需的向量化能力。"""

    async def embed_documents(self, texts: list[str]) -> list[list[float]]: ...


# 每类最多列出多少条示例问题
_SAMPLE_LIMIT = 10
# 语义聚类阈值：bge-m3 下同义问题的余弦相似度通常 >0.9，
# 0.85 既能合并换说法的问句，又不会把不同业务问题揉在一起。
_CLUSTER_THRESHOLD = 0.85
# 参与聚类的唯一问题上限：夜间任务，过量时只处理最高频的一批
_CLUSTER_MAX_ITEMS = 300


class EvolutionService:
    """自我进化洞察服务。

    Attributes:
        question_repo: 问题仓储（读取未命中记录）
        embedding_service: 可选的向量化服务，用于语义聚类
        cards_dir: 可选的卡片目录，用于「疑似已有卡」旁证
    """

    def __init__(
        self,
        question_repo: _InsightRepo,
        embedding_service: _Embedder | None = None,
        cards_dir: str | Path | None = None,
    ):
        """
        初始化洞察服务。

        Args:
            question_repo: 实现 list_no_match / no_match_breakdown 的仓储
            embedding_service: 可选 EmbeddingService，用于语义聚类；
                为 None 时回退到前缀粗聚类
            cards_dir: 可选卡片根目录，用于判断「这个问题是否已有卡」；
                为 None 时不做旁证
        """
        self.question_repo = question_repo
        self.embedding_service = embedding_service
        self.cards_dir = Path(cards_dir) if cards_dir else None
        self._scorer = None
        self._scorer_tried = False
        self._cards: list[dict] = []

    def breakdown(self, days: int = 7) -> dict[str, int]:
        """
        L0：未命中分型统计。

        Args:
            days: 统计最近 N 天

        Returns:
            {"refusal": n, "gap": n, "unknown": n}
        """
        data = self.question_repo.no_match_breakdown(days=days)
        logger.info("未命中分型统计 | days={} | {}", days, data)
        return data

    def build_insight_report(self, days: int = 7) -> str:
        """
        生成夜间洞察报告（Markdown）。

        Args:
            days: 统计最近 N 天

        Returns:
            Markdown 文本
        """
        # 语义聚类需要请求 embedding。若调用方已在事件循环内（如 AsyncIOScheduler
        # 直接调用本方法），在同线程无法再 asyncio.run，改在独立线程（自带新循环）
        # 中生成并等待结果；否则原地执行。
        # 这样公开接口既能在同步脚本里直接调用，又能在异步服务里安全使用。
        if self.embedding_service is not None and self._in_running_loop():
            import threading

            holder: dict[str, str] = {}

            def _run() -> None:
                holder["report"] = self._build_report_sync(days)

            worker = threading.Thread(target=_run, daemon=True)
            worker.start()
            worker.join()
            return holder.get("report", "")
        return self._build_report_sync(days)

    @staticmethod
    def _in_running_loop() -> bool:
        """当前线程是否已有正在运行的事件循环。"""
        import asyncio

        try:
            asyncio.get_running_loop()
            return True
        except RuntimeError:
            return False

    def _build_report_sync(self, days: int = 7) -> str:
        """
        同步生成洞察报告（build_insight_report 的实现主体）。

        此时调用线程内没有运行中的事件循环，语义聚类可安全用 asyncio.run。

        Args:
            days: 统计最近 N 天

        Returns:
            Markdown 文本
        """
        breakdown = self.breakdown(days=days)
        total = sum(breakdown.values())
        refusal = breakdown.get("refusal", 0)
        gap = breakdown.get("gap", 0)
        low_relevance = breakdown.get("low_relevance", 0)
        unknown = breakdown.get("unknown", 0)

        # 全量「没用」反馈（含 success 回答）：这是「答得很简陋 / 答非所问」
        # 的主要发现渠道 —— 状态是 success，但用户并不满意。
        # 必须在「无未命中」的早退之前取，否则这类问题会被整体吞掉。
        useless_all = self.question_repo.list_useless_feedback(days=days, limit=500)
        success_useless = [i for i in useless_all if i.get("status") == "success"]

        if total == 0 and not success_useless:
            return f"# 知识库洞察（近 {days} 天）\n\n近 {days} 天没有未命中的问题，状态良好。"

        lines = [f"# 知识库洞察（近 {days} 天，截至 {date.today().isoformat()}）", ""]
        lines.append(f"未命中合计 **{total}** 条，分三类处理：")
        lines.append("")
        lines.append(f"- **误伤（检索命中却拒答）**：{refusal} 条 —— 知识在库里，优先调提示词即可救回")
        lines.append(f"- **候选不准（检索到候选但未确认相关）**：{low_relevance} 条 —— "
                     "多半是已有卡问法没覆盖，优先改 title/anchors")
        lines.append(f"- **真缺知识（检索无结果）**：{gap} 条 —— 需要补卡片")
        if unknown:
            lines.append(f"- **历史遗留（无分型）**：{unknown} 条 —— 旧版本记录，仅供参考")
        lines.append("")

        # 误伤类：列出问题，提示去调优
        refusal_items = self.question_repo.list_no_match(days=days, limit=_SAMPLE_LIMIT, reason="refusal")
        if refusal_items:
            lines.append("## 需要调优（检索命中却拒答）")
            lines.append("这些问题检索到了卡片却被判定没资料，多半是提示词过保守，可先自查：")
            for item in refusal_items[:_SAMPLE_LIMIT]:
                lines.append(f"- {item['question'][:60]}")
            lines.append("")

        # 候选不准类：列出问题 + 疑似已有卡，提示改卡而非补新卡
        low_items = self.question_repo.list_no_match(
            days=days, limit=_SAMPLE_LIMIT, reason="low_relevance",
        )
        if low_items:
            lines.append("## 需要改进老卡（检索到候选但未确认相关）")
            lines.append("这些问题并非库里没有，而是已有卡的问法/措辞没接住，"
                         "优先补 anchors/title，别新建卡：")
            for item in low_items[:_SAMPLE_LIMIT]:
                lines.append(f"- {item['question'][:60]}{self._similar_hint(item['question'])}")
            lines.append("")

        # 缺知识类：列出问题 + 是否已有用户反馈 + 疑似已有卡旁证
        gap_items = self.question_repo.list_no_match(days=days, limit=_SAMPLE_LIMIT, reason="gap")
        if gap_items:
            lines.append("## 需要补知识（检索无结果）")
            lines.append("这些问题库里没有，建议补卡片（业务口径以后端为准）：")
            for item in gap_items[:_SAMPLE_LIMIT]:
                solved = "（用户反馈已解决）" if item.get("feedback") == "resolved" else ""
                lines.append(
                    f"- {item['question'][:60]}{self._similar_hint(item['question'])}{solved}"
                )
            lines.append("")

        # 用户反馈汇总：已解决的问答是补充知识的最佳素材
        all_items = self.question_repo.list_no_match(days=days, limit=500)
        resolved = [i for i in all_items if i.get("feedback") == "resolved"]
        useless = [i for i in all_items if i.get("feedback") == "useless"]
        if resolved or useless:
            lines.append("## 用户反馈")
            lines.append(f"- 标记「已解决」：{len(resolved)} 条（可提炼为知识卡）")
            lines.append(f"- 标记「没用」：{len(useless)} 条（需重点跟进）")
            lines.append("")

        # 全量「没用」反馈（含 success 回答）：这是「答得很简陋 / 答非所问」
        # 的主要发现渠道 —— 状态是 success，但用户并不满意。
        if success_useless:
            lines.append("## 答非所问 / 太简陋（标记「没用」但状态为成功）")
            lines.append("这些回答没被拒答，但用户认为没用，"
                         "优先查卡内容是否太薄或召回错卡：")
            for item in success_useless[:_SAMPLE_LIMIT]:
                lines.append(f"- {item['question'][:60]}")
            lines.append("")

        # 高频未命中主题：优先语义聚类（同义问法归组 + 按频次排序），
        # 无 embedding 服务时回退到前缀粗聚类。
        top_themes = self._cluster_themes(all_items)
        if top_themes:
            lines.append("## 高频未命中主题（按被问次数排序）")
            for theme, count in top_themes:
                lines.append(f"- {theme}（{count} 次）")
            lines.append("")

        lines.append("> 本报告只做发现与归类；补卡请以后端实际行为为准，审核后再入库。")
        report = "\n".join(lines)

        logger.info(
            "洞察报告生成完成 | days={} | total={} | refusal={} | gap={} | low_relevance={}",
            days, total, refusal, gap, low_relevance,
        )
        return report

    # ── 疑似已有卡旁证 ──────────────────────────────────
    def _similar_hint(self, question: str, top_n: int = 1) -> str:
        """
        用全库卡片对该问题做关键词打分，给出「疑似已有卡」提示。

        未命中不等于库里没有：低相关/缺卡常常是问法没覆盖或检索没召回。
        用与正式检索同源的 CardScorer 打一遍分，分数够高就提示改老卡，
        避免人工把「已有卡」误当成「缺知识」重复补卡、稀释召回。

        Args:
            question: 用户问题
            top_n: 最多提示几张

        Returns:
            形如「〔疑似已有卡: order-task-create《怎么下单》〕」的片段；
            无卡目录、卡片加载失败或分数不够时返回空串
        """
        scorer = self._ensure_scorer()
        if scorer is None or not self._cards or not question:
            return ""

        try:
            ranked = scorer.rank(question, self._cards, top_k=top_n)
        except Exception as e:
            logger.debug("疑似卡打分失败 | error={}", str(e))
            return ""

        if not ranked:
            return ""

        # rank 已按阈值过滤，剩下的就是「关键词层面足以命中的卡」。
        # 未命中却能被打分命中 → 卡存在但问法/检索没接住。
        hints = []
        for _score, card in ranked:
            cid = str(card.get("card_id") or "").strip()
            title = str(card.get("title") or "").strip()[:20]
            if cid:
                hints.append(f"{cid}《{title}》")
        if not hints:
            return ""
        return f"（疑似已有卡，优先改卡：{'、'.join(hints)}）"

    def _ensure_scorer(self):
        """
        懒加载卡片与打分器；仅首次成功加载，失败后不再重试。

        Returns:
            CardScorer 或 None（无卡目录/依赖缺失/加载失败时）
        """
        if self._scorer_tried:
            return self._scorer
        self._scorer_tried = True

        if self.cards_dir is None:
            return None
        try:
            from src.rag.card_loader import load_cards

            if not self.cards_dir.is_dir():
                logger.debug("洞察卡目录不存在，跳过疑似卡旁证 | dir={}", self.cards_dir)
                return None
            cards = load_cards(self.cards_dir)
            if not cards:
                return None

            from src.rag.card_scoring import CardScorer

            # 打分配置缺失（config/retrieval.yaml 不在）时不阻断报告生成
            self._scorer = CardScorer.from_config().fit(cards)
            self._cards = cards
            return self._scorer
        except Exception as e:
            logger.warning("洞察疑似卡旁证初始化失败，已跳过 | error={}", str(e))
            return None

    # ── 主题聚类 ────────────────────────────────────────
    def _cluster_themes(self, items: list[dict], top_n: int = 5) -> list[tuple[str, int]]:
        """
        对未命中问题做语义聚类并按频次排序。

        有 embedding 服务时用向量相似度把同义问法归组；否则回退前缀粗聚类。
        返回的「主题」用该组中被问最多（首次出现）的原始问法代表，
        而不是生造的标签，便于人工直接定位。

        Args:
            items: 未命中记录列表
            top_n: 返回前 N 个主题

        Returns:
            [(代表问法, 次数)]，按次数降序，仅保留出现 >=2 次的
        """
        questions = [
            (i.get("question") or "").strip()
            for i in items
            if len((i.get("question") or "").strip()) >= 4
        ]
        if not questions:
            return []

        if self.embedding_service is None:
            return self._top_themes(items, top_n)

        clusters = self._semantic_clusters(questions)
        if clusters is None:
            # embedding 不可用/失败 → 回退前缀粗聚类
            return self._top_themes(items, top_n)

        # 簇的「被问次数」按原始问句频次累加：完全相同的问题去重后仍要计入，
        # 否则同一个问题被问 5 次也只算 1 条，会被 >=2 的门槛滤掉。
        themes = [(rep, count) for rep, count in clusters if count >= 2]
        themes.sort(key=lambda x: x[1], reverse=True)
        return themes[:top_n]

    def _semantic_clusters(self, questions: list[str]) -> list[tuple[str, int]] | None:
        """
        用 embedding 把问题聚成若干组。

        采用贪心聚类：按问题被问频次从高到低处理，每条并入第一个
        相似度超过阈值的已有簇，否则自成一簇。高频问题先成型，
        保证主题代表是「最常被问的那个说法」。

        Args:
            questions: 去重前的问题列表（含重复，频次本身是信号）

        Returns:
            [(代表问法, 该组被问次数)]；embedding 不可用时返回 None
        """
        unique = list(dict.fromkeys(questions))[:_CLUSTER_MAX_ITEMS]
        freq = Counter(questions)
        if len(unique) < 2:
            return [(q, freq[q]) for q in unique]

        # 高频优先成型
        ordered = sorted(unique, key=lambda q: freq[q], reverse=True)

        try:
            vectors = self._embed_sync(ordered)
        except Exception as e:
            logger.warning("洞察语义聚类失败，回退前缀聚类 | error={}", str(e))
            return None
        if not vectors or len(vectors) != len(ordered):
            return None

        # 归一化后点积即余弦相似度
        norms = [math.sqrt(sum(v * v for v in vec)) or 1.0 for vec in vectors]
        unit = [[x / n for x in vec] for vec, n in zip(vectors, norms)]

        # 簇中心累计向量 + 代表问法 + 累计被问次数
        centroids: list[list[float]] = []
        sizes: list[int] = []
        counts: list[int] = []
        reps: list[str] = []

        for idx, vec in enumerate(unit):
            best, best_sim = -1, -1.0
            for c, centroid in enumerate(centroids):
                sim = sum(a * b for a, b in zip(vec, centroid))
                if sim > best_sim:
                    best, best_sim = c, sim
            if best >= 0 and best_sim >= _CLUSTER_THRESHOLD:
                sizes[best] += 1
                counts[best] += freq[ordered[idx]]
                # 增量更新中心（简单滑动平均，足够做粗聚类）
                size = sizes[best]
                centroids[best] = [
                    (old * (size - 1) + new) / size
                    for old, new in zip(centroids[best], vec)
                ]
            else:
                centroids.append(list(vec))
                sizes.append(1)
                counts.append(freq[ordered[idx]])
                reps.append(ordered[idx])

        return list(zip(reps, counts))

    def _embed_sync(self, texts: list[str]) -> list[list[float]]:
        """
        同步获取向量（夜间任务无事件循环，可安全新建一次性循环）。

        若调用方已在事件循环内（如同步调度器），asyncio.run 会报错，
        由上层捕获后回退前缀聚类，不影响报告生成。

        Args:
            texts: 文本列表

        Returns:
            向量列表
        """
        import asyncio

        embedder = self.embedding_service
        if embedder is None:
            raise RuntimeError("embedding_service 未配置")
        return asyncio.run(embedder.embed_documents(texts))

    @staticmethod
    def _top_themes(items: list[dict], top_n: int = 5) -> list[tuple[str, int]]:
        """
        对未命中问题做粗略主题聚类（取问题前 6 字，同前缀视为同主题）。

        仅在无 embedding 服务时作为回退方案使用。

        Args:
            items: 未命中记录列表
            top_n: 返回前 N 个主题

        Returns:
            [(主题前缀, 次数)]，按次数降序
        """
        counter: Counter[str] = Counter()
        for item in items:
            text = (item.get("question") or "").strip()
            if len(text) < 4:
                continue
            # 取前 6 字做粗聚类：「怎么创建订单」与「怎么创建订单啊」归为一类
            counter[text[:6]] += 1
        # 只保留出现 2 次以上的，避免全是单条噪声
        repeated = [(k, v) for k, v in counter.most_common() if v >= 2]
        return repeated[:top_n]
