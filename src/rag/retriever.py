"""混合检索器模块

实现 Dense + Sparse 混合检索，使用 RRF 融合排序。
"""

import asyncio
import time
from typing import Any

from loguru import logger

from src.config import settings
from src.domain.enums import QuestionCategory
from src.domain.exceptions import RetrievalStageError
from src.domain.models import KnowledgeItem
from src.rag.embedding import EmbeddingService
from src.rag.thresholds import dense_confirm_threshold, is_glm_embedding
from src.rag.trace import RetrievalTrace
from src.rag.vectorstore import ChromaVectorStore
from src.shared.metrics import inc, observe

class HybridRetriever:
    """
    混合检索器

    结合 Dense（语义）和 Sparse（关键词）检索，使用 RRF 融合排序。

    Attributes:
        vectorstore: 向量存储
        embedding: Embedding 服务
        rrf_k: RRF 算法的 k 参数
    """

    def __init__(
        self,
        vectorstore: ChromaVectorStore | None = None,
        embedding: EmbeddingService | None = None,
        rrf_k: int = 60,
        provider_manager=None,
    ):
        """
        初始化混合检索器

        Args:
            vectorstore: 向量存储实例
            embedding: Embedding 服务实例
            rrf_k: RRF 算法的 k 参数（默认 60）
            provider_manager: LLM 供应商管理器。传入后可随运行时切换
                自动更换向量集合与 embedding；不传则使用固定实例。
        """
        self._fixed_vectorstore = vectorstore
        self._fixed_embedding = embedding or EmbeddingService()
        self.provider_manager = provider_manager
        # 单引用：始终只持有「当前集合」的 store，切换即替换，避免多版本
        # 集合的 store 在进程里越堆越多（旧 store 无引用后由 GC 释放；
        # 其磁盘集合文件不受影响，可回滚）。
        self._active_store: ChromaVectorStore | None = None
        self._active_store_name: str = ""
        self.rrf_k = rrf_k
        logger.info(
            "HybridRetriever 初始化 | rrf_k={} | provider_manager={}",
            rrf_k, type(provider_manager).__name__ if provider_manager else None,
        )

    @property
    def embedding(self) -> EmbeddingService:
        """当前生效的 Embedding 服务（随 provider 切换）"""
        if self.provider_manager is not None:
            return self.provider_manager.embedding
        return self._fixed_embedding

    @property
    def vectorstore(self) -> ChromaVectorStore:
        """
        当前生效的向量存储（blue-green 热切换安全）。

        有 provider_manager 时按其**当前集合名**取 store；集合名变化
        （版本切换）时换上新 store 并释放旧 store，进程内始终只保留一个，
        不会因频繁重建而堆积多个集合的 store。旧集合的磁盘文件不删，
        需要回滚时切回即可。
        """
        if self.provider_manager is None:
            if self._fixed_vectorstore is not None:
                return self._fixed_vectorstore
            from src.rag.store_provider import get_store_provider

            return get_store_provider().store()

        coll = self.provider_manager.collection
        if self._active_store is None or self._active_store_name != coll:
            # 集合名变了（或首次）：从唯一入口取 store。同一集合复用同一实例，
            # 不同集合可按 blue-green 在进程内切换；磁盘旧集合保留可回滚。
            if self._active_store is not None:
                logger.info(
                    "检索集合切换 | {} -> {}（旧集合磁盘保留）",
                    self._active_store_name, coll,
                )
            from src.rag.store_provider import get_store_provider

            self._active_store = get_store_provider().store(coll)
            self._active_store_name = coll
        return self._active_store

    def switch_collection(self, collection: str, provider: str | None = None) -> None:
        """
        热切换到指定集合（不重启、不空窗）。

        两步：
        1. 让 manager 把当前集合名改为 collection（内存生效）；
        2. 立即换上新 store 并释放旧 store（vectorstore 属性懒执行，
           但这里先主动触发一次，确保切换即时可见、旧 store 尽快释放）。

        旧集合的磁盘文件**不删除**——保留用于回滚；需要清理时由运维
        手动删除（看板/脚本可提供清理入口）。

        Args:
            collection: 目标集合名
            provider: 指定 provider，默认当前 embedding provider
        """
        if self.provider_manager is None:
            raise RuntimeError("无 provider_manager，无法热切换集合")
        self.provider_manager.set_active_collection(collection, provider=provider)
        # 触发 lazy swap（同时完成旧 store 释放）
        _ = self.vectorstore
        logger.info("检索器已热切换到集合 | collection={}", collection)

    def _get_reranker(self):
        """
        按后端名缓存精排器实例。

        ONNX 会话加载要读 561MB 模型，新建即重载；必须复用。
        后端配置变化（如灰度切换 rule↔onnx）时按名重建。

        Returns:
            满足 `Reranker` 契约的实例
        """
        from src.rag.rerank import create_reranker

        backend = (settings.RERANKER_BACKEND or "rule").strip().lower()
        cached = getattr(self, "_reranker_cache", None)
        if cached is not None and cached[0] == backend:
            return cached[1]
        inst = create_reranker(backend=backend, corpus_provider=self._load_corpus)
        self._reranker_cache = (backend, inst)
        return inst

    async def retrieve(
        self,
        query: str,
        top_k: int | None = None,
        threshold: float | None = None,
        category: QuestionCategory | None = None,
        filters: dict[str, Any] | None = None,
        trace: "RetrievalTrace | None" = None,
    ) -> list[KnowledgeItem]:
        """
        执行混合检索

        根据问题类型自动调整检索策略。

        Args:
            query: 查询文本
            top_k: 返回结果数量
            threshold: 相似度阈值
            category: 问题分类（用于自动调整策略）
            filters: 元数据过滤条件
            trace: 分阶段记录对象（可选）。传入后各阶段候选会写入该对象，
                用于诊断「正确的卡在哪一步被丢掉」，不影响检索结果

        Returns:
            按相关性排序的知识条目列表
        """
        _start = time.perf_counter()
        try:
            items = await self._retrieve_impl(
                query, top_k, threshold, category, filters, trace
            )
        except RetrievalStageError as e:
            observe("sdt_retrieval_seconds", time.perf_counter() - _start)
            inc("sdt_retrieval_total", {"outcome": "error"})
            inc("sdt_retrieval_stage_errors_total", {"stage": e.stage})
            raise
        except Exception:
            # _retrieve_impl 内部已兜底返回 []（仅限于未知异常）；检索阶段故障
            # （RetrievalStageError）也会走到这里，统一记 stage 错误指标后上抛。
            observe("sdt_retrieval_seconds", time.perf_counter() - _start)
            inc("sdt_retrieval_total", {"outcome": "error"})
            raise
        observe("sdt_retrieval_seconds", time.perf_counter() - _start)
        outcome = "empty" if not items else (
            "confirmed" if items[0].relevance_source in ("rule", "dense", "rerank") else "unconfirmed"
        )
        inc("sdt_retrieval_total", {"outcome": outcome})
        return items

    async def _retrieve_impl(
        self,
        query: str,
        top_k: int | None = None,
        threshold: float | None = None,
        category: QuestionCategory | None = None,
        filters: dict[str, Any] | None = None,
        trace: "RetrievalTrace | None" = None,
    ) -> list[KnowledgeItem]:
        """混合检索主体（原 retrieve 逻辑，埋点在外层包装）。"""
        # 根据问题类型调整参数
        if category:
            top_k = top_k or self._get_top_k_by_category(category)
            threshold = threshold if threshold is not None else self._get_threshold_by_category(category)
        else:
            top_k = top_k or settings.RAG_TOP_K
            if threshold is None:
                threshold = self._get_threshold_by_category(QuestionCategory.GENERAL)

        if trace is not None:
            trace.query = query
            trace.category = category.value if category else ""

        logger.debug(
            "开始混合检索 | query_len={} | top_k={} | threshold={} | category={}",
            len(query), top_k, threshold, category.value if category else None
        )

        try:
            # 执行 Dense 检索（取带分数的结果，阈值在余弦相似度量纲上判断）。
            # 多视角索引下一张卡有多个视图向量，要先按视图取足够宽再聚合，
            # 否则一张长卡的若干块会把窗口占满、别的卡进不来。取 top_k*5 且
            # 至少 40 个视图，聚合回卡片后再由后面的 pool_size 控制候选池。
            #
            # Dense 基础设施故障（embedding/向量库异常）会抛 RetrievalStageError。
            # 此时不立刻让整次检索失败：先跑 Sparse 通道兜底；有精确命中就继续
            # 作答（trace.degraded 标记，stage 错误指标已在 retrieve() 记），
            # 只有 Sparse 也救不回来，才把故障上抛给上层判 ERROR（而非 gap）。
            view_fetch = max(top_k * 5, 40)
            dense_error: RetrievalStageError | None = None
            try:
                dense_scored = await self._dense_retrieve(
                    query, view_fetch, threshold, filters
                )
            except RetrievalStageError as e:
                dense_error = e
                dense_scored = []
                if trace is not None:
                    trace.retrieval_degraded = True
            logger.debug(
                "Dense 检索完成 | views={} | degraded={}",
                len(dense_scored), dense_error is not None,
            )

            # 多视角索引：同一张卡有 qa/summary/detail 多个向量。这里按 card_id
            # 聚合——取该卡所有视图里的最高分，并记下该卡命中的 detail 块。
            # 聚合必须在 RRF/重排之前，否则一张长卡多块会占满候选池。
            dense_scored = self._aggregate_dense_by_card(dense_scored)
            logger.debug("Dense 按卡聚合完成 | cards={}", len(dense_scored))
            if trace is not None:
                trace.dense = [(it.id, float(sim)) for it, sim in dense_scored]

            # 执行 Sparse 检索（关键词字面量匹配）
            sparse_results = await self._sparse_retrieve(query, top_k * 2, filters)
            logger.debug("Sparse 检索完成 | found={}", len(sparse_results))
            if trace is not None:
                trace.sparse = [it.id for it in sparse_results]

            # Dense 相似度按 card_id 记账：后续候选可能从 Sparse 进入，
            # 更可能被规则重排换序，相关性判定需要的是「这张卡的语义分」，
            # 不是「它在哪一路排第几」。
            dense_sim_by_id = {item.id: float(sim) for item, sim in dense_scored}

            # RRF 只负责融合排序，不参与阈值判断
            dense_results = [item for item, _ in dense_scored]
            merged = self._rrf_merge(dense_results, sparse_results)
            if trace is not None:
                trace.rrf = [it.id for it, _ in merged]

            # ── 双路兜底 ──
            # Dense 全被阈值滤掉时不再直接判未命中：若 Sparse 命中的是
            # 「高区分度关键词」（精确报错串、英文标识、数字/型号等），说明
            # 语义模型不擅长但字面精确对上，允许进入重排交给规则打分裁决。
            # 纯泛词命中（如「订单」「问题」）区分度低，仍直接判未命中，
            # 避免把无关卡塞进候选。
            if not dense_results:
                exact_hits = self._count_exact_sparse_hits(query, sparse_results)
                if exact_hits == 0:
                    # Dense 通道故障且 Sparse 也无精确命中：这不是「知识库没
                    # 这条知识」，而是检索不可用。上抛故障，让上层判 ERROR，
                    # 避免被记成 gap 去补卡。
                    if dense_error is not None:
                        raise dense_error
                    logger.info(
                        "混合检索未命中 | dense=0 | sparse={} | reason=语义低且无精确关键词",
                        len(sparse_results),
                    )
                    return []
                logger.info(
                    "Dense 空但 Sparse 有精确命中，进入重排 | sparse={} | exact={}",
                    len(sparse_results), exact_hits,
                )
            # 重排需要比最终结果更大的候选池——若先按 top_k 截断，
            # 正确答案可能已被切掉，重排也救不回来。
            # 取 top_k*3（向上取整且至少 10 条）作为重排输入。
            pool_size = max(top_k * 3, 10)
            candidates = [item for item, _ in merged[:pool_size]]

            # ── 关键词规则重排（九条防误召回规则）──
            # RRF 只看相对排名，无法处理"泛化词误命中""跨域串味"等问题。
            # 这里用 card_scoring 对候选池重新打分，再截断到 top_k。
            items = self._rerank_with_rules(
                query, candidates, dense_scored, top_k, dense_sim_by_id=dense_sim_by_id
            )

            # ── 精排 shadow/on（可插拔 reranker）──
            # off（默认）：什么都不做，下面这段直接返回，行为与本模块引入前一致。
            # shadow：规则排序照常生效，reranker 只算分写入 trace 供对比，不改变结果。
            # on：reranker 结果替换规则排序（后续灰度阶段启用）。
            mode = (settings.RERANKER_MODE or "off").strip().lower()
            if mode in ("shadow", "on"):
                items = await self._apply_reranker(
                    query, items, candidates, dense_sim_by_id, top_k, mode, trace
                )

            # 规则只看 title/one_liner/anchors 的字面重合，口语换说法时会
            # 判 0，但语义召回（Dense 相似度）可能已经确认相关。这里把
            # 「语义已确认、规则未确认」的卡标记为 dense 来源，避免上层
            # 把召回正确的卡误判成「没资料」。
            # 精排 on 时，精排分达到确认阈值也视为相关（cross-encoder 直接看
            # 「问题-正文」对，是比字面/向量更强的判别信号）。
            confirm_threshold = self._dense_confirm_threshold()
            rerank_threshold = settings.RAG_RERANK_CONFIRM_THRESHOLD
            for item in items:
                if item.relevance > 0:
                    item.relevance_source = "rule"
                elif item.rerank_score >= rerank_threshold:
                    item.relevance_source = "rerank"
                elif item.dense_similarity >= confirm_threshold:
                    item.relevance_source = "dense"

            # 向量库往返只带回视图块文本（qa/summary/detail），不是卡片正文。
            # 按「正文一律从磁盘回填」的约定，用 card_id 从全库取原始卡重建
            # KnowledgeItem（content=正文），并把检索阶段算出的分数与命中的
            # detail 块搬回去。
            items = self._hydrate_from_corpus(items)

            # 过期卡不参与作答：expires_at 已过的知识不再命中，
            # 避免把过时口径当现行规则答给用户。
            items = self._drop_expired(items)

            if trace is not None:
                trace.rerank = [
                    (it.id, float(it.relevance), float(it.dense_similarity))
                    for it in items
                ]
                if items:
                    trace.relevance_source = items[0].relevance_source

            logger.info(
                "混合检索完成 | dense={} | sparse={} | merged={} | final={}",
                len(dense_results), len(sparse_results),
                len(merged), len(items)
            )

            return items

        except RetrievalStageError:
            # 检索基础设施故障：向上抛出，由 QAService 判 ERROR（而非 gap）。
            raise
        except Exception as e:
            logger.error("混合检索失败 | error={}", str(e))
            return []

    async def _apply_reranker(
        self,
        query: str,
        items: list[KnowledgeItem],
        candidates: list[KnowledgeItem],
        dense_sim_by_id: dict[str, float],
        top_k: int,
        mode: str,
        trace: "RetrievalTrace | None",
    ) -> list[KnowledgeItem]:
        """
        对规则重排结果叠加可插拔 reranker（shadow / on）。

        shadow：只计算、只记录，**返回原 items**，绝不改变排序。
        on：用 reranker 顺序替换规则顺序（relevance_source/dense_similarity 保留）。
        任何异常都回退到原 items，保证问答主链路不因精排失败而中断。

        Args:
            query: 检索词
            items: 规则重排后的候选（将作为基准）
            candidates: 融合后的候选池（reranker 输入，顺序无关）
            dense_sim_by_id: card_id → Dense 相似度
            top_k: 返回条数
            mode: shadow / on
            trace: 分阶段记录（可写 shadow 结果）

        Returns:
            生效的候选（shadow 下恒等于入参 items）
        """
        from src.rag.rerank import RerankCandidate

        try:
            # 精排器按后端名缓存：ONNX 模型 561MB，若每次请求都新建实例，
            # 每次都要重新加载会话，实测 p50 从 0.8s 涨到 1.7s（且逼近超时）。
            reranker = self._get_reranker()
            # shadow 只用于对比，复用规则输入即可；on 要真正改排序，
            # 必须把**完整候选池**交给精排——否则规则截断掉的卡精排看不见，
            # 等于让精排只能在规则认可的集合里调整（失去交叉编码器的意义）。
            source_pool = candidates if mode == "on" else items
            pool = source_pool[: max(settings.RERANKER_TOP_N, 1)]
            rerank_cands = [
                RerankCandidate(
                    card_id=it.id,
                    card={"title": it.title, "body": it.content, "one_liner": it.one_liner},
                    dense_similarity=dense_sim_by_id.get(it.id, 0.0),
                )
                for it in pool
            ]
            t0 = time.perf_counter()
            result = await asyncio.wait_for(
                reranker.rerank(query, rerank_cands, top_n=top_k),
                timeout=settings.RERANKER_TIMEOUT_MS / 1000,
            )
            elapsed = time.perf_counter() - t0
            observe("sdt_rerank_seconds", elapsed, {"mode": mode})
            inc("sdt_rerank_total", {"outcome": "fallback" if result.fallback else "ok"})

            if trace is not None:
                # shadow 结果单独记录，不覆盖规则 rerank 字段
                trace.rerank_shadow = [(cid, round(score, 4)) for cid, score in result.ranked]
                trace.rerank_shadow_backend = f"{result.backend}:{mode}"

            if mode == "shadow":
                return items

            # on：用完整候选池的 card_id → item 索引，让精排能把规则丢掉、
            # 但语义/精排认为相关的卡提回来（这是「精排替代规则」的核心价值）。
            by_id = {it.id: it for it in candidates}
            rerank_score_by_id = dict(result.ranked)
            ordered = [by_id[cid] for cid, _ in result.ranked if cid in by_id]
            seen = {it.id for it in ordered}
            ordered.extend(it for it in candidates if it.id not in seen)
            # 回写精排分与召回相似度：下游相关性确认/置信度要用。
            # dense 只在 map 里有值时才覆盖，避免把 sparse-only 卡的现有分清零。
            for it in ordered:
                it.rerank_score = float(rerank_score_by_id.get(it.id, 0.0))
                if it.id in dense_sim_by_id:
                    it.dense_similarity = float(dense_sim_by_id[it.id])
            # ── 规则确认卡保底 ──
            # cross-encoder 只看 title+body，卡片标题若不含用户的口语说法
            # （如「新建运单需要配置些什么」对 order-task-create），CE 会低估、
            # 被泛词噪声卡挤出 top_k——而规则靠 anchors 恰恰确认了它是对的。
            # 精排可以调整顺序，但不应把规则已确认的卡整个挤出候选窗口。
            # 做法：规则确认卡（relevance>0）不在前 top_k 时，替换掉窗口内
            # 分数最低、且未被规则确认的卡，保住覆盖面（Recall）。
            ordered = self._keep_confirmed_in_window(
                ordered, top_k, rerank_score_by_id,
            )
            return ordered[:top_k]

        except Exception as e:
            # 超时/模型缺失/后端异常：shadow 无所谓，on 也必须回退规则。
            inc("sdt_rerank_total", {"outcome": "error"})
            # 永久性失败（模型缺失/损坏）只告警一次，避免每请求刷屏；
            # 瞬时失败（超时/推理异常）每次都记，便于发现偶发退化。
            from src.rag.rerank.base import RerankerUnavailable

            if isinstance(e, RerankerUnavailable):
                if not getattr(self, "_rerank_unavailable_warned", False):
                    self._rerank_unavailable_warned = True
                    logger.warning(
                        "精排不可用（永久性），后续请求静默回退规则 | mode={} | error={} | "
                        "修复模型或设 RERANKER_MODE=off 后重启",
                        mode, str(e) or e.__class__.__name__,
                    )
                else:
                    logger.debug("精排不可用，回退规则 | error={}", str(e))
            else:
                logger.warning(
                    "精排未生效，保留规则排序 | mode={} | error={} | detail={}",
                    mode, str(e) or e.__class__.__name__, repr(e),
                )
            return items

    @staticmethod
    def _keep_confirmed_in_window(
        ordered: list[KnowledgeItem],
        top_k: int,
        rerank_score_by_id: dict[str, float],
    ) -> list[KnowledgeItem]:
        """
        精排后保证「规则确认卡」不被挤出前 top_k。

        cross-encoder 只看 title+body，卡片标题不含用户口语说法时会被低估；
        而规则通过 anchors 确认过它相关。精排可以调整顺序，但不该把规则
        已确认的卡整个挤出候选窗口。这里把窗口外、分数最低、且未被规则
        确认的卡让位给确认卡（全部确认卡已在窗口内时原样返回）。

        Args:
            ordered: 精排后的完整候选（升序为 CE 分）
            top_k: 返回窗口大小
            rerank_score_by_id: card_id → 精排分（用于挑最低分的让位卡）

        Returns:
            调整后的候选（前 top_k 保证包含所有规则确认卡，若数量不超过 top_k）
        """
        if top_k <= 0 or not ordered:
            return ordered

        def _score(it: KnowledgeItem) -> float:
            return rerank_score_by_id.get(it.id, it.rerank_score)

        window = ordered[:top_k]
        tail = list(ordered[top_k:])
        # 窗口外、被规则确认的卡，按精排分从高到低拉回
        outside_confirmed = sorted(
            (it for it in tail if it.relevance > 0), key=_score, reverse=True,
        )
        if not outside_confirmed:
            return ordered

        for cand in outside_confirmed:
            # 让位：窗口内未被规则确认、精排分最低者
            victims = [it for it in window if it.relevance <= 0]
            if not victims:
                break
            victim = min(victims, key=_score)
            window.remove(victim)
            window.append(cand)

        # 窗口按精排分重排；尾部保持原相对顺序
        window.sort(key=_score, reverse=True)
        in_window = {it.id for it in window}
        tail = [it for it in tail if it.id not in in_window]
        return window + tail

    def _rerank_with_rules(
        self,
        query: str,
        items: list[KnowledgeItem],
        dense_scored: list[tuple[KnowledgeItem, float]],
        top_k: int,
        dense_sim_by_id: dict[str, float] | None = None,
    ) -> list[KnowledgeItem]:
        """
        用九条关键词规则对候选集重排。

        只重排已有候选，不改变候选集；若规则打分全部低于阈值，
        回退到原向量排序，避免规则配置缺失时把结果清空。

        Args:
            query: 查询文本
            items: 向量/关键词召回后的候选
            dense_scored: 带相似度分数的候选（用于回退）
            top_k: 返回条数
            dense_sim_by_id: card_id → Dense 相似度（回填到候选上）

        Returns:
            重排后的知识条目
        """
        try:
            from src.rag.card_scoring import card_to_dict

            scorer = self._get_scorer()
            corpus = self._load_corpus()

            # 重排优先用全库原始卡片：向量库往返会丢失 one_liner 等字段，
            # 导致分数失真。按 card_id 从全库取原始 dict。
            if corpus:
                by_cid = {c["card_id"]: c for c in corpus}
                card_dicts = []
                item_by_cid = {}
                for it in items:
                    cid = it.id
                    item_by_cid[cid] = it
                    card_dicts.append(by_cid.get(cid) or card_to_dict(it))
            else:
                card_dicts = [card_to_dict(it) for it in items]
                item_by_cid = {card_to_dict(it)["card_id"]: it for it in items}

            scorer.fit(corpus if corpus else card_dicts)

            ranked = scorer.rank(query, card_dicts, top_k=len(card_dicts))
            if not ranked:
                # 规则分全部低于阈值：可能是配置缺失或新业务未接入，
                # 此时信任向量召回，不做干预。但由于不是规则确认的相关卡，
                # 首卡相关性标记为 0，交给上层据此判定是否算成功。
                logger.warning(
                    "规则重排无命中，回退向量排序 | candidates={}",
                    len(items),
                )
                fallback = items[:top_k]
                self._mark_relevance(fallback, 0.0)
                self._fill_dense_similarity(fallback, dense_sim_by_id or {})
                return fallback

            # 按重排后的 card_id 顺序还原 KnowledgeItem
            reranked = [item_by_cid[d["card_id"]] for _, d in ranked
                        if d["card_id"] in item_by_cid]

            # 重排结果之后，补齐规则未覆盖的候选（保持原有相对顺序）
            seen = {it.id for it in reranked}
            for it in items:
                if it.id not in seen:
                    reranked.append(it)

            # 写入相关性：规则已按分降序且过了阈值，首卡取实际规则分，
            # 其余候选分递减标记（不参与成功判定，仅首卡有意义）。
            score_by_cid = {d["card_id"]: s for s, d in ranked}
            for it in reranked:
                it.relevance = float(score_by_cid.get(it.id, 0.0))

            # 回填 Dense 相似度：重排换了顺序、也可能把 Sparse 进来的
            # 候选顶上来，相关性判定必须按卡自己的语义分判断。
            self._fill_dense_similarity(reranked, dense_sim_by_id or {})

            # ── 重排压制保护 ──
            # 规则只看字面重合，当它把「向量第 1」压到很靠后、而向量第 1
            # 语义上明显更相关时，属于规则误伤（实测：「顺店通 这个标签怎么用」
            # 向量第 1 的正确卡被规则压到第 4）。此时把向量首位提回第 1，
            # 其余保持规则序，既不推翻规则的整体判断，也不丢最可靠的语义信号。
            reranked = self._protect_top_dense_hit(
                reranked, dense_scored, dense_sim_by_id or {}
            )

            logger.debug(
                "规则重排完成 | before={} | after={} | top_score={:.2f}",
                items[0].title[:20] if items else "",
                reranked[0].title[:20] if reranked else "",
                reranked[0].relevance if reranked else 0.0,
            )
            return reranked[:top_k]

        except Exception as e:
            # 重排是增强能力，失败不应影响主检索链路
            logger.warning("规则重排失败，回退向量排序 | error={}", str(e))
            fallback = items[:top_k]
            self._mark_relevance(fallback, 0.0)
            self._fill_dense_similarity(fallback, dense_sim_by_id or {})
            return fallback

    @staticmethod
    def _aggregate_dense_by_card(
        scored: list[tuple[KnowledgeItem, float]],
    ) -> list[tuple[KnowledgeItem, float]]:
        """多视角按卡聚合（实现见 src.rag.fusion.aggregate_dense_by_card）。"""
        from src.rag.fusion import aggregate_dense_by_card

        return aggregate_dense_by_card(scored)

    @staticmethod
    def _fill_dense_similarity(
        items: list[KnowledgeItem],
        dense_sim_by_id: dict[str, float],
    ) -> None:
        """把 Dense 相似度回填到候选上（Sparse-only 候选保持 0）。"""
        for it in items:
            it.dense_similarity = float(dense_sim_by_id.get(it.id, 0.0))

    def _hydrate_from_corpus(
        self,
        items: list[KnowledgeItem],
    ) -> list[KnowledgeItem]:
        """
        用磁盘原始卡重建候选，保留检索阶段计算的分数与命中块。

        多视角索引下，向量库只存视图块文本（问法/结论/正文块），
        document 不是卡片正文。要把整张卡交给生成层，必须按 card_id
        从磁盘取回原始卡，重建 content=正文、title、one_liner 等。

        重建会覆盖掉视图对象上的：dense_similarity / relevance /
        relevance_source / detail_hits —— 这几个在重建后逐字段搬回。
        detail_hits 是从视图块里已经取出来的命中文本，与重建无关。

        Args:
            items: 检索/重排后的候选（可能仍是视图对象）

        Returns:
            重建后的候选（content 为正文）；磁盘缺卡时保留原对象
        """
        corpus = self._load_corpus()
        if not corpus:
            return items
        by_cid = {c["card_id"]: c for c in corpus}

        from src.rag.card_loader import to_knowledge_item

        hydrated: list[KnowledgeItem] = []
        for it in items:
            raw = by_cid.get(it.id)
            if not raw:
                hydrated.append(it)
                continue
            try:
                new = to_knowledge_item(raw)
            except Exception:
                hydrated.append(it)
                continue
            # 搬回检索阶段的结果
            new.dense_similarity = it.dense_similarity
            new.relevance = it.relevance
            new.relevance_source = it.relevance_source
            new.rerank_score = it.rerank_score
            new.detail_hits = list(it.detail_hits) if it.detail_hits else []
            # 若检索阶段命中了 detail 块但 detail_hits 为空（如 sparse-only），
            # 用视图对象 content（视图文本）兜底没有意义，保持空即可。
            hydrated.append(new)

        return hydrated

    def _drop_expired(self, items: list[KnowledgeItem]) -> list[KnowledgeItem]:
        """
        过滤掉已过期的知识卡。

        卡片 expires_at（YYYY-MM-DD）声明知识有效期；过期卡的规则可能已
        变更，继续作答会输出过时口径。今日及之前有效，早于今天视为过期。
        从每个条目的 source_file/原始卡取 expires_at——向量库 metadata 带
        了该字段，但磁盘回填后以原始卡为准。

        Args:
            items: 已回填的候选

        Returns:
            过滤后的候选（过期卡被剔除）
        """
        if not items:
            return items
        corpus = self._load_corpus() or []
        expires_by_cid = {
            c.get("card_id"): str(c.get("expires_at") or "") for c in corpus
        }
        if not any(expires_by_cid.values()):
            return items

        from datetime import date

        today = date.today().isoformat()
        kept: list[KnowledgeItem] = []
        for it in items:
            exp = expires_by_cid.get(it.id, "")
            if exp and exp < today:
                logger.info("过期卡已剔除 | card={} | expires_at={}", it.id, exp)
                continue
            kept.append(it)
        return kept

    def expand_related(
        self,
        items: list[KnowledgeItem],
        limit: int = 2,
    ) -> list[KnowledgeItem]:
        """
        按 related 字段做一跳关联扩展。

        一卡一意图的拆分策略下，跨卡问题（「审批通过后多久发出」需要流程卡
        之外的状态卡）靠「碰巧同进 top_k」不可靠。这里只在首卡已确认相关时，
        补它的关联卡，且总补充数受限，避免把无关 related 全塞进上下文。

        Args:
            items: 当前候选（首卡为已确认相关的主卡）
            limit: 最多补充的关联卡数量

        Returns:
            主候选 + 关联补充（补充卡排在已有候选之后，去重）
        """
        if not items or limit <= 0:
            return items

        head = items[0]
        if head.relevance <= 0 and head.dense_similarity < self._dense_confirm_threshold():
            # 首卡本身未被确认，扩展只会放大误差
            return items

        # 向量库往返会丢 related/detail（它们不进 metadata），从磁盘全库取。
        corpus = self._load_corpus()
        if not corpus:
            return items
        by_cid = {c["card_id"]: c for c in corpus}

        head_raw = by_cid.get(head.id) or {}
        related_ids = list(head_raw.get("related") or head.related or [])
        if not related_ids:
            return items

        seen = {it.id for it in items}
        added: list[KnowledgeItem] = []
        for cid in related_ids:
            if len(added) >= limit:
                break
            if cid in seen or cid not in by_cid:
                continue
            from src.rag.card_loader import to_knowledge_item

            try:
                extra = to_knowledge_item(by_cid[cid])
            except Exception:
                continue
            # 关联卡只作补充，不给规则分（不参与首卡判定）
            extra.relevance = 0.0
            extra.relevance_source = "related"
            added.append(extra)
            seen.add(cid)

        if added:
            # 关联补充同样要剔除过期卡，避免补进过时内容
            added = self._drop_expired(added)
        if added:
            logger.info(
                "关联扩展 | 主卡={} | 补充={}",
                head.id, [it.id for it in added],
            )
        return items + added

    @staticmethod
    def _protect_top_dense_hit(
        reranked: list[KnowledgeItem],
        dense_scored: list[tuple[KnowledgeItem, float]],
        dense_sim_by_id: dict[str, float],
    ) -> list[KnowledgeItem]:
        """向量首位保护（实现见 src.rag.fusion.protect_top_dense_hit）。"""
        from src.rag.fusion import protect_top_dense_hit

        return protect_top_dense_hit(reranked, dense_scored, dense_sim_by_id)

    @staticmethod
    def _mark_relevance(items: list[KnowledgeItem], value: float) -> None:
        """把一批候选的相关性统一置为指定值（无规则确认时用 0）。"""
        for it in items:
            it.relevance = value

    def _get_scorer(self):
        """惰性初始化打分器（配置缺失时抛错会被上层捕获）"""
        if not hasattr(self, "_scorer") or self._scorer is None:
            from src.rag.card_scoring import CardScorer

            self._scorer = CardScorer.from_config()
        return self._scorer

    def _corpus_signature(self, cards_dir) -> tuple:
        """
        计算卡片目录的「变更签名」，用于判断是否需要重新加载。

        只取目录 mtime 不够：修改已有 .yaml 的内容不会改变目录 mtime
        （仅增删文件才变），会导致改卡后缓存不刷新。这里取所有 yaml
        文件 mtime 的最大值 + 文件数作为签名——改内容、增删文件都能感知。

        Args:
            cards_dir: 卡片根目录

        Returns:
            (count, max_mtime)；目录不可用时返回 (0, 0.0)
        """
        if not cards_dir.is_dir():
            return (0, 0.0)
        count = 0
        max_mtime = 0.0
        try:
            for p in cards_dir.rglob("*.yaml"):
                try:
                    st = p.stat()
                except OSError:
                    continue
                count += 1
                if st.st_mtime > max_mtime:
                    max_mtime = st.st_mtime
        except OSError:
            pass
        return (count, max_mtime)

    def _load_corpus(self) -> list[dict]:
        """
        加载全库卡片用于 IDF 计算与磁盘回填。

        IDF 是全局统计量，必须基于全库而非候选子集，否则排序不稳定。
        结果缓存在实例上避免每轮重读；以「yaml 文件数 + 最大 mtime」为签名，
        改卡内容或增删文件后自动重新加载，无需重启进程。

        Returns:
            全库卡片 dict 列表；加载失败时返回空列表
        """
        from pathlib import Path

        cards_dir = Path("data/cards")
        signature = self._corpus_signature(cards_dir)

        if (
            getattr(self, "_corpus", None) is not None
            and getattr(self, "_corpus_sig", None) == signature
        ):
            return self._corpus

        import yaml

        from src.rag.card_scoring import card_to_dict

        self._corpus: list[dict] = []
        if not cards_dir.is_dir():
            logger.debug("全库目录不存在，IDF 退回候选池 | dir={}", cards_dir)
            self._corpus_sig = signature
            return self._corpus

        for p in cards_dir.rglob("*.yaml"):
            try:
                d = yaml.safe_load(p.read_text(encoding="utf-8"))
            except yaml.YAMLError:
                continue
            if isinstance(d, dict) and d.get("card_id"):
                self._corpus.append(card_to_dict(d))

        self._corpus_sig = signature
        logger.debug("全库加载完成 | cards={}", len(self._corpus))
        return self._corpus

    async def _dense_retrieve(
        self,
        query: str,
        top_k: int,
        threshold: float,
        filters: dict[str, Any] | None,
    ) -> list[tuple[KnowledgeItem, float]]:
        """
        执行 Dense（语义）检索

        Args:
            query: 查询文本
            top_k: 返回数量
            threshold: 余弦相似度阈值（0-1，直接在此量纲上过滤）
            filters: 过滤条件

        Returns:
            (知识条目, 余弦相似度) 列表
        """
        try:
            # 向量化查询
            query_embedding = await self.embedding.embed_query(query)

            # 向量检索（带相似度分数）
            results = await self.vectorstore.search_scored(
                query=query_embedding,
                top_k=top_k,
                threshold=threshold,
                filters=filters,
            )

            return results
        except Exception as e:
            # 基础设施故障（embedding 服务/向量库异常）不能当成「没检索到」：
            # 否则上层会把它记成 gap（真缺知识），运维看到「缺知识变多」，
            # 实际是服务故障，补卡方向也会错。这里抛专用异常，由上层返回
            # ERROR 状态并计 stage 错误指标。
            logger.error("Dense 检索失败 | error={}", str(e))
            raise RetrievalStageError("dense", e) from e

    async def _sparse_retrieve(
        self,
        query: str,
        top_k: int,
        filters: dict[str, Any] | None,
    ) -> list[KnowledgeItem]:
        """
        执行 Sparse（关键词）检索

        从查询中提取中文 n-gram 关键词，通过 ChromaDB 的文档内字面匹配召回。
        该路径不依赖 embedding，与 Dense 检索形成互补。

        Args:
            query: 查询文本
            top_k: 返回数量
            filters: 过滤条件

        Returns:
            知识条目列表
        """
        try:
            keywords = self._extract_keywords(query)
            if not keywords:
                return []

            results = await self.vectorstore.search_by_keywords(
                keywords=keywords,
                top_k=top_k,
                filters=filters,
            )
            return results
        except RetrievalStageError:
            raise
        except Exception as e:
            # Sparse 是补充通道，失败可容忍（Dense 仍在），但记 stage 错误，
            # 便于发现「Sparse 通道整体被某种异常打穿」。这里仍返回空，
            # 不升级为整体故障——避免 Sparse 单点问题让问答直接报错。
            logger.error("Sparse 检索失败 | error={}", str(e))
            inc("sdt_retrieval_stage_errors_total", {"stage": "sparse"})
            return []

    @staticmethod
    def _extract_keywords(query: str) -> list[str]:
        """提取字面匹配关键词（实现见 src.rag.keywords.extract_keywords）。"""
        from src.rag.keywords import extract_keywords

        return extract_keywords(query)

    @staticmethod
    def _fold_contained(keywords: list[str]) -> list[str]:
        """折叠包含关系的碎片（实现见 src.rag.keywords.fold_contained）。"""
        from src.rag.keywords import fold_contained

        return fold_contained(keywords)

    @staticmethod
    def _is_meaningful_keyword(token: str) -> bool:
        """过滤无区分度的关键词（实现见 src.rag.keywords.is_meaningful_keyword）。"""
        from src.rag.keywords import is_meaningful_keyword

        return is_meaningful_keyword(token)

    @staticmethod
    def _count_exact_sparse_hits(
        query: str,
        sparse_results: list[KnowledgeItem],
    ) -> int:
        """统计高区分度关键词命中数（实现见 src.rag.keywords.count_exact_sparse_hits）。"""
        from src.rag.keywords import count_exact_sparse_hits

        return count_exact_sparse_hits(query, sparse_results)

    def _rrf_merge(
        self,
        *result_lists: list[KnowledgeItem],
    ) -> list[tuple[KnowledgeItem, float]]:
        """RRF 融合排序（实现见 src.rag.fusion.rrf_merge）。"""
        from src.rag.fusion import rrf_merge

        return rrf_merge(self.rrf_k, *result_lists)

    def _get_top_k_by_category(self, category: QuestionCategory) -> int:
        """根据问题类型获取 top_k"""
        if category == QuestionCategory.OPERATION_GUIDE:
            return 5  # 标准操作类需要更精确的结果
        elif category == QuestionCategory.PROCESS_INQUIRY:
            return 6
        elif category == QuestionCategory.ANOMALY_TROUBLESHOOT:
            return 8  # 异常排查需要更多上下文
        else:
            return 5

    def _get_threshold_by_category(self, category: QuestionCategory) -> float:
        """
        根据问题类型获取余弦相似度阈值。

        两个 provider 的 embedding 分布不同，阈值必须分别取：
        GLM embedding-3 整体相似度更高，沿用 bge-m3 的阈值会误召回。

        Args:
            category: 问题分类

        Returns:
            当前 provider 下该分类的阈值
        """
        glm = self._using_glm()

        if category == QuestionCategory.OPERATION_GUIDE:
            return (
                settings.RAG_THRESHOLD_GLM_STANDARD if glm
                else settings.RAG_THRESHOLD_STANDARD
            )
        elif category == QuestionCategory.PROCESS_INQUIRY:
            return (
                settings.RAG_THRESHOLD_GLM_PROCESS if glm
                else settings.RAG_THRESHOLD_PROCESS
            )
        elif category == QuestionCategory.ANOMALY_TROUBLESHOOT:
            return (
                settings.RAG_THRESHOLD_GLM_FLEXIBLE if glm
                else settings.RAG_THRESHOLD_FLEXIBLE
            )
        return (
            settings.RAG_THRESHOLD_GLM_GENERAL if glm
            else settings.RAG_THRESHOLD_GENERAL
        )

    def _using_glm(self) -> bool:
        """
        当前检索是否走 GLM embedding。

        委托 `src.rag.thresholds` 单点实现，避免与 QAService 重复判定。

        Returns:
            True 表示当前 embedding provider 为 glm
        """
        return is_glm_embedding(self.provider_manager)

    def _dense_confirm_threshold(self) -> float:
        """
        语义确认阈值：Dense 相似度达到该值即认为召回了相关卡。

        委托 `src.rag.thresholds` 单点实现，避免与 QAService 重复。

        Returns:
            当前 provider 下用于「语义确认」的余弦相似度阈值
        """
        return dense_confirm_threshold(self.provider_manager)


class SimpleRetriever:
    """
    简单检索器

    仅使用 Dense 检索，适用于快速原型开发。
    """

    def __init__(
        self,
        vectorstore: ChromaVectorStore | None = None,
        embedding: EmbeddingService | None = None,
    ):
        """
        初始化简单检索器

        Args:
            vectorstore: 向量存储实例
            embedding: Embedding 服务实例
        """
        self.vectorstore = vectorstore or ChromaVectorStore()
        self.embedding = embedding or EmbeddingService()

    async def retrieve(
        self,
        query: str,
        top_k: int = 5,
        threshold: float | None = None,
        filters: dict[str, Any] | None = None,
    ) -> list[KnowledgeItem]:
        """
        执行检索

        Args:
            query: 查询文本
            top_k: 返回数量
            threshold: 余弦相似度阈值，默认使用配置的通用阈值
            filters: 过滤条件

        Returns:
            知识条目列表
        """
        if threshold is None:
            threshold = settings.RAG_THRESHOLD_GENERAL

        try:
            query_embedding = await self.embedding.embed_query(query)
            results = await self.vectorstore.search(
                query=query_embedding,
                top_k=top_k,
                threshold=threshold,
                filters=filters,
            )
            return results
        except Exception as e:
            logger.error("检索失败 | error={}", str(e))
            return []
