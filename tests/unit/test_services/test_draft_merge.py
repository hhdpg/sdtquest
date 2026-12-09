"""DraftService 相似草稿合并单测。"""

import asyncio
import tempfile

import pytest

from src.infrastructure.review_queue import ReviewQueue
from src.services.draft_service import DraftService


class SemanticEmbedding:
    """假 embedding：语义相近的问题返回相近向量。"""

    def __init__(self, table: dict[str, list[float]]):
        self.table = table

    async def embed_documents(self, texts):
        return [self.table.get(t, [0.0, 0.0, 1.0]) for t in texts]


@pytest.fixture
def queue() -> ReviewQueue:
    d = tempfile.mkdtemp()
    return ReviewQueue(f"{d}/rq.db")


def _run(coro):
    return asyncio.run(coro)


def test_similar_questions_merge_into_one_draft(queue) -> None:
    emb = SemanticEmbedding({
        "如何新建订单": [1.0, 0.0, 0.0],
        "怎么新建订单": [0.98, 0.19, 0.0],
        "别的完全不相干的问题": [0.0, 1.0, 0.0],
    })
    svc = DraftService(queue, llm_client=None, cards_dir=None, embedding_service=emb)

    # 第一条：新建草稿
    n1 = _run(svc.generate([{"question": "如何新建订单", "count": 2}]))
    assert n1 == 1
    assert len(queue.list_pending()) == 1

    # 第二条：语义相似 → 应并入，不新建
    n2 = _run(svc.generate([{"question": "怎么新建订单", "count": 3}]))
    assert n2 == 0
    pending = queue.list_pending()
    assert len(pending) == 1                 # 仍然只有一条
    assert pending[0]["count"] == 5          # 频次累加 2+3
    assert "怎么新建订单" in pending[0]["yaml_content"]


def test_dissimilar_questions_not_merged(queue) -> None:
    emb = SemanticEmbedding({
        "如何新建订单": [1.0, 0.0, 0.0],
        "月结卡号怎么验证": [0.0, 1.0, 0.0],
    })
    svc = DraftService(queue, llm_client=None, cards_dir=None, embedding_service=emb)
    _run(svc.generate([{"question": "如何新建订单"}]))
    _run(svc.generate([{"question": "月结卡号怎么验证"}]))
    assert len(queue.list_pending()) == 2    # 不相似，各自成草稿


def test_identical_text_merges(queue) -> None:
    svc = DraftService(queue, llm_client=None, cards_dir=None, embedding_service=None)
    _run(svc.generate([{"question": "如何新建订单", "count": 1}]))
    _run(svc.generate([{"question": "如何新建订单", "count": 1}]))
    pending = queue.list_pending()
    assert len(pending) == 1
    assert pending[0]["count"] == 2


def test_embedding_failure_falls_back_to_overlap(queue) -> None:
    class Broken:
        async def embed_documents(self, texts):
            raise RuntimeError("down")

    svc = DraftService(queue, llm_client=None, cards_dir=None, embedding_service=Broken())
    _run(svc.generate([{"question": "如何新建订单", "count": 1}]))
    # embedding 挂了也不应崩；关键词重合高的应仍并入
    n = _run(svc.generate([{"question": "如何新建订单啊", "count": 1}]))
    assert len(queue.list_pending()) == 1
    assert n == 0
