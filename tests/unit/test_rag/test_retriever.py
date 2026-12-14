"""混合检索器单元测试模块。

测试 HybridRetriever 的 Dense + Sparse 检索和 RRF 融合排序。
"""

import pytest
from unittest.mock import AsyncMock, MagicMock, patch

from src.domain.enums import KnowledgeType, QuestionCategory
from src.domain.models import KnowledgeItem
from src.rag.retriever import HybridRetriever


def make_item(id: str, title: str = "test", content: str = "content") -> KnowledgeItem:
    """创建测试用 KnowledgeItem"""
    return KnowledgeItem(
        id=id,
        type=KnowledgeType.BUTTON,
        title=title,
        content=content,
        page_name="测试页面",
    )


class TestHybridRetrieverRRF:
    """RRF 融合排序测试"""

    @pytest.fixture
    def retriever(self):
        with patch("src.rag.retriever.ChromaVectorStore"), \
             patch("src.rag.retriever.EmbeddingService"):
            return HybridRetriever()

    def test_rrf_merge_single_list(self, retriever):
        """测试单列表 RRF 合并"""
        items = [make_item("a"), make_item("b"), make_item("c")]
        result = retriever._rrf_merge(items)

        assert len(result) == 3
        # 第一个 item rank 0, 分数最高
        assert result[0][0].id == "a"
        assert result[0][1] > result[1][1] > result[2][1]

    def test_rrf_merge_two_lists(self, retriever):
        """测试双列表 RRF 合并（RRF 的核心场景）"""
        list1 = [make_item("a"), make_item("b"), make_item("c")]
        list2 = [make_item("b"), make_item("c"), make_item("d")]

        result = retriever._rrf_merge(list1, list2)

        # b 和 c 在两个列表都出现，RRF 分数更高
        ids = [item.id for item, _ in result]
        assert "b" in ids[:2]  # b 应该在最前面
        assert "c" in ids[:2]  # c 也应在前两位

    def test_rrf_merge_empty_lists(self, retriever):
        """测试空列表合并"""
        result = retriever._rrf_merge([], [])
        assert result == []

    def test_rrf_merge_partial_overlap(self, retriever):
        """测试部分重叠的列表合并"""
        list1 = [make_item("a"), make_item("b")]
        list2 = [make_item("c"), make_item("d")]

        result = retriever._rrf_merge(list1, list2)

        assert len(result) == 4
        # 所有 item 都出现一次，分数应该相近
        ids = [item.id for item, _ in result]
        assert set(ids) == {"a", "b", "c", "d"}

    def test_rrf_merge_deduplicates(self, retriever):
        """测试 RRF 去重"""
        item = make_item("same_id", title="t1")
        result = retriever._rrf_merge([item], [item])

        assert len(result) == 1
        assert result[0][0].id == "same_id"


class TestHybridRetrieverCategoryConfig:
    """分类参数配置测试"""

    @pytest.fixture
    def retriever(self):
        with patch("src.rag.retriever.ChromaVectorStore"), \
             patch("src.rag.retriever.EmbeddingService"):
            return HybridRetriever()

    def test_operation_guide_top_k(self, retriever):
        """测试操作指南类 top_k"""
        k = retriever._get_top_k_by_category(QuestionCategory.OPERATION_GUIDE)
        assert k == 5

    def test_anomaly_troubleshoot_top_k(self, retriever):
        """测试异常排查类 top_k（需要更多上下文）"""
        k = retriever._get_top_k_by_category(QuestionCategory.ANOMALY_TROUBLESHOOT)
        assert k == 8

    def test_operation_guide_threshold(self, retriever):
        """测试操作指南类阈值（高阈值）"""
        from src.config import settings

        t = retriever._get_threshold_by_category(QuestionCategory.OPERATION_GUIDE)
        assert t == settings.RAG_THRESHOLD_STANDARD

    def test_anomaly_threshold(self, retriever):
        """测试异常排查类阈值（低阈值）"""
        from src.config import settings

        t = retriever._get_threshold_by_category(QuestionCategory.ANOMALY_TROUBLESHOOT)
        assert t == settings.RAG_THRESHOLD_FLEXIBLE

    def test_general_threshold(self, retriever):
        """测试其他分类阈值"""
        from src.config import settings

        t = retriever._get_threshold_by_category(QuestionCategory.GENERAL)
        assert t == settings.RAG_THRESHOLD_GENERAL

    def test_thresholds_are_cosine_scale(self, retriever):
        """阈值应为余弦相似度量纲(0-1)，不能超出实际相似度分布范围

        回归保护: 历史上阈值配置为 0.8，而 bge-m3 实测相关问句 top-1
        仅约 0.51~0.65，导致所有检索结果都被过滤、问答恒为未命中。
        """
        for category in QuestionCategory:
            t = retriever._get_threshold_by_category(category)
            assert 0.0 < t < 0.75, f"{category} 阈值 {t} 超出余弦相似度合理区间"


class TestHybridRetrieverProviderThreshold:
    """阈值按 provider 分别取值测试

    bge-m3 与 GLM embedding-3 的相似度分布不同（GLM 整体更高），
    共用一个阈值会误召回，必须各取各的。
    """

    class _FakeManager:
        def __init__(self, provider):
            # 阈值按 embedding provider 取，与对话 provider 解耦
            self.current = provider
            self.embedding_provider = provider

    def _make(self, provider):
        with patch("src.rag.retriever.ChromaVectorStore"), \
             patch("src.rag.retriever.EmbeddingService"):
            return HybridRetriever(provider_manager=self._FakeManager(provider))

    def test_glm_uses_glm_thresholds(self):
        """GLM provider 应使用 GLM 专用阈值"""
        from src.config import settings

        r = self._make("glm")
        assert (
            r._get_threshold_by_category(QuestionCategory.OPERATION_GUIDE)
            == settings.RAG_THRESHOLD_GLM_STANDARD
        )
        assert (
            r._get_threshold_by_category(QuestionCategory.ANOMALY_TROUBLESHOOT)
            == settings.RAG_THRESHOLD_GLM_FLEXIBLE
        )

    def test_local_uses_local_thresholds(self):
        """本地 provider 应使用 bge-m3 阈值"""
        from src.config import settings

        r = self._make("local")
        assert (
            r._get_threshold_by_category(QuestionCategory.OPERATION_GUIDE)
            == settings.RAG_THRESHOLD_STANDARD
        )

    def test_glm_threshold_stricter_than_local(self):
        """GLM 相似度整体偏高，阈值应不低于本地，否则会误召回"""
        from src.config import settings

        assert settings.RAG_THRESHOLD_GLM_STANDARD > settings.RAG_THRESHOLD_STANDARD


class TestHybridRetrieverRetrieve:
    """检索流程测试"""

    @pytest.mark.asyncio
    async def test_retrieve_calls_dense_and_sparse(self):
        """测试检索同时调用 Dense(带分数) 和 Sparse(BM25)"""
        mock_vs = MagicMock()
        mock_vs.search_scored = AsyncMock(return_value=[(make_item("dense_1"), 0.62)])

        mock_emb = MagicMock()
        mock_emb.embed_query = AsyncMock(return_value=[0.1, 0.2])

        retriever = HybridRetriever(vectorstore=mock_vs, embedding=mock_emb)
        # Sparse 走内存 BM25：给它一份含命中词的语料
        retriever._load_corpus = lambda: [
            {"card_id": "sparse_1", "title": "测试查询", "one_liner": "", "body": "",
             "anchors": [], "module": "", "type": "task"},
        ]
        result = await retriever.retrieve("测试查询")

        # 应该调用 dense 路径
        mock_vs.search_scored.assert_called_once()
        assert len(result) > 0

    @pytest.mark.asyncio
    async def test_retrieve_returns_empty_when_dense_below_threshold(self):
        """Dense 无命中时不应因 Sparse 关键词偶然命中而误报

        Sparse 是字面匹配，容易在语义不相关时产生噪声命中，
        因此最终是否命中必须以 Dense 的语义相似度为准。
        """
        mock_vs = MagicMock()
        # Dense 在阈值过滤后为空
        mock_vs.search_scored = AsyncMock(return_value=[])

        mock_emb = MagicMock()
        mock_emb.embed_query = AsyncMock(return_value=[0.1, 0.2])

        retriever = HybridRetriever(vectorstore=mock_vs, embedding=mock_emb)
        # Sparse 能命中噪声卡，但纯泛词不计精确命中
        retriever._load_corpus = lambda: [
            {"card_id": "noise", "title": "完全不相关的问题", "one_liner": "", "body": "",
             "anchors": [], "module": "", "type": "task"},
        ]
        result = await retriever.retrieve("完全不相关的问题")

        assert result == []

    @pytest.mark.asyncio
    async def test_dense_infra_failure_raises_stage_error(self):
        """Dense 故障且 Sparse 无精确命中：抛 RetrievalStageError（判 ERROR 而非 gap）。"""
        from src.domain.exceptions import RetrievalStageError

        mock_vs = MagicMock()
        mock_vs.search_scored = AsyncMock(side_effect=RuntimeError("chroma down"))

        mock_emb = MagicMock()
        mock_emb.embed_query = AsyncMock(return_value=[0.1, 0.2])

        retriever = HybridRetriever(vectorstore=mock_vs, embedding=mock_emb)
        retriever._load_corpus = lambda: []
        with pytest.raises(RetrievalStageError) as ei:
            await retriever.retrieve("任意问题")
        assert ei.value.stage == "dense"

    @pytest.mark.asyncio
    async def test_dense_failure_falls_back_to_sparse_with_exact_hit(self):
        """Dense 故障但 Sparse 有精确命中：继续作答（不让整体报错），trace 标 degraded。"""
        from src.rag.trace import RetrievalTrace

        mock_vs = MagicMock()
        mock_vs.search_scored = AsyncMock(side_effect=RuntimeError("chroma down"))

        mock_emb = MagicMock()
        mock_emb.embed_query = AsyncMock(return_value=[0.1, 0.2])

        retriever = HybridRetriever(vectorstore=mock_vs, embedding=mock_emb)
        # 卡正文含高区分度关键词「BatchExecutorException」，BM25 才能精确命中
        retriever._load_corpus = lambda: [
            {"card_id": "t1", "title": "批量下单异常",
             "one_liner": "", "body": "ibatis BatchExecutorException 批量操作失败",
             "anchors": [], "module": "", "type": "task"},
        ]
        trace = RetrievalTrace()
        result = await retriever.retrieve(
            "ibatis BatchExecutorException 报错", top_k=5, trace=trace
        )
        assert result, "Sparse 精确命中时应兜底返回候选"
        assert trace.retrieval_degraded is True

    @pytest.mark.asyncio
    async def test_unknown_exception_not_swallowed_as_empty(self):
        """未包装的检索异常不能被吞成「未命中」[]，否则会记成 gap 误导补卡。"""
        from src.domain.exceptions import RetrievalStageError

        mock_vs = MagicMock()
        mock_vs.search_scored = AsyncMock(return_value=[(make_item("dense_1"), 0.62)])
        mock_emb = MagicMock()
        mock_emb.embed_query = AsyncMock(return_value=[0.1, 0.2])

        retriever = HybridRetriever(vectorstore=mock_vs, embedding=mock_emb)
        retriever._load_corpus = lambda: []

        # 让排序阶段抛出未包装异常（模拟排序层自身 bug）
        retriever._rank_candidates = AsyncMock(side_effect=ValueError("rank bug"))

        with pytest.raises(RetrievalStageError) as ei:
            await retriever.retrieve("任意问题")
        assert ei.value.stage == "retrieve"

    @pytest.mark.asyncio
    async def test_rank_failure_counts_stage_metric_and_falls_back(self, monkeypatch):
        """统一排序失败要计 rank 指标并回退 RRF 顺序（不中断检索）。"""
        from src.rag.ranking import load_ranking_config

        mock_vs = MagicMock()
        mock_vs.search_scored = AsyncMock(return_value=[])
        mock_emb = MagicMock()
        mock_emb.embed_query = AsyncMock(return_value=[0.1, 0.2])

        retriever = HybridRetriever(vectorstore=mock_vs, embedding=mock_emb)
        retriever._load_corpus = lambda: []
        # 让排序内部抛错：配置加载异常即可触发 except 分支
        monkeypatch.setattr(
            "src.rag.ranking.load_ranking_config",
            lambda *_a, **_k: (_ for _ in ()).throw(ValueError("bad config")),
        )

        candidates = [make_item("a"), make_item("b")]
        await retriever._rank_candidates(
            "q", candidates, {"a": 0.5, "b": 0.4}, {"a": 1.0, "b": 0.9}, top_k=2,
        )

        from src.shared.metrics import render_prometheus
        text = render_prometheus()
        assert 'sdt_retrieval_stage_errors_total{stage="rank"}' in text
        assert load_ranking_config  # 保留导入引用，避免被 lint 判未使用


class TestKeywordExtraction:
    """关键词提取测试"""

    @pytest.fixture
    def retriever(self):
        with patch("src.rag.retriever.ChromaVectorStore"), \
             patch("src.rag.retriever.EmbeddingService"):
            return HybridRetriever()

    def test_extract_chinese_ngrams(self, retriever):
        """中文查询应产出 n-gram 关键词，且包含关系碎片被折叠。

        「创建订单」会同时产出「创建订单/创建/建订/订单」等互相包含的碎片；
        折叠后只保留代表性的长词，「创建」这类子串不再单独占配额（否则会把
        别处的真实业务词挤出窗口）。
        """
        keywords = retriever._extract_keywords("如何创建订单")
        assert "创建订单" in keywords
        # 「创建」是「创建订单」的子串，折叠后不再单列
        assert "创建" not in keywords

    def test_extract_latin_tokens(self, retriever):
        """英文/数字应作为整体关键词保留"""
        keywords = retriever._extract_keywords("Excel 报表怎么导出")
        assert "Excel" in keywords

    def test_extract_respects_max_limit(self, retriever):
        """关键词数量应受配置上限约束"""
        from src.config import settings

        keywords = retriever._extract_keywords("这是一个非常长的问题需要被切分成很多很多的关键词片段")
        assert len(keywords) <= settings.RAG_SPARSE_MAX_KEYWORDS

    def test_extract_empty_query(self, retriever):
        """空查询返回空关键词"""
        assert retriever._extract_keywords("") == []

    def test_fold_contained_drops_substrings(self):
        """包含折叠：短词若是已保留长词的子串则丢弃，独立词保留"""
        folded = HybridRetriever._fold_contained(
            ["接口下单", "接口下", "接口", "下单", "密钥认证"]
        )
        assert "接口下单" in folded
        assert "接口" not in folded
        assert "接口下" not in folded
        assert "下单" not in folded
        # 「密钥认证」与接口下单无包含关系，必须保留
        assert "密钥认证" in folded

    def test_extract_keeps_tail_business_term(self, retriever):
        """长问句里排在后面的业务词不能被前面的碎片挤出窗口。

        回归 2026-12-07：曾因「接口下单/接口请求/接口下…」等碎片占满 8 个
        配额，「密钥认证」排第 11 被截掉，导致这张卡 Sparse 漏召、LLM 编造
        接口参数。折叠包含碎片后，「密钥认证」「增值服务」应进带。
        """
        q = ("顺店通 接口下单，下增值服务 密钥认证 IN59，"
             "接口请求参数格式业务数据怎么传")
        keywords = retriever._extract_keywords(q)
        assert "密钥认证" in keywords or "增值服务" in keywords


class TestHybridRetrieverWithRealStore:
    """使用真实 ChromaDB 的检索端到端测试

    这组测试覆盖历史 bug 的完整链路: Dense 相似度 → 阈值过滤 → RRF 融合。
    之前阈值被错误地映射到 RRF 分数量纲，导致所有结果恒被过滤，问答恒未命中。
    """

    @pytest.fixture
    def real_retriever(self, tmp_path):
        """构造使用真实向量库的检索器（embedding 用假实现，避免依赖 Ollama）"""
        import math

        from src.rag.vectorstore import ChromaVectorStore

        # 简易确定性 embedding: 根据关键词命中构造向量，模拟语义相似
        def fake_embed(text: str) -> list[float]:
            keywords = ["订单", "创建", "删除", "报表", "导出", "审批"]
            raw = [float(kw in text) for kw in keywords] + [0.01]
            norm = math.sqrt(sum(v * v for v in raw)) or 1.0
            return [v / norm for v in raw]

        vs = ChromaVectorStore(
            persist_dir=str(tmp_path / "chroma"),
            collection_name=f"retriever_{tmp_path.name}",
        )
        emb = MagicMock()
        emb.embed_query = AsyncMock(side_effect=fake_embed)
        emb.embed_documents = AsyncMock(
            side_effect=lambda texts: [fake_embed(t) for t in texts]
        )
        return HybridRetriever(vectorstore=vs, embedding=emb), vs, emb

    @pytest.mark.asyncio
    async def test_relevant_query_returns_hit(self, real_retriever):
        """相关内容问句应能召回知识（而非恒为空）"""
        retriever, vs, emb = real_retriever

        items = [
            make_item("k1", "创建订单", "创建订单 订单列表"),
            make_item("k2", "删除订单", "删除订单 订单列表"),
        ]
        await vs.add_with_embeddings(items, await emb.embed_documents(
            [i.to_document_string() for i in items]
        ))

        results = await retriever.retrieve("创建订单", threshold=0.3)

        assert len(results) > 0
        assert results[0].id == "k1"

    @pytest.mark.asyncio
    async def test_irrelevant_query_returns_empty(self, real_retriever):
        """完全无关问句应被阈值拒答"""
        retriever, vs, emb = real_retriever

        items = [make_item("k1", "创建订单", "创建订单 订单列表")]
        await vs.add_with_embeddings(items, await emb.embed_documents(
            [i.to_document_string() for i in items]
        ))

        # 阈值设得很高，无关查询不应该命中
        results = await retriever.retrieve("股票行情", threshold=0.9)

        assert results == []

    @pytest.mark.asyncio
    async def test_threshold_uses_cosine_not_rrf_scale(self, real_retriever):
        """阈值必须在余弦相似度量纲上生效

        回归保护: 若阈值被错误映射到 RRF 分数量纲(约 0.01~0.06)，
        则任何合理的余弦阈值(如 0.5)都会把全部结果过滤掉。
        """
        retriever, vs, emb = real_retriever

        items = [make_item("k1", "创建订单", "创建订单 订单列表")]
        await vs.add_with_embeddings(items, await emb.embed_documents(
            [i.to_document_string() for i in items]
        ))

        # 用真实的默认操作指南阈值（约 0.5），相关查询应能通过
        results = await retriever.retrieve(
            "创建订单", category=QuestionCategory.OPERATION_GUIDE
        )
        assert len(results) > 0, "余弦阈值未被正确应用，检索恒为空"


class TestSparseFallback:
    """Dense 空时 Sparse 精确命中的双路兜底"""

    def _item(self, cid, title, content, one_liner=""):
        from src.domain.models import KnowledgeItem
        from src.domain.models.knowledge import KnowledgeType
        return KnowledgeItem(
            id=cid, type=KnowledgeType.MANUAL, title=title,
            content=content, one_liner=one_liner,
        )

    def test_exact_sparse_hits_counts_english_token(self):
        from src.rag.retriever import HybridRetriever
        r = HybridRetriever.__new__(HybridRetriever)
        items = [self._item("c1", "报错", "org.apache.ibatis.executor.BatchExecutorException 处理")]
        # 查询里带英文标识，文档也含 -> 计为精确命中
        n = r._count_exact_sparse_hits("ibatis BatchExecutorException 报错", items)
        assert n >= 1

    def test_only_generic_chinese_not_counted(self):
        from src.rag.retriever import HybridRetriever
        r = HybridRetriever.__new__(HybridRetriever)
        items = [self._item("c1", "订单管理", "订单相关的通用说明")]
        # 纯 2-3 字泛词，不算精确命中
        n = r._count_exact_sparse_hits("订单 管理", items)
        assert n == 0

    def test_no_sparse_results(self):
        from src.rag.retriever import HybridRetriever
        r = HybridRetriever.__new__(HybridRetriever)
        assert r._count_exact_sparse_hits("anything", []) == 0


class TestDenseSimilarityCarried:
    """候选上必须携带 Dense 相似度，供上层做相关性判定

    回归：规则重排按字面给分，口语问法得 0 分；上层若只看规则分，
    会把 Dense 已排第 1 的正确卡判成「没资料」。
    """

    @pytest.mark.asyncio
    async def test_candidates_carry_dense_similarity(self):
        hit = make_item("dense_hit", title="签收单在哪看")
        # Dense 返回这张卡，相似度 0.61
        mock_vs = MagicMock()
        mock_vs.search_scored = AsyncMock(return_value=[(hit, 0.61)])
        mock_emb = MagicMock()
        mock_emb.embed_query = AsyncMock(return_value=[0.1, 0.2])

        with patch("src.rag.retriever.ChromaVectorStore"), \
             patch("src.rag.retriever.EmbeddingService"):
            retriever = HybridRetriever(vectorstore=mock_vs, embedding=mock_emb)
        retriever._load_corpus = lambda: []
        # 规则分一律 0（模拟字面不重合）：统一排序下 dense 仍应把卡带回
        retriever._rule_scores = MagicMock(return_value={})
        retriever._ce_scores = AsyncMock(return_value=None)

        result = await retriever.retrieve("货到了没签字咋证明")

        assert result, "Dense 命中却无候选"
        assert result[0].dense_similarity == pytest.approx(0.61)

    def test_confirm_threshold_by_provider(self):
        """语义确认阈值按 provider 取值"""
        from src.config import settings

        class _M:
            def __init__(self, p):
                self.current = p

        with patch("src.rag.retriever.ChromaVectorStore"), \
             patch("src.rag.retriever.EmbeddingService"):
            local = HybridRetriever(provider_manager=_M("local"))
            glm = HybridRetriever(provider_manager=_M("glm"))

        assert local._dense_confirm_threshold() == settings.RAG_DENSE_CONFIRM_THRESHOLD
        assert glm._dense_confirm_threshold() == settings.RAG_GLM_DENSE_CONFIRM_THRESHOLD


class TestExpandRelated:
    """related 一跳扩展"""

    def _retriever(self):
        from unittest.mock import patch
        with patch("src.rag.retriever.ChromaVectorStore"), \
             patch("src.rag.retriever.EmbeddingService"):
            r = HybridRetriever()
        # 预热签名缓存：测试直接注入 _corpus，需让其被视为「已加载最新」，
        # 否则 _load_corpus 会按卡片签名判定过期并从磁盘重载，覆盖测试数据。
        from pathlib import Path
        r._corpus_sig = r._corpus_signature(Path("data/cards"))
        return r

    def test_expands_related_from_disk_corpus(self):
        """首卡相关时补关联卡（related 不在向量 metadata，须从磁盘取）"""
        r = self._retriever()
        r._corpus = [
            {"card_id": "head", "title": "主卡", "one_liner": "x", "body": "b",
             "anchors": ["a1", "a2", "a3"], "module": "m", "type": "task",
             "related": ["rel1", "rel2"]},
            {"card_id": "rel1", "title": "关联1", "one_liner": "y", "body": "b",
             "anchors": ["a"], "module": "m", "type": "task"},
            {"card_id": "rel2", "title": "关联2", "one_liner": "z", "body": "b",
             "anchors": ["a"], "module": "m", "type": "task"},
        ]
        head = make_item("head", title="主卡")
        head.relevance = 10.0

        out = r.expand_related([head], limit=1)

        assert [i.id for i in out] == ["head", "rel1"]
        assert out[1].relevance_source == "related"

    def test_no_expand_when_head_unconfirmed(self):
        """首卡未确认相关时不扩展，避免放大误差"""
        r = self._retriever()
        r._corpus = [{"card_id": "head", "related": ["rel1"]},
                     {"card_id": "rel1", "title": "t", "one_liner": "", "body": "",
                      "anchors": [], "module": "", "type": "task"}]
        head = make_item("head")
        head.relevance = 0.0
        head.dense_similarity = 0.0

        assert r.expand_related([head], limit=2) == [head]


class TestCorpusSignatureCache:
    """#6 回归：全库签名带 TTL，一次检索内的多次取全库不重复扫盘。"""

    def _retriever(self):
        with patch("src.rag.retriever.ChromaVectorStore"), \
             patch("src.rag.retriever.EmbeddingService"):
            return HybridRetriever()

    def test_signature_scan_skipped_within_ttl(self):
        """TTL 内再次调用 _load_corpus 不应重扫目录。"""
        r = self._retriever()
        with patch.object(
            r, "_corpus_signature", return_value=(1, 1.0)
        ) as sig:
            r._load_corpus()
            first = sig.call_count
            r._load_corpus()
            r._load_corpus()
            # 首次可能扫一次；后两次必须吃缓存
            assert sig.call_count == first
            assert first >= 1

    def test_signature_rescanned_after_ttl(self):
        """TTL 过期后应重新计算签名（以便感知改卡）。"""
        from src.config import settings

        r = self._retriever()
        with patch.object(
            r, "_corpus_signature", return_value=(1, 1.0)
        ) as sig:
            r._load_corpus()
            first = sig.call_count
            # 把上次签名时间往前推，模拟超过 TTL
            r._corpus_sig_at -= settings.RAG_CORPUS_SIG_TTL + 1
            r._load_corpus()
            assert sig.call_count == first + 1

    def test_signature_change_reloads_after_ttl(self):
        """TTL 过期且签名变化时，语料应被重新加载。"""
        r = self._retriever()
        r._corpus = [{"card_id": "old", "title": "旧", "one_liner": "", "body": "",
                      "anchors": [], "module": "", "type": "task"}]
        r._corpus_sig = (1, 1.0)
        r._corpus_sig_at = 0.0  # 必然过期

        with patch.object(r, "_corpus_signature", return_value=(2, 2.0)), \
             patch("pathlib.Path.is_dir", return_value=False):
            # 目录不存在 → 加载为空，证明没有走「复用旧语料」分支
            out = r._load_corpus()
        assert out == []
        assert r._corpus_sig == (2, 2.0)

    def test_signature_counts_nested_yaml(self, tmp_path):
        """签名扫描应递归统计子目录下的 yaml，且忽略非 yaml。"""
        from pathlib import Path

        (tmp_path / "订单").mkdir()
        (tmp_path / "订单" / "a.yaml").write_text("card_id: a", encoding="utf-8")
        (tmp_path / "b.yaml").write_text("card_id: b", encoding="utf-8")
        (tmp_path / "c.md").write_text("ignore", encoding="utf-8")

        r = self._retriever()
        count, _mtime = r._corpus_signature(Path(tmp_path))
        assert count == 2
