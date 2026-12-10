"""资料链接映射测试。"""

from types import SimpleNamespace

from src.services import source_links


def _doc(source_file: str, relevance: float = 0.0) -> SimpleNamespace:
    return SimpleNamespace(source_file=source_file, relevance=relevance)


class TestDocsForItem:
    """单个卡片的 source_file 解析"""

    def test_matches_name_with_chapter(self):
        links = source_links.docs_for_item(
            "顺店通-面客资料库/顺店通操作手册-1202（含供应链服务）.docx#18 库存中心"
        )
        assert len(links) == 1
        assert links[0][0] == "顺店通操作手册-1202（含供应链服务）"
        assert links[0][1].startswith("https://sf-alidocs.dingtalk.com/i/nodes/")

    def test_matches_alias(self):
        links = source_links.docs_for_item(
            "顺店通-面客资料库/顺店通操作手册-1202.docx#2.2 角色管理"
        )
        assert len(links) == 1

    def test_code_repo_not_linked(self):
        assert source_links.docs_for_item(
            "eps-store-core-fenew/src/pages/sdtOrder/newOrder.vue"
        ) == []

    def test_empty(self):
        assert source_links.docs_for_item("") == []


class TestReferenceLinks:
    """按卡片顺序取前 N 条"""

    def test_limit_and_dedupe(self):
        docs = [
            _doc("顺店通-面客资料库/顺店通操作手册-1202（含供应链服务）.docx#a", 10.0),
            _doc("顺店通-面客资料库/顺店通操作手册-1202.docx#b", 5.0),
            _doc("顺店通-面客资料库/顺店通常见问题集-客服.docx#c", 3.0),
        ]
        links = source_links.reference_links(docs, limit=2)
        assert len(links) == 2
        assert links[0]["name"] == "顺店通操作手册-1202（含供应链服务）"
        assert links[1]["name"] == "顺店通常见问题集-客服"

    def test_skips_unmapped_then_continues(self):
        docs = [
            _doc("eps-store-core-united-store-be/knowledge/business/order.md", 9.0),
            _doc("顺店通-面客资料库/顺店通常见问题集-客服.docx#Q", 5.0),
        ]
        links = source_links.reference_links(docs, limit=2)
        assert [lk["name"] for lk in links] == ["顺店通常见问题集-客服"]

    def test_ignores_related_expansion_cards(self):
        """related 扩展的补充卡（relevance=0）不进链接，避免跑题"""
        docs = [
            _doc("顺店通-面客资料库/顺店通操作手册-1202（含供应链服务）.docx#18", 48.9),
            _doc("eps-store-core-fenew/src/pages/sdtOrder/printLog/index.vue", 0.0),
            _doc("顺店通-面客资料库/顺店通定价表20260320.xlsx", 0.0),
        ]
        links = source_links.reference_links(docs, limit=2)
        assert [lk["name"] for lk in links] == ["顺店通操作手册-1202（含供应链服务）"]

    def test_no_confirmed_falls_back_to_head(self):
        docs = [_doc("顺店通-面客资料库/顺店通常见问题集-客服.docx#Q", 0.0)]
        links = source_links.reference_links(docs, limit=2)
        assert [lk["name"] for lk in links] == ["顺店通常见问题集-客服"]

    def test_empty(self):
        assert source_links.reference_links([], limit=2) == []


class TestFormatReferenceMarkdown:
    """Markdown 渲染"""

    def test_renders_clickable_links(self):
        text = source_links.format_reference_markdown([
            {"name": "手册A", "url": "https://example.com/a"},
            {"name": "手册B", "url": "https://example.com/b"},
        ])
        assert "📎 参考资料" in text
        assert "[手册A](https://example.com/a)" in text
        assert "[手册B](https://example.com/b)" in text

    def test_empty_returns_blank(self):
        assert source_links.format_reference_markdown([]) == ""
