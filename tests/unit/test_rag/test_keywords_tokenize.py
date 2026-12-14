"""keywords.tokenize 单测（#12：查询与文档共用分词）。"""

from src.rag.keywords import extract_keywords, tokenize


def test_latin_and_digits_kept_whole():
    toks = tokenize("Excel 导出 appId 123")
    assert "Excel" in toks
    assert "appId" in toks
    assert "123" in toks


def test_chinese_short_segment_whole_and_ngrams():
    toks = tokenize("下单")
    assert "下单" in toks  # ≤4 字整段保留


def test_chinese_long_segment_windows():
    toks = tokenize("创建订单流程")
    # 4/3/2 字窗口都应出现
    assert "创建订单" in toks
    assert "订单流" in toks


def test_tokenize_keeps_duplicates_for_tf():
    """多个中文片段各自产 token；不受跨片段去重影响。"""
    toks = tokenize("订单 订单")
    # 每个「订单」片段整段保留一次；窗口长度不短于片段时不再重复整段
    assert toks.count("订单") == 2


def test_tokenize_empty():
    assert tokenize("") == []


def test_extract_keywords_uses_same_tokens():
    """extract_keywords = tokenize + 去重/排序/折叠/截断。"""
    kws = extract_keywords("如何创建订单")
    assert "创建订单" in kws
    assert "创建" not in kws  # 被包含关系折叠


def test_extract_keywords_latin():
    assert "Excel" in extract_keywords("Excel 报表怎么导出")
