"""keywords 模块单测（从 HybridRetriever 抽出的纯函数）。"""

from src.rag.keywords import (
    count_exact_sparse_hits,
    extract_keywords,
    fold_contained,
    is_meaningful_keyword,
    keyword_priority,
)


class _Item:
    def __init__(self, title="", content="", one_liner=""):
        self.title = title
        self.content = content
        self.one_liner = one_liner


def test_extract_basic_chinese():
    kws = extract_keywords("如何创建订单")
    # 停用词「如何」被滤掉，保留业务词
    assert "如何" not in kws
    assert any(k in kws for k in ("创建", "订单", "创建订单"))


def test_extract_keeps_latin_and_digits():
    kws = extract_keywords("Excel 报表导出 500 条")
    assert "Excel" in kws
    assert "500" in kws


def test_extract_empty():
    assert extract_keywords("") == []


def test_extract_respects_limit(monkeypatch):
    from src.config import settings

    monkeypatch.setattr(settings, "RAG_SPARSE_MAX_KEYWORDS", 3)
    kws = extract_keywords("客户反馈从昨天开始小程序一直加载中打不开")
    assert len(kws) <= 3


def test_fold_contained_drops_substrings():
    folded = fold_contained(["接口下单", "接口下", "接口", "下单"])
    assert folded == ["接口下单"]


def test_fold_contained_keeps_distinct():
    # 共享前缀但互不包含，不能合并
    folded = fold_contained(["批量下单", "批量导入"])
    assert folded == ["批量下单", "批量导入"]


def test_meaningful_keyword_filters_stopwords():
    assert is_meaningful_keyword("如何") is False
    assert is_meaningful_keyword("x") is False
    assert is_meaningful_keyword("黑名单") is True
    assert is_meaningful_keyword("appId") is True


def test_keyword_priority_orders_by_length_first():
    # 同类别内，长词优先
    assert keyword_priority("创建订单") < keyword_priority("创建")
    # 英文/数字术语优先于普通中文
    assert keyword_priority("appId") < keyword_priority("订单")


def test_count_exact_sparse_hits():
    items = [_Item(title="批量下单异常", content="ibatis BatchExecutorException")]
    assert count_exact_sparse_hits("ibatis BatchExecutorException 报错", items) >= 1
    assert count_exact_sparse_hits("订单 管理", items) == 0
    assert count_exact_sparse_hits("anything", []) == 0
