"""文档摄入（src.services.doc_ingest）单测。

覆盖 #24 的核心约定：
    · 清洗/伪标题提升/分节；目录、封面整节丢弃；
    · 卡型推断与草稿素材构造（one_liner 必须留占位符，不许机器写答案）；
    · 大小/格式/空内容/扫描版 PDF 的明确报错；
    · 上传会话持久化、过期清理。
"""

import json

import pytest

from src.services import doc_ingest as di


SAMPLE_MD = """# 订单管理手册

## 一、新建订单

在订单管理页点击新建订单，填写收件人、寄件人、物品信息后提交。
系统会校验地址与月结卡号，校验通过即生成运单号。

## 二、批量导入

准备好模板后上传，导入失败时按报错逐行修正。
注意：一次最多导入 500 行，超出请拆分。

## 三、常见问题

为什么提示地址不规范？地址需包含省市区与街道门牌号。
"""


def test_clean_markdown_strips_noise():
    raw = "正文第一行\n\n第 3 页 共 9 页\n\n------\n\n内部资料 禁止外传\n结尾"
    cleaned = di.clean_markdown(raw)
    assert "第 3 页" not in cleaned
    assert "内部资料" not in cleaned
    assert "正文第一行" in cleaned and "结尾" in cleaned


def test_promote_pseudo_headings():
    text = "一、新建订单\n\n步骤说明\n\n1.1 填写信息\n\n更多说明"
    out = di.promote_pseudo_headings(text)
    assert "# 新建订单" in out
    assert "## 填写信息" in out


def test_split_by_sections_keeps_content():
    sections = di.split_by_sections(SAMPLE_MD, "手册", max_chars=200, min_chars=20)
    titles = " ".join(t for t, _ in sections)
    assert "新建订单" in titles
    assert "常见问题" in titles


def test_section_body_strips_own_heading():
    """节正文不重复携带自身标题行（标题已进 title），且分节不因短正文合并。"""
    sections = di.split_by_sections(SAMPLE_MD, "手册", max_chars=700, min_chars=20)
    for title, content in sections:
        assert not content.lstrip().startswith("#"), title
    titles = [t for t, _ in sections]
    # 三个二级小节必须各自成节：合并会把「新建订单」和「常见问题」揉成一张卡
    assert len(titles) == 3
    new_order = next(c for t, c in sections if "新建订单" in t)
    assert new_order.startswith("在订单管理页点击新建订单")


def test_droppable_sections():
    assert di.is_droppable_section("目录", "短内容")
    assert di.is_droppable_section("修订记录", "x" * 100)
    assert di.is_droppable_section("封面", "版权所有 未经授权禁止复制")
    assert not di.is_droppable_section("新建订单", "正常业务内容" * 20)


def test_suggest_type_priority():
    assert di.suggest_type("常见问题 > 为什么提示地址不规范") == "trouble"
    assert di.suggest_type("第三章 流程 > 审批流程") == "flow"
    assert di.suggest_type("字段说明") == "glossary"
    assert di.suggest_type("注意事项与限制") == "rule"
    assert di.suggest_type("新建订单") == "task"


def test_build_draft_keeps_placeholder_answer():
    sec = di.Section(index=0, title="手册 > 新建订单", text="正文内容" * 30,
                     suggested_type="task")
    card = di.build_draft(sec, filename="手册.docx", module="订单", owner="01415465")
    assert card["card_id"].startswith("order-")
    assert card["title"] == "新建订单"
    assert card["module"] == "订单"
    # 文件名已在前面单独出现，来源路径不再重复它
    assert card["source_ref"] == ["手册.docx#新建订单"]
    # 关键边界：机器不得代写业务结论
    assert "【待补" in card["one_liner"]
    assert card["owner"] == "01415465"
    assert len(card["body"]) <= 800


def test_build_draft_strips_section_numbering():
    sec = di.Section(index=0, title="手册 > 第二章 > 二、批量导入订单", text="正文" * 40)
    card = di.build_draft(sec, filename="手册.docx", module="订单")
    assert card["title"] == "批量导入订单"
    assert card["source_ref"] == ["手册.docx#第二章 > 批量导入订单"]


def test_build_draft_large_section_sinks_to_detail():
    long_text = "长流程步骤说明。" * 200  # 1400 字
    sec = di.Section(index=0, title="长流程", text=long_text)
    card = di.build_draft(sec, filename="x.md")
    assert len(card["body"]) == 800
    assert card["detail"] == long_text
    assert card["module"] == "待定"


def test_parse_text_upload(tmp_path):
    parsed = di.parse_document(
        "手册.md", SAMPLE_MD.encode("utf-8"), keep_dir=tmp_path,
    )
    assert parsed.filename == "手册.md"
    assert parsed.sections
    assert parsed.char_count > 0
    # 会话已落盘，二次读取可还原
    restored = di.load_parsed(parsed.upload_id, keep_dir=tmp_path)
    assert restored is not None
    assert [s.title for s in restored.sections] == [s.title for s in parsed.sections]
    assert (tmp_path / parsed.upload_id / "source").exists()


def test_parse_gbk_text(tmp_path):
    raw = (
        "一、新建订单\n\n"
        "在订单管理页点击新建订单，填写收件人、寄件人、物品信息后提交。"
        "系统会校验地址与月结卡号，校验通过即生成运单号。"
        "批量下单需先配置业务类型与成本类型。"
    ).encode("gb18030")
    parsed = di.parse_document("老手册.txt", raw, keep_dir=tmp_path)
    assert parsed.sections
    assert "新建订单" in parsed.sections[0].title


def test_parse_rejects_bad_ext():
    with pytest.raises(di.DocIngestError, match="不支持的文件类型"):
        di.parse_document("a.exe", b"x")


def test_parse_rejects_oversize():
    with pytest.raises(di.DocIngestError, match="过大"):
        di.parse_document("a.md", b"x" * (2 * 1024 * 1024), max_mb=1)


def test_parse_rejects_empty():
    with pytest.raises(di.DocIngestError, match="为空"):
        di.parse_document("a.md", b"")


def test_parse_rejects_contentless_doc(tmp_path):
    with pytest.raises(di.DocIngestError, match="没有解析出可用的章节"):
        di.parse_document("cover.txt", "# 目录\n\n版权所有".encode("utf-8"), keep_dir=tmp_path)


def test_purge_old(tmp_path):
    old = tmp_path / ("a" * 32)
    old.mkdir()
    (old / "sections.json").write_text("{}", encoding="utf-8")
    import os
    import time

    past = time.time() - 30 * 86400
    os.utime(old, (past, past))
    fresh = tmp_path / ("b" * 32)
    fresh.mkdir()
    (fresh / "sections.json").write_text(json.dumps({"sections": []}), encoding="utf-8")
    removed = di.purge_old(tmp_path, days=7)
    assert removed == 1
    assert not old.exists() and fresh.exists()


def test_load_parsed_rejects_bad_id(tmp_path):
    assert di.load_parsed("../../etc/passwd", keep_dir=tmp_path) is None
    assert di.load_parsed("missing", keep_dir=tmp_path) is None


def test_sanitize_filename():
    assert di.sanitize_filename("a/b:c*d") == "a_b_c_d"
    assert di.sanitize_filename("   ") == "untitled"
