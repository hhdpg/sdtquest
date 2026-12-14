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
