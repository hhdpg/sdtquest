"""有效检索配置快照单测（#8）。

快照必须如实反映「生效值 vs 默认值」，尤其是被 .env/环境变量覆盖的阈值——
历史上出现过「以为改的是 0.48，线上实际 0.52」的排查成本。
"""

from src.shared import effective_config
from src.shared.effective_config import (
    describe_overrides,
    effective_retrieval_config,
)


def test_snapshot_reports_file_version():
    snap = effective_retrieval_config()
    assert snap["file"]["ok"] is True
    assert snap["file"]["version"] in snap["file"]["supported_versions"]
    assert snap["file"]["error"] == ""


def test_snapshot_includes_both_layers():
    snap = effective_retrieval_config()
    assert "RAG_DENSE_CONFIRM_THRESHOLD" in snap["vector_thresholds"]
    assert snap["keyword_layer"]["threshold"] > 0
    assert snap["keyword_layer"]["counts"]["domains"] > 0


def test_env_override_is_flagged(monkeypatch):
    """显式注入环境值后，快照应标记 env_overridden 并给出默认值。"""
    from src.config import Settings

    # 用「确实由环境注入」的实例替换模块级 settings，模拟 .env 覆盖效果
    fresh = Settings(_env_file=None, RAG_DENSE_CONFIRM_THRESHOLD=0.99)
    monkeypatch.setattr(effective_config, "settings", fresh)

    snap = effective_retrieval_config()
    info = snap["vector_thresholds"]["RAG_DENSE_CONFIRM_THRESHOLD"]
    assert info["value"] == 0.99
    assert info["env_overridden"] is True
    lines = describe_overrides(snap)
    assert any("RAG_DENSE_CONFIRM_THRESHOLD=0.99" in line for line in lines)


def test_unmodified_value_not_flagged():
    snap = effective_retrieval_config()
    # 与被覆盖无关的项不应误报
    info = snap["vector_thresholds"]["RAG_RERANK_CONFIRM_THRESHOLD"]
    if info["value"] == info["default"]:
        assert info["env_overridden"] is False
