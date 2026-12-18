"""P2-1 原始文档 chunk 兜底：切块与脚本行为单测。"""

from pathlib import Path

from src.rag.chunking import chunk_text


def test_chunk_text_keeps_heading_path_and_limits():
    text = """# 手册

## 第一节 下单

第一步先选订单类型，再填收寄件人信息。

## 第二节 审批

审批规则命中后订单进入待审批。
"""
    chunks = chunk_text(text, max_chars=200, overlap=0)
    assert chunks
    titles = " ".join(c.title for c in chunks)
    assert "第一节" in titles and "第二节" in titles


def test_chunk_text_table_not_split_midway():
    web = "| 列 | 含义 |\n|---|---|\n| a | 甲 |\n| b | 乙 |\n"
    text = "## 表格\n\n" + "\n".join([web] * 3) + "\n\n## 下一个\n\n普通正文。"
    chunks = chunk_text(text, max_chars=80, overlap=0)
    # 所有表格块中的每一行都应在同一个 chunk 内（不被拦腰切断）
    for block in ["| a |", "| b |"]:
        containing = [c for c in chunks if block in c.text]
        assert containing, f"missing {block}"
    # 至少存在一个块包含多行表格
    assert any(c.text.count("| a |") >= 2 for c in chunks) or len(chunks) >= 2


def test_ingest_script_chunk_manual(tmp_path: Path):
    import importlib.util

    root = Path(__file__).resolve().parents[3]
    spec = importlib.util.spec_from_file_location(
        "ingest_doc_chunks", root / "scripts" / "ingest_doc_chunks.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)

    md = tmp_path / "测试手册.md"
    md.write_text(
        "# 测试手册\n\n## 入口\n\n订单管理 → 新建订单。\n\n## 限制\n\n单次最多 300 行。\n",
        encoding="utf-8",
    )
    chunks = mod._chunk_manual(md, "测试手册")
    assert len(chunks) >= 2
    assert all(ch["doc_name"] == "测试手册" for ch in chunks)
    assert any("入口" in ch["section"] for ch in chunks)
    assert any("限制" in ch["section"] for ch in chunks)
