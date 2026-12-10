"""kb_admin 集合清理单测（重点：活跃/默认集合保护）。"""

import chromadb
import pytest
from chromadb.config import Settings as ChromaSettings

from src.rag.store_provider import reset_store_provider
from src.services import kb_admin


@pytest.fixture
def store(tmp_path, monkeypatch):
    """临时 Chroma 目录 + 隔离的指针文件。"""
    path = str(tmp_path / "chroma")
    monkeypatch.setattr(kb_admin.settings, "CHROMA_PERSIST_DIR", path)
    monkeypatch.setattr(kb_admin.settings, "CHROMA_COLLECTION", "knowledge_base")
    monkeypatch.setattr(kb_admin.settings, "CHROMA_COLLECTION_GLM", "knowledge_base_glm")
    reset_store_provider()  # 目录按测试隔离，清缓存的旧 provider
    # 指针隔离到临时目录
    from src.rag import kb_pointer
    monkeypatch.setattr(kb_pointer, "DEFAULT_POINTER_PATH", tmp_path / "active_kb.json")

    client = chromadb.PersistentClient(
        path=path, settings=ChromaSettings(anonymized_telemetry=False, allow_reset=True),
    )
    for name in ("knowledge_base", "knowledge_base__v1", "knowledge_base__v2", "knowledge_base_glm"):
        client.get_or_create_collection(name, metadata={"hnsw:space": "cosine"})
    return path


def test_list_flags_active_default_deletable(store) -> None:
    """切到版本化后：默认 knowledge_base 不再活跃 → 可删；活跃版本受保护。"""
    from src.rag import kb_pointer
    kb_pointer.set_active_collection("local", "knowledge_base__v2")

    items = {it["collection"]: it for it in kb_admin.list_collections()}
    assert items["knowledge_base__v2"]["active"] is True
    assert items["knowledge_base__v2"]["deletable"] is False
    # 默认名但已非活跃 → 可删（这正是「删过期版本」要的）
    assert items["knowledge_base"]["default"] is True
    assert items["knowledge_base"]["active"] is False
    assert items["knowledge_base"]["deletable"] is True
    assert items["knowledge_base__v1"]["deletable"] is True


def test_no_pointer_default_is_active(store) -> None:
    """从没切过版本（无指针）：默认集合算活跃，不可删，避免删光。"""
    items = {it["collection"]: it for it in kb_admin.list_collections()}
    assert items["knowledge_base"]["active"] is True
    assert items["knowledge_base"]["deletable"] is False
    # 非默认的其它集合此时仍可删
    assert items["knowledge_base__v1"]["deletable"] is True


def test_delete_skips_active(store) -> None:
    from src.rag import kb_pointer
    kb_pointer.set_active_collection("local", "knowledge_base__v2")

    result = kb_admin.delete_collections(
        ["knowledge_base__v1", "knowledge_base__v2", "knowledge_base"],
    )
    # v1 与旧默认 knowledge_base 都可删；活跃 v2 跳过
    assert set(result["deleted"]) == {"knowledge_base__v1", "knowledge_base"}
    skipped = {s["collection"]: s["reason"] for s in result["skipped"]}
    assert "活跃" in skipped["knowledge_base__v2"]

    remaining = set(kb_admin._provider().list_collections())
    assert "knowledge_base__v2" in remaining
    assert "knowledge_base__v1" not in remaining
    assert "knowledge_base" not in remaining


def test_delete_nonexistent_skipped(store) -> None:
    result = kb_admin.delete_collections(["no_such_collection"])
    assert result["deleted"] == []
    assert result["skipped"][0]["reason"] == "不存在"
