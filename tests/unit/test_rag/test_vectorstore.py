"""ChromaVectorStore 单元测试模块。

使用真实 ChromaDB（临时目录）验证向量写入、相似度检索与关键词检索，
无需 Ollama —— 向量由测试直接构造，避免依赖外部 embedding 服务。

覆盖的重要回归场景:
1. 向量必须由调用方显式提供（集合由 bge-m3 1024 维创建），不能交给 ChromaDB
   默认 384 维模型，否则维度冲突（历史上导致 Sparse 检索每次失败）。
2. 余弦相似度分数必须能正确返回，供上层做阈值判断。
3. 关键词检索使用 where_document，不依赖 embedding，与向量维度解耦。
"""

import math
from pathlib import Path

import pytest

from src.domain.enums import KnowledgeType
from src.domain.exceptions import VectorStoreError
from src.domain.models import KnowledgeItem
from src.rag.vectorstore import ChromaVectorStore

DIM = 8


def make_item(item_id: str, title: str, content: str) -> KnowledgeItem:
    """构造测试知识条目"""
    return KnowledgeItem(
        id=item_id,
        type=KnowledgeType.PAGE,
        title=title,
        content=content,
        page_name="测试页面",
        page_path="/test",
        source_file="test.vue",
        tags=["测试"],
    )


def vec(values: list[float]) -> list[float]:
    """归一化向量，使余弦相似度等于点积，便于断言"""
    norm = math.sqrt(sum(v * v for v in values))
    padded = values + [0.0] * (DIM - len(values))
    return [v / norm for v in padded]


@pytest.fixture
def store(tmp_path: Path) -> ChromaVectorStore:
    """每个测试使用独立临时目录的向量库"""
    return ChromaVectorStore(
        persist_dir=str(tmp_path / "chroma"),
        collection_name=f"test_{tmp_path.name}",
    )


class TestAddWithEmbeddings:
    """向量写入测试"""

    @pytest.mark.asyncio
    async def test_add_and_count(self, store: ChromaVectorStore):
        """正常写入后数量正确"""
        items = [make_item("k1", "创建订单", "点击新建按钮创建订单")]
        await store.add_with_embeddings(items, [vec([1.0, 0.0, 0.0])])

        assert await store.count() == 1

    @pytest.mark.asyncio
    async def test_add_empty_list_noop(self, store: ChromaVectorStore):
        """空列表不写入"""
        await store.add_with_embeddings([], [])
        assert await store.count() == 0

    @pytest.mark.asyncio
    async def test_add_with_embeddings_length_mismatch(self, store: ChromaVectorStore):
        """条目数与向量数不匹配时报错"""
        items = [make_item("k1", "a", "b"), make_item("k2", "c", "d")]
        with pytest.raises(VectorStoreError, match="不匹配"):
            await store.add_with_embeddings(items, [vec([1.0])])


class TestSearchScored:
    """带分数检索测试"""

    @pytest.mark.asyncio
    async def test_search_scored_returns_similarity(self, store: ChromaVectorStore):
        """返回的相似度分数应与余弦相似度一致"""
        items = [
            make_item("k1", "创建订单", "点击新建按钮创建订单"),
            make_item("k2", "删除订单", "勾选订单后点击删除"),
        ]
        await store.add_with_embeddings(
            items,
            [vec([1.0, 0.0, 0.0]), vec([0.0, 1.0, 0.0])],
        )

        # 查询向量与 k1 完全同向
        results = await store.search_scored(vec([1.0, 0.0, 0.0]), top_k=2)

        assert len(results) == 2
        top_item, top_score = results[0]
        assert top_item.id == "k1"
        assert top_score > 0.99  # 余弦相似度接近 1

    @pytest.mark.asyncio
    async def test_search_scored_applies_threshold(self, store: ChromaVectorStore):
        """低于阈值的结果应被过滤"""
        items = [
            make_item("k1", "创建订单", "创建订单内容"),
            make_item("k2", "无关内容", "完全无关的内容"),
        ]
        await store.add_with_embeddings(
            items,
            [vec([1.0, 0.0, 0.0]), vec([0.0, 1.0, 0.0])],
        )

        # 与 k1 同向、与 k2 正交(相似度 0)，阈值 0.5 应只剩 k1
        results = await store.search_scored(vec([1.0, 0.0, 0.0]), top_k=2, threshold=0.5)

        assert len(results) == 1
        assert results[0][0].id == "k1"

    @pytest.mark.asyncio
    async def test_search_delegates_to_scored(self, store: ChromaVectorStore):
        """search() 应返回与 search_scored() 一致的条目"""
        items = [make_item("k1", "创建订单", "创建订单内容")]
        await store.add_with_embeddings(items, [vec([1.0, 0.0, 0.0])])

        items_only = await store.search(vec([1.0, 0.0, 0.0]), top_k=1)
        assert len(items_only) == 1
        assert items_only[0].id == "k1"

    @pytest.mark.asyncio
    async def test_search_empty_vector(self, store: ChromaVectorStore):
        """空查询向量返回空列表"""
        assert await store.search_scored([]) == []


class TestSearchByKeywords:
    """关键词检索测试"""

    @pytest.mark.asyncio
    async def test_keyword_contains_match(self, store: ChromaVectorStore):
        """关键词通过文档内字面匹配召回，不依赖 embedding"""
        items = [
            make_item("k1", "创建订单", "在订单列表点击新建按钮创建订单"),
            make_item("k2", "导出报表", "在报表中心点击导出按钮生成Excel"),
        ]
        await store.add_with_embeddings(
            items,
            [vec([1.0, 0.0, 0.0]), vec([0.0, 1.0, 0.0])],
        )

        results = await store.search_by_keywords(["导出"], top_k=5)
        assert len(results) == 1
        assert results[0].id == "k2"

    @pytest.mark.asyncio
    async def test_keyword_multiple_or_semantics(self, store: ChromaVectorStore):
        """多个关键词是 OR 语义"""
        items = [
            make_item("k1", "创建订单", "点击新建按钮创建订单"),
            make_item("k2", "删除订单", "勾选后删除订单"),
        ]
        await store.add_with_embeddings(
            items,
            [vec([1.0, 0.0, 0.0]), vec([0.0, 1.0, 0.0])],
        )

        results = await store.search_by_keywords(["创建", "删除"], top_k=5)
        assert {item.id for item in results} == {"k1", "k2"}

    @pytest.mark.asyncio
    async def test_keyword_no_match(self, store: ChromaVectorStore):
        """无匹配关键词返回空"""
        items = [make_item("k1", "创建订单", "点击新建按钮创建订单")]
        await store.add_with_embeddings(items, [vec([1.0, 0.0, 0.0])])

        assert await store.search_by_keywords(["股票", "天气"], top_k=5) == []

    @pytest.mark.asyncio
    async def test_keyword_empty_input(self, store: ChromaVectorStore):
        """空关键词列表直接返回空，不报错"""
        assert await store.search_by_keywords([], top_k=5) == []
        assert await store.search_by_keywords(["", "  "], top_k=5) == []

    @pytest.mark.asyncio
    async def test_keyword_with_metadata_filter(self, store: ChromaVectorStore):
        """关键词检索可与元数据过滤组合"""
        items = [make_item("k1", "创建订单", "点击新建按钮创建订单")]
        await store.add_with_embeddings(items, [vec([1.0, 0.0, 0.0])])

        # type 是 page，应命中
        hit = await store.search_by_keywords(["创建"], top_k=5, filters={"type": "page"})
        assert len(hit) == 1

        # type 不匹配，应过滤掉
        miss = await store.search_by_keywords(["创建"], top_k=5, filters={"type": "button"})
        assert miss == []

    @pytest.mark.asyncio
    async def test_keyword_ordering_not_truncated_by_insert_order(
        self, store: ChromaVectorStore
    ):
        """回归：get 按存储序返回，top_k 截断会丢掉真正的命中卡

        历史现象：搜「体积」时 Chroma 按 card_id 字典序返回，
        目标卡排在 10 名之后被截掉。现在先放大召回，再按字段加权重排。
        """
        # 一批不含目标词、但 id 字典序更靠前的卡（模拟 adi-* 卡）
        noise = [
            make_item(f"a{i:02d}-noise", f"无关卡片{i}", "订单 打印 报表")
            for i in range(20)
        ]
        target = make_item("zz-target", "自定义报表", "报表取数可以选体积字段")
        await store.add_with_embeddings(
            noise + [target],
            [vec([1.0, 0.0, 0.0])] * (len(noise) + 1),
        )

        results = await store.search_by_keywords(["体积"], top_k=5)

        assert results, "目标卡被存储序截断"
        assert results[0].id == "zz-target"

    @pytest.mark.asyncio
    async def test_keyword_large_match_set_not_truncated(
        self, store: ChromaVectorStore
    ):
        """回归 2026-12-07：泛词命中集很大时，目标卡不能被 fetch limit 截掉。

        历史现象：「下单」这类泛词能命中几百条向量（多视角每卡 3+ 视图），
        旧的 fetch limit=50 只覆盖 24 张卡，真正相关的卡被挡在外面。
        修复：放大 fetch limit，先取足再按关键词覆盖数重排。
        """
        # 80 张卡都含泛词「下单」，模拟真实大命中集
        noise = [
            make_item(f"n{i:03d}", f"卡片{i}", "下单 流程 说明")
            for i in range(80)
        ]
        # 目标卡只含精确业务词，不含泛词
        target = make_item("target-anta", "安踏接口下单月结配置", "密钥认证 增值服务")
        await store.add_with_embeddings(
            noise + [target],
            [vec([1.0, 0.0, 0.0])] * (len(noise) + 1),
        )

        results = await store.search_by_keywords(
            ["下单", "密钥认证", "增值服务"], top_k=5
        )
        assert "target-anta" in [r.id for r in results], "目标卡被 fetch limit 截断"

    @pytest.mark.asyncio
    async def test_keyword_orders_by_field_weight(self, store: ChromaVectorStore):
        """同一关键词：标题命中 > 正文命中"""
        in_body = make_item("k-body", "其他说明", "体积在报表里配置")
        in_title = make_item("k-title", "体积怎么填", "在订单里填写")
        await store.add_with_embeddings(
            [in_body, in_title], [vec([1.0, 0.0, 0.0])] * 2
        )

        results = await store.search_by_keywords(["体积"], top_k=2)

        assert [r.id for r in results] == ["k-title", "k-body"]


class TestDeleteAndClear:
    """删除与清空测试"""

    @pytest.mark.asyncio
    async def test_delete(self, store: ChromaVectorStore):
        """按 id 删除"""
        items = [make_item("k1", "创建订单", "内容一"), make_item("k2", "删除订单", "内容二")]
        await store.add_with_embeddings(
            items,
            [vec([1.0, 0.0, 0.0]), vec([0.0, 1.0, 0.0])],
        )

        await store.delete(["k1"])
        assert await store.count() == 1

    @pytest.mark.asyncio
    async def test_clear(self, store: ChromaVectorStore):
        """清空后数量归零，且仍可继续写入"""
        items = [make_item("k1", "创建订单", "内容一")]
        await store.add_with_embeddings(items, [vec([1.0, 0.0, 0.0])])

        await store.clear()
        assert await store.count() == 0

        # 清空后可继续使用
        await store.add_with_embeddings(items, [vec([1.0, 0.0, 0.0])])
        assert await store.count() == 1


class TestMetadataToItem:
    """多视角 metadata → KnowledgeItem 的还原（回归：卡型映射不能静默退化）。"""

    @pytest.mark.parametrize("raw_type,expected", [
        ("task", KnowledgeType.PAGE),
        ("rule", KnowledgeType.MANUAL),
        ("flow", KnowledgeType.WORKFLOW),
        ("manual", KnowledgeType.MANUAL),
    ])
    def test_card_type_mapped(self, store: ChromaVectorStore, raw_type, expected):
        # 回归：旧写法 TYPE_MAP.get(raw, KnowledgeType(raw)) 会因默认参数
        # eager 求值对 "task" 抛 ValueError，导致所有视图记录退化为 MANUAL。
        item = store._metadata_to_item(
            "x#qa", {"card_id": "x", "type": raw_type, "title": "T"}, "text"
        )
        assert item.type == expected
        assert item.id == "x"

    def test_view_and_chunk_restored(self, store: ChromaVectorStore):
        item = store._metadata_to_item(
            "x#detail#c3",
            {"card_id": "x", "type": "flow", "title": "T", "view": "detail", "chunk_index": 3},
            "块文本",
        )
        assert item.id == "x"
        assert item.view == "detail"
        assert item.chunk_index == 3
