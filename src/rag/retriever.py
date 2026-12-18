"""混合检索器模块

实现 Dense + Sparse 混合检索，使用 RRF 融合排序。
"""

import asyncio
import os
import stat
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
        # 全库语料签名缓存：一次检索会多次取全库，签名扫描只在 TTL 到期时做。
        self._corpus: list[dict] | None = None
        self._corpus_sig: tuple | None = None
        self._corpus_sig_at: float = 0.0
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
                # 指针被其它进程（build_index.py / 面板重建）改掉时会走到这里。
                # 新集合由外部进程写入，本进程 Chroma 内存视图里没有它的
                # segment，直接查会报「hnsw segment reader: Nothing found on
                # disk」。因此真实切换前先丢弃客户端缓存，从磁盘重加载。
                try:
                    from src.rag.store_provider import get_store_provider

                    get_store_provider().refresh()
                except Exception as e:
                    logger.warning(
                        "自动切换集���前刷新向量库客户端失败（继续切换） | error={}", str(e),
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
        # 目标集合通常是另一进程（build_index.py）刚建的，本进程的 Chroma
        # System 内存视图里没有它的 segment，直接查会报
        # 「Error creating hnsw segment reader: Nothing found on disk」。
        # 先丢弃客户端缓存，下面取 vectorstore 时即从磁盘重新加载元数据。
        try:
            from src.rag.store_provider import get_store_provider

            get_store_provider().refresh()
        except Exception as e:
            logger.warning("切换集合前刷新向量库客户端失败（继续切换） | error={}", str(e))
        # 清掉已缓存的 store，强制下一行按新集合名重建
        self._active_store = None
        self._active_store_name = ""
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
            # 否则一张长卡的若干块会把窗口占满、别的卡进不来。取
            # top_k*RAG_VIEW_FETCH_MULT 且至少 RAG_VIEW_FETCH_MIN 个视图，
            # 聚合回卡片后再由后面的 pool_size 控制候选池。
            #
            # Dense 基础设施故障（embedding/向量库异常）会抛 RetrievalStageError。
            # 此时不立刻让整次检索失败：先跑 Sparse 通道兜底；有精确命中就继续
            # 作答（trace.degraded 标记，stage 错误指标已在 retrieve() 记），
            # 只有 Sparse 也救不回来，才把故障上抛给上层判 ERROR（而非 gap）。
            view_fetch = max(
                top_k * settings.RAG_VIEW_FETCH_MULT, settings.RAG_VIEW_FETCH_MIN
            )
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
            # 取 top_k*RAG_POOL_SIZE_MULT 且至少 RAG_POOL_SIZE_MIN 条作为重排输入。
            pool_size = max(
                top_k * settings.RAG_POOL_SIZE_MULT, settings.RAG_POOL_SIZE_MIN
            )
            candidates = [item for item, _ in merged[:pool_size]]
            rrf_by_id = {item.id: float(score) for item, score in merged}

            # ── 统一排序 ──
            # 规则分 / dense 分 / 精排分 / RRF 分归一成特征后加权求和，取代
            # 原「规则重排 → 向量首位提回 → 精排 → 确认卡保底」四段手写分支。
            items = await self._rank_candidates(
                query, candidates, dense_sim_by_id, rrf_by_id, top_k
            )

            # 规则只看 title/one_liner/anchors 的字面重合，口语换说法时会
            # 判 0，但语义召回（Dense 相似度）可能已经确认相关。这里把
            # 「语义已确认、规则未确认」的卡标记为 dense 来源，避免上层
            # 把召回正确的卡误判成「没资料」。
            # 精排分达到确认阈值也视为相关（cross-encoder 直接看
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

            # ── P2-1 原始文档 chunk 兜底（默认关）──
            # 卡片检索首卡低相关/未命中时，去独立 chunk 集合二次检索，
            # 作为辅助上下文追加在卡片之后（不抢卡片 Top-1）。仅开关打开
            # 且卡片结果为空或首卡未确认时触发。
            if settings.RAG_DOC_CHUNK_FALLBACK:
                try:
                    items = await self._append_doc_chunk_fallback(
                        query, items, top_k, threshold, trace
                    )
                except Exception as e:  # noqa: BLE001 —— 兜底失败不影响主链路
                    logger.warning("文档 chunk 兜底失败，忽略 | error={}", str(e))

            return items

        except RetrievalStageError:
            # 检索基础设施故障：向上抛出，由 QAService 判 ERROR（而非 gap）。
            raise
        except Exception as e:
            # 未包装的检索异常（如排序/回填阶段自身抛错）同样不是「缺知识」：
            # 若静默返回 []，上层会记 gap，运维会朝补卡方向排查。此处向上抛出；
            # 若是检索阶段故障由外层检索指标包装，知识库（卡片目录）缺失这类
            # 数据/配置故障也按 ERROR 处理而非「没资料」。
            logger.error("混合检索失败（判检索故障） | error={}", str(e))
            raise RetrievalStageError("retrieve", e) from e

    async def _append_doc_chunk_fallback(
        self,
        query: str,
        items: list[KnowledgeItem],
        top_k: int,
        threshold: float | None,
        trace: "RetrievalTrace | None",
    ) -> list[KnowledgeItem]:
        """
        P2-1 原始文档 chunk 兜底：卡片未确认时二次检索独立文档 chunk 集合。

        只在「卡片结果为空」或「首卡未确认相关」时触发；找到的 chunk 追加在
        卡片之后，relevance_source 标 "doc_chunk"（不算卡片命中，不改变
        卡片 Top-1，也不触发 related 扩展）。来源标注在 page_name 与
        source_file 上，回答中可注出章节。

        Args:
            query: 检索词
            items: 卡片检索结果
            top_k: 返回条数
            threshold: 向量阈值
            trace: 分阶段记录（可选）

        Returns:
            原 items + chunk 兜底条目
        """
        if items and items[0].relevance_source in ("rule", "dense", "rerank"):
            return items
        chunks = await self._search_doc_chunks(query, threshold)
        if not chunks:
            return items
        merged = list(items) + chunks
        if trace is not None:
            trace.chunk_fallback = [[c.id, round(c.dense_similarity, 4)] for c in chunks]
        logger.info(
            "文档 chunk 兜底命中 | chunks={} | cards={}",
            [c.id for c in chunks], len(items),
        )
        return merged[: max(top_k, 1) + len(chunks)]

    async def _search_doc_chunks(
        self,
        query: str,
        threshold: float | None,
    ) -> list[KnowledgeItem]:
        """在独立文档 chunk 集合中做向量检索，返回 KnowledgeItem 列表。"""
        from src.rag.doc_chunk_provider import get_doc_chunk_store

        provider = "local"
        if self.provider_manager is not None:
            provider = getattr(self.provider_manager, "embedding_provider", None) or "local"
        store = get_doc_chunk_store(provider)
        if store is None:
            return []
        th = (
            float(threshold)
            if threshold is not None
            else float(settings.RAG_DOC_CHUNK_THRESHOLD)
        )
        try:
            query_emb = await self.embedding.embed_query(query)
            scored = await store.search_scored(
                query_emb,
                top_k=max(int(settings.RAG_DOC_CHUNK_TOP_K), 1),
                threshold=th,
            )
        except Exception as e:  # noqa: BLE001 —— 兜底检索失败不影响主链路
            logger.warning("文档 chunk 检索失败 | error={}", str(e))
            return []
        out: list[KnowledgeItem] = []
        for item, sim in scored:
            item.dense_similarity = float(sim)
            item.relevance_source = "doc_chunk"
            out.append(item)
        return out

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
            except Exception as e:
                # 单张关联卡转换失败不阻塞主卡作答，但必须留痕：否则
                # 「related 填了却总补不进来」只能靠人工翻卡排查。
                logger.warning(
                    "关联卡转换失败已跳过 | card={} | error={}", cid, str(e)
                )
                inc("sdt_retrieval_stage_errors_total", {"stage": "related"})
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

    def _mark_relevance(self, items: list[KnowledgeItem], value: float) -> None:
        """把一批候选的相关性统一置为指定值（无规则确认时用 0）。"""
        for it in items:
            it.relevance = value

    async def _rank_candidates(
        self,
        query: str,
        candidates: list[KnowledgeItem],
        dense_sim_by_id: dict[str, float],
        rrf_by_id: dict[str, float],
        top_k: int,
    ) -> list[KnowledgeItem]:
        """
        统一排序：把规则分 / dense 分 / 精排分 / RRF 分归一后加权求和。

        取代原「规则重排 → 向量首位提回 → ONNX 精排 → 规则确认卡保底」
        四段手写分支（问题清单 #11）：四个信号作为特征进入同一个打分函数，
        「规则压掉高 dense 卡」「CE 挤掉规则确认卡」不再靠特例修补，而是由
        权重自然表达。

        写入候选的字段保持与旧链路一致，供上层复用：
        - `relevance` 仍是**原始规则分**（`relevance_source`/置信度按它判定）
        - `dense_similarity` 回填 Dense 相似度
        - `rerank_score` 写精排分（无精排时为 0）

        Args:
            query: 检索词
            candidates: RRF 融合后的候选池
            dense_sim_by_id: card_id → Dense 相似度
            rrf_by_id: card_id → RRF 分
            top_k: 返回条数

        Returns:
            按统一总分降序的候选（异常时回退 RRF 顺序，保证主链路不断）
        """
        from src.rag.ranking import RankFeatures, fuse_scores, load_ranking_config

        try:
            config = load_ranking_config(self._retrieval_config().ranking)

            card_dicts = self._scoring_dicts(candidates)
            rule_by_id = self._rule_scores(query, card_dicts)

            if config.mode == "legacy":
                # 应急回退：按规则分排序（无规则命中则保持 RRF 顺序）。
                # 先判 mode 再算 CE——否则回退路径仍会加载 ONNX 多耗 1s，
                # 而 legacy 根本不用 CE 分。
                return self._legacy_rank(
                    candidates, rule_by_id, dense_sim_by_id, top_k
                )

            ce_by_id = await self._ce_scores(query, candidates, dense_sim_by_id)

            confirm_threshold = self._dense_confirm_threshold()
            scored: list[tuple[float, KnowledgeItem]] = []
            for it in candidates:
                # 精排只覆盖前 RERANKER_TOP_N 条候选。池外候选不应拿 ce=None
                # （那会被当成「无 CE 可用」而重归一分母，反而占便宜），
                # 应记为 0 分参与同一量纲比较。
                ce = None if ce_by_id is None else float(ce_by_id.get(it.id, 0.0))
                features = RankFeatures(
                    rule_raw=rule_by_id.get(it.id, 0.0),
                    dense=dense_sim_by_id.get(it.id, 0.0),
                    ce=ce,
                    rrf=rrf_by_id.get(it.id, 0.0),
                )
                total = fuse_scores(features, config, confirm_threshold, self.rrf_k)
                it.relevance = float(features.rule_raw)
                it.dense_similarity = float(features.dense)
                it.rerank_score = float(features.ce) if features.ce is not None else 0.0
                scored.append((total, it))

            # 近分决胜：总分落进同一档（宽度 ce_tiebreak_epsilon）时按 CE 分、
            # 再按规则分排序。cross-encoder 直接看「问题-正文」对，是最强判别
            # 信号；旧 on 链路本质就是 CE 排序，近平局按 CE 决胜可避免「规则
            # 分略高但 CE 更优的卡被压下去」的回归。用 floor 分档：差值小于
            # 一档宽必然同档（round 会在中点两侧误分）。未开精排时该键恒为 0。
            order = {it.id: i for i, it in enumerate(candidates)}
            eps = max(config.ce_tiebreak_epsilon, 1e-9)
            scored.sort(
                key=lambda x: (
                    -int(x[0] / eps),
                    -(x[1].rerank_score if ce_by_id is not None else 0.0),
                    -x[1].relevance,
                    order[x[1].id],
                )
            )
            return [it for _, it in scored[:top_k]]

        except Exception as e:
            # 排序是增强能力，失败不应中断检索：回退 RRF 顺序。
            # 但必须计 stage 指标——静默回退会让「排序层坏了」长期无人发现，
            # 表现为「答案质量莫名下降」。
            logger.warning("统一排序失败，回退 RRF 顺序 | error={}", str(e))
            inc("sdt_retrieval_stage_errors_total", {"stage": "rank"})
            fallback = candidates[:top_k]
            self._fill_dense_similarity(fallback, dense_sim_by_id)
            return fallback

    def _retrieval_config(self):
        """当前检索配置快照（带缓存，供排序参数读取）。"""
        from src.rag.card_scoring import get_config

        return get_config()

    def _scoring_dicts(self, candidates: list[KnowledgeItem]) -> list[dict]:
        """
        候选 → 打分用卡片 dict（优先全库原始卡，兜底候选适配）。

        向量库往返会丢 one_liner 等字段，直接拿适配 dict 打分会让规则分失真。
        """
        from src.rag.card_scoring import card_to_dict

        corpus = self._load_corpus()
        by_cid = {c["card_id"]: c for c in corpus} if corpus else {}
        return [by_cid.get(it.id) or card_to_dict(it) for it in candidates]

    def _rule_scores(self, query: str, card_dicts: list[dict]) -> dict[str, float]:
        """用全库 IDF 计算每张候选的规则分（未过阈值也保留原始分）。"""
        scorer = self._get_scorer()
        corpus = self._load_corpus()
        scorer.fit(corpus if corpus else card_dicts)
        return {d["card_id"]: float(scorer.score(query, d)) for d in card_dicts}

    async def _ce_scores(
        self,
        query: str,
        candidates: list[KnowledgeItem],
        dense_sim_by_id: dict[str, float],
    ) -> dict[str, float] | None:
        """
        取 cross-encoder 精排分（RERANKER_MODE=off 或后端为 rule 时返回 None）。

        shadow 已并入：配置值保留兼容，但统一排序下「精排分总是参与打分」，
        不再有「只算分不生效」的对比态。

        Returns:
            card_id → CE 分；无精排时为 None（该特征缺席，不拉低总分）
        """
        from src.rag.rerank import RerankCandidate

        mode = (settings.RERANKER_MODE or "off").strip().lower()
        backend = (settings.RERANKER_BACKEND or "rule").strip().lower()
        if mode == "shadow" and not getattr(self, "_shadow_warned", False):
            # 统一排序没有「只算分不生效」的对比态；旧配置值 once 提示后按 on 处理。
            self._shadow_warned = True
            logger.info(
                "RERANKER_MODE=shadow 已并入统一排序（精排分始终参与打分）；"
                "如需对比请改用 scripts/ab_rerank.py"
            )
        if mode == "off" or backend == "rule":
            return None

        try:
            # 精排器按后端名缓存：ONNX 模型 561MB，若每次请求都新建实例，
            # 每次都要重新加载会话，实测 p50 从 0.8s 涨到 1.7s（且逼近超时）。
            reranker = self._get_reranker()
            # 精排必须看到**完整候选池**：否则被 RRF 截断的卡 CE 看不见，
            # 等于让精排只能在少数卡里调整（失去交叉编码器的意义）。
            # 同时宽池也是旧 on 链路的口径，避免「同卡因 pool 不同而换分」。
            pool = candidates[: max(settings.RERANKER_TOP_N, 1)]
            # 候选的 title/content 是「视图块往返 + 回填后」的形态，会缺
            # anchors/detail/one_liner；精排需要原始卡片字段才能看到完整文档。
            corpus = self._load_corpus()
            by_cid = {c.get("card_id"): c for c in corpus} if corpus else {}
            from src.rag.card_scoring import card_to_dict

            rerank_cands = [
                RerankCandidate(
                    card_id=it.id,
                    card=by_cid.get(it.id) or card_to_dict(it),
                    dense_similarity=dense_sim_by_id.get(it.id, 0.0),
                )
                for it in pool
            ]
            t0 = time.perf_counter()
            result = await asyncio.wait_for(
                reranker.rerank(query, rerank_cands, top_n=len(pool)),
                timeout=settings.RERANKER_TIMEOUT_MS / 1000,
            )
            observe("sdt_rerank_seconds", time.perf_counter() - t0, {"mode": mode})
            inc("sdt_rerank_total", {"outcome": "fallback" if result.fallback else "ok"})
            if result.fallback:
                return None
            return dict(result.ranked)
        except Exception as e:
            inc("sdt_rerank_total", {"outcome": "error"})
            self._warn_rerank_failure(e, mode)
            return None

    def _warn_rerank_failure(self, e: Exception, mode: str) -> None:
        """永久性失败（模型缺失/损坏）只告警一次，瞬时失败每次都记。"""
        from src.rag.rerank.base import RerankerUnavailable

        if isinstance(e, RerankerUnavailable):
            if not getattr(self, "_rerank_unavailable_warned", False):
                self._rerank_unavailable_warned = True
                logger.warning(
                    "精排不可用（永久性），统一排序将不用 CE 特征 | mode={} | error={} | "
                    "修复模型或设 RERANKER_MODE=off 后重启",
                    mode, str(e) or e.__class__.__name__,
                )
            else:
                logger.debug("精排不可用，跳过 CE 特征 | error={}", str(e))
        else:
            logger.warning(
                "精排未生效，跳过 CE 特征 | mode={} | error={} | detail={}",
                mode, str(e) or e.__class__.__name__, repr(e),
            )

    def _legacy_rank(
        self,
        candidates: list[KnowledgeItem],
        rule_by_id: dict[str, float],
        dense_sim_by_id: dict[str, float],
        top_k: int,
    ) -> list[KnowledgeItem]:
        """
        应急回退（ranking.mode=legacy）：按原始规则分排序。

        无规则命中时保持 RRF 顺序；与旧 `_rerank_with_rules` 的口径一致，
        用于统一排序出问题时一键回退（非 shadow 对比态）。
        """
        ordered = list(candidates)
        ordered.sort(key=lambda it: rule_by_id.get(it.id, 0.0), reverse=True)
        for it in ordered:
            it.relevance = float(rule_by_id.get(it.id, 0.0))
        self._fill_dense_similarity(ordered, dense_sim_by_id)
        return ordered[:top_k]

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

        用 os.scandir 递归而非 Path.rglob：DirEntry 的 stat 走同一趟目录
        遍历的数据，省掉 rglob 为每个文件再做一次 stat 的系统调用。

        Args:
            cards_dir: 卡片根目录

        Returns:
            (count, max_mtime)；目录不可用时返回 (0, 0.0)
        """
        if not cards_dir.is_dir():
            return (0, 0.0)
        count = 0
        max_mtime = 0.0
        stack = [str(cards_dir)]
        while stack:
            current = stack.pop()
            try:
                with os.scandir(current) as entries:
                    for ent in entries:
                        try:
                            # 一次 stat 同时判目录与取 mtime，避免重复系统调用
                            st = ent.stat(follow_symlinks=False)
                        except OSError:
                            continue
                        if stat.S_ISDIR(st.st_mode):
                            stack.append(ent.path)
                        elif ent.name.endswith(".yaml"):
                            count += 1
                            if st.st_mtime > max_mtime:
                                max_mtime = st.st_mtime
            except OSError:
                continue
        return (count, max_mtime)

    def _load_corpus(self) -> list[dict]:
        """
        加载全库卡片用于 IDF 计算与磁盘回填。

        IDF 是全局统计量，必须基于全库而非候选子集，否则排序不稳定。
        结果缓存在实例上避免每轮重读；以「yaml 文件数 + 最大 mtime」为签名，
        改卡内容或增删文件后自动重新加载，无需重启进程。

        一次检索会经由规则打分/正文回填/过期过滤/关联扩展/精排多次调用本
        方法，每次 rglob+stat 全库属于纯浪费。因此签名本身也带 TTL：距上次
        签名计算不足 RAG_CORPUS_SIG_TTL 秒时直接复用缓存语料，不扫盘。

        Returns:
            全库卡片 dict 列表；加载失败时返回空列表
        """
        from pathlib import Path

        ttl = settings.RAG_CORPUS_SIG_TTL
        if self._corpus is not None and (time.monotonic() - self._corpus_sig_at) < ttl:
            return self._corpus

        cards_dir = Path("data/cards")
        signature = self._corpus_signature(cards_dir)
        self._corpus_sig_at = time.monotonic()

        if self._corpus is not None and self._corpus_sig == signature:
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
        执行 Sparse（关键词）检索。

        走进程内 BM25 倒排（src/rag/bm25.py），不再对 Chroma 做全库
        `$contains` 扫描：卡量增长时只在命中 token 的 posting 上打分，
        不随总卡数线性放大读放大。该路径不依赖 embedding，与 Dense 互补。

        Args:
            query: 查询文本
            top_k: 返回数量
            filters: 过滤条件

        Returns:
            知识条目列表（按 BM25 分降序）
        """
        try:
            index = self._get_bm25_index()
            if index is None or index.n_docs == 0:
                return []
            # 查询侧用 extract_keywords（去重、折叠包含碎片、≤8 个高区分度词），
            # 与旧 $contains 通道「少数精确词 OR」的口径一致；直接把 tokenize
            # 全量 n-gram 交给 BM25 会让长问句展开出几十个弱 token、稀释排序。
            hits = index.search(
                self._extract_keywords(query), top_k=top_k, filters=filters
            )
            return [self._bm25_item(card) for _, card in hits]
        except RetrievalStageError:
            raise
        except Exception as e:
            # Sparse 是补充通道，失败可容忍（Dense 仍在），但记 stage 错误，
            # 便于发现「Sparse 通道整体被某种异常打穿」。这里仍返回空，
            # 不升级为整体故障——避免 Sparse 单点问题让问答直接报错。
            logger.error("Sparse 检索失败 | error={}", str(e))
            inc("sdt_retrieval_stage_errors_total", {"stage": "sparse"})
            return []

    def _get_bm25_index(self):
        """
        取（或重建）当前全库的 BM25 索引。

        索引与全库语料同生命周期：语料由 `_load_corpus` 按「文件数 + 最大
        mtime」签名缓存，签名变化时 `_load_corpus` 会重载，这里据语料
        对象身份判断是否重建索引（246 卡构建 <10ms）。
        """
        from src.rag.bm25 import DEFAULT_B, DEFAULT_FIELD_WEIGHTS, BM25Index
        from src.rag.card_scoring import get_config

        corpus = self._load_corpus() or []
        cached_src = getattr(self, "_bm25_src", None)
        if cached_src is corpus and getattr(self, "_bm25_index", None) is not None:
            return self._bm25_index

        cfg = get_config()
        weights = cfg.bm25_field_weights or DEFAULT_FIELD_WEIGHTS
        self._bm25_index = BM25Index(
            corpus,
            tokenize=self._tokenize,
            k1=cfg.bm25_k1 or 1.5,
            b=cfg.bm25_b if cfg.bm25_b is not None else DEFAULT_B,
            field_weights=weights,
        )
        self._bm25_src = corpus
        return self._bm25_index

    def _bm25_item(self, card: dict) -> KnowledgeItem:
        """BM25 返回的卡片 dict → KnowledgeItem（补齐 exact-hit 逻辑所需字段）。"""
        from src.rag.card_loader import to_knowledge_item

        return to_knowledge_item(card)

    @staticmethod
    def _tokenize(text: str) -> list[str]:
        """检索分词（实现见 src.rag.keywords.tokenize），查询与文档共用。"""
        from src.rag.keywords import tokenize

        return tokenize(text)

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
