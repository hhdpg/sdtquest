"""场景预设单测。

覆盖 #9：把「对话 provider + embedding provider」两个正交开关收成
「省心 / 高质 / 兜底」三个场景，并支持运行期一起切换。
"""

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from src.config import settings
from src.domain.exceptions import LLMServiceError
from src.llm.factory import PRESETS, LLMProviderManager


@pytest.fixture
def manager(monkeypatch):
    """真实 manager，但把 provider 构建换成轻量替身，避免连 Ollama/GLM。"""
    from src.llm import factory

    monkeypatch.setattr(
        factory, "build_bundle",
        lambda provider: factory.ProviderBundle(
            provider=provider,
            llm=object(),
            embedding=object(),
            collection=f"kb-{provider}",
            model=f"model-{provider}",
        ),
    )
    # 固定初始状态，不依赖本机 .env
    m = LLMProviderManager(default_provider="glm")
    m.embedding_provider = "local"
    return m


class TestPresetData:
    def test_three_presets_cover_orthogonal_combos(self):
        """三个预设应覆盖常用组合，且字段齐全。"""
        assert set(PRESETS) == {"省心", "高质", "兜底"}
        for spec in PRESETS.values():
            assert set(spec) == {"provider", "embedding_provider"}

    def test_current_preset_matches_state(self, manager):
        # 初始 glm + local → 高质
        assert manager.current_preset == "高质"
        manager.current = "local"
        assert manager.current_preset == "省心"
        manager.current = "glm"
        manager.embedding_provider = "glm"
        assert manager.current_preset == "兜底"

    def test_current_preset_empty_when_unmatched(self, manager):
        manager.current = "local"
        manager.embedding_provider = "glm"
        assert manager.current_preset == ""


class TestSwitchPreset:
    def test_switch_preset_changes_both(self, manager):
        manager.switch_preset("省心")
        assert (manager.current, manager.embedding_provider) == ("local", "local")
        manager.switch_preset("兜底")
        assert (manager.current, manager.embedding_provider) == ("glm", "glm")

    def test_switch_preset_unknown_raises(self, manager):
        with pytest.raises(LLMServiceError, match="未知场景"):
            manager.switch_preset("不存在的场景")

    def test_set_embedding_provider_validates(self, manager):
        with pytest.raises(LLMServiceError, match="不支持的 embedding provider"):
            manager.set_embedding_provider("openai")
        assert manager.embedding_provider == "local"  # 失败不改状态

    def test_collection_of_does_not_mutate(self, manager):
        manager.collection_of("glm")
        assert manager.embedding_provider == "local"


@pytest.fixture
def client(manager, monkeypatch):
    """只挂 llm 路由的 FastAPI，用 manager 夹具替换 app.state。"""
    from src.api.routes import llm as llm_route

    app = FastAPI()
    app.include_router(llm_route.router)
    app.state.provider_manager = manager

    # 索引探测走替身：三个集合都「有数据」，让可用性取决于 key/集合判定
    class _Store:
        def __init__(self, n: int) -> None:
            self.n = n

        def count(self, collection: str) -> int:
            return self.n

    monkeypatch.setattr(
        "src.rag.store_provider.get_store_provider", lambda: _Store(100),
    )
    monkeypatch.setattr(settings, "GLM_API_KEY", "test-key")
    return TestClient(app)


class TestPresetsRoute:
    def test_presets_lists_all_with_active(self, client):
        resp = client.get("/llm/presets")
        assert resp.status_code == 200
        data = resp.json()
        assert data["current"] == "高质"
        names = {p["name"] for p in data["presets"]}
        assert names == {"省心", "高质", "兜底"}
        active = [p for p in data["presets"] if p["active"]]
        assert len(active) == 1 and active[0]["name"] == "高质"
        for p in data["presets"]:
            assert p["collection"] and p["indexed"] == 100

    def test_presets_marks_glm_blocked_without_key(self, client, monkeypatch):
        monkeypatch.setattr(settings, "GLM_API_KEY", "")
        data = client.get("/llm/presets").json()
        by_name = {p["name"]: p for p in data["presets"]}
        assert by_name["省心"]["available"] is True
        assert by_name["高质"]["available"] is False
        assert by_name["兜底"]["available"] is False
        assert any("GLM_API_KEY" in b for b in by_name["高质"]["blockers"])


class TestSwitchRoute:
    def test_switch_by_preset_moves_both(self, client):
        resp = client.post("/llm/switch", json={"preset": "兜底"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["embedding_from"] == "local"
        assert body["embedding_to"] == "glm"
        assert body["to"] == "glm"
        assert body["preset"] == "兜底"
        # 再查状态确认已生效
        status = client.get("/llm/status").json()
        assert (status["provider"], status["embedding_provider"]) == ("glm", "glm")
        assert status["preset"] == "兜底"

    def test_switch_by_provider_keeps_embedding(self, client):
        resp = client.post("/llm/switch", json={"provider": "local"})
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["to"] == "local"
        assert body["embedding_to"] == "local"  # 原本就是 local，未变
        assert body["preset"] == "省心"

    def test_switch_rejects_both_and_neither(self, client):
        assert client.post("/llm/switch", json={}).status_code == 422
        assert client.post(
            "/llm/switch", json={"provider": "glm", "preset": "省心"},
        ).status_code == 422

    def test_switch_unknown_preset_400(self, client):
        resp = client.post("/llm/switch", json={"preset": "不存在"})
        assert resp.status_code == 400

    def test_switch_blocks_empty_target_collection(self, client, monkeypatch):
        """预设把 embedding 切到空集合时，应拒绝而不是切完检索落空。"""

        class _Empty:
            def count(self, collection: str) -> int:
                return 0

        monkeypatch.setattr(
            "src.rag.store_provider.get_store_provider", lambda: _Empty(),
        )
        resp = client.post("/llm/switch", json={"preset": "兜底"})
        assert resp.status_code == 409
        # 状态未被改变（仍是 glm + local）
        status = client.get("/llm/status").json()
        assert status["embedding_provider"] == "local"
