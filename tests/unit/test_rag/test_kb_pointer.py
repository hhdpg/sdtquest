"""知识库 blue-green 集合指针单测。"""

import json

from src.rag import kb_pointer


def test_versioned_name_valid() -> None:
    name = kb_pointer.versioned_name("knowledge_base", "20261209_1430")
    assert name == "knowledge_base__v20261209_1430"


def test_versioned_name_sanitizes() -> None:
    # 冒号/空格等非法字符要转成下划线，且首字符合法
    name = kb_pointer.versioned_name("knowledge_base", "2026-12-09 14:30")
    assert " " not in name and ":" not in name
    assert name[0].isalnum()


def test_read_pointer_missing_returns_empty(tmp_path) -> None:
    assert kb_pointer.read_pointer(tmp_path / "nope.json") == {}


def test_set_and_read_pointer_atomic(tmp_path) -> None:
    p = tmp_path / "active.json"
    kb_pointer.set_active_collection("local", "kb__v1", path=p)
    kb_pointer.set_active_collection("glm", "kb_glm__v1", path=p)
    data = json.loads(p.read_text(encoding="utf-8"))
    assert data == {"local": "kb__v1", "glm": "kb_glm__v1"}
    # 无残留临时文件
    assert not list(tmp_path.glob("*.tmp*"))


def test_set_preserves_other_providers(tmp_path) -> None:
    p = tmp_path / "active.json"
    kb_pointer.set_active_collection("local", "kb__v1", path=p)
    kb_pointer.set_active_collection("glm", "kb_glm__v1", path=p)
    # 只改 local，glm 保留
    kb_pointer.set_active_collection("local", "kb__v2", path=p)
    data = kb_pointer.read_pointer(p)
    assert data["local"] == "kb__v2"
    assert data["glm"] == "kb_glm__v1"


def test_active_collection_fallback(tmp_path) -> None:
    # 指针缺失 → 回退默认名
    got = kb_pointer.active_collection("local", "knowledge_base", path=tmp_path / "none.json")
    assert got == "knowledge_base"


def test_active_collection_reads_pointer(tmp_path) -> None:
    p = tmp_path / "active.json"
    kb_pointer.set_active_collection("local", "kb__v9", path=p)
    assert kb_pointer.active_collection("local", "knowledge_base", path=p) == "kb__v9"


def test_corrupt_pointer_falls_back(tmp_path) -> None:
    p = tmp_path / "active.json"
    p.write_text("{not json", encoding="utf-8")
    assert kb_pointer.read_pointer(p) == {}
    assert kb_pointer.active_collection("local", "knowledge_base", path=p) == "knowledge_base"
