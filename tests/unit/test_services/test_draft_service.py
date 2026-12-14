"""DraftService 骨架草稿生成单测。"""

import asyncio

import pytest
import yaml

from src.infrastructure.review_queue import ReviewQueue
from src.services.draft_service import DraftService


class FakeLLM:
    async def generate(self, prompt, options=None, model=None) -> str:
        return (
            '{"anchors": ["物流跟踪", "查快递", "运单进度"], '
            '"patterns": ["怎么查物流", "快递到哪了", "运单号怎么查"]}'
        )


class BrokenLLM:
    async def generate(self, prompt, options=None, model=None) -> str:
        raise RuntimeError("model down")


@pytest.fixture
def queue(tmp_path) -> ReviewQueue:
    return ReviewQueue(tmp_path / "rq.db")


def _run(coro):
    return asyncio.run(coro)


def _parse(yaml_text: str) -> dict:
    stripped = "\n".join(
        line for line in yaml_text.splitlines() if not line.lstrip().startswith("#")
    )
    return yaml.safe_load(stripped)


def test_generate_skeleton_has_placeholders(queue) -> None:
    svc = DraftService(queue, llm_client=FakeLLM(), cards_dir=None)
    created = _run(svc.generate([{"question": "怎么查物流", "count": 3}]))
    assert created == 1

    d = queue.list_pending()[0]
    data = _parse(d["yaml_content"])
    # 事实字段必须是占位符，模型不得编内容
    assert "【待补" in data["one_liner"]
    assert "【待补" in data["body"]
    # 安全结构字段应已生成
    assert data["type"] == "faq"
    assert len(data["anchors"]) >= 1


def test_llm_failure_falls_back(queue) -> None:
    svc = DraftService(queue, llm_client=BrokenLLM(), cards_dir=None)
    created = _run(svc.generate([{"question": "怎么查物流"}]))
    assert created == 1
    data = _parse(queue.list_pending()[0]["yaml_content"])
    # 兜底时至少把原问题当锚点
    assert "怎么查物流" in data["anchors"]


def test_duplicate_question_not_regenerated(queue) -> None:
    svc = DraftService(queue, llm_client=FakeLLM(), cards_dir=None)
    items = [{"question": "怎么查物流"}]
    assert _run(svc.generate(items)) == 1
    assert _run(svc.generate(items)) == 0


def test_rejected_question_not_regenerated(queue) -> None:
    svc = DraftService(queue, llm_client=FakeLLM(), cards_dir=None)
    items = [{"question": "怎么查物流"}]
    _run(svc.generate(items))
    d = queue.list_pending()[0]
    queue.set_status(d["draft_id"], "rejected", reject_reason="非业务问题")
    assert _run(svc.generate(items)) == 0


def test_short_question_skipped(queue) -> None:
    svc = DraftService(queue, llm_client=FakeLLM(), cards_dir=None)
    assert _run(svc.generate([{"question": "啊"}])) == 0


def test_no_cards_dir_new_mode(queue) -> None:
    svc = DraftService(queue, llm_client=FakeLLM(), cards_dir=None)
    _run(svc.generate([{"question": "怎么查物流"}]))
    assert queue.list_pending()[0]["mode"] == "new"


def test_limit_respected(queue) -> None:
    svc = DraftService(queue, llm_client=FakeLLM(), cards_dir=None)
    items = [{"question": f"第{i}个完全不同的问题"} for i in range(5)]
    assert _run(svc.generate(items, limit=2)) == 2


class RecordingLLM:
    """记录自己被调用次数的假客户端，用于验证 provider 是否被切换。"""

    def __init__(self, name: str) -> None:
        self.name = name
        self.calls = 0

    async def generate(self, prompt, options=None, model=None) -> str:
        self.calls += 1
        return '{"anchors": ["物流跟踪"], "patterns": ["怎么查物流"]}'


class SwitchableManager:
    """模拟 LLMProviderManager：current 切换后 llm 属性返回不同客户端。"""

    def __init__(self, first: RecordingLLM, second: RecordingLLM) -> None:
        self.current = "first"
        self._map = {"first": first, "second": second}

    @property
    def llm(self) -> RecordingLLM:
        return self._map[self.current]


def test_draft_service_follows_provider_switch(queue) -> None:
    """#7 回归：运行期切换 provider 后，补卡草稿必须用新客户端。"""
    first = RecordingLLM("first")
    second = RecordingLLM("second")
    manager = SwitchableManager(first, second)
    svc = DraftService(queue, cards_dir=None, provider_manager=manager)

    _run(svc.generate([{"question": "怎么查物流"}]))
    assert (first.calls, second.calls) == (1, 0)

    manager.current = "second"
    _run(svc.generate([{"question": "怎么查运费"}]))
    assert (first.calls, second.calls) == (1, 1), "切换后仍用了旧 provider"


def test_draft_service_uses_llm_client_when_no_manager(queue) -> None:
    """无 manager 时仍使用注入的固定客户端（单测/独立使用场景）。"""
    svc = DraftService(queue, llm_client=FakeLLM(), cards_dir=None)
    created = _run(svc.generate([{"question": "怎么查物流"}]))
    assert created == 1


def test_draft_service_no_llm_at_all(queue) -> None:
    """既无 manager 也无固定客户端时，走兜底且不崩溃。"""
    svc = DraftService(queue, llm_client=None, cards_dir=None)
    created = _run(svc.generate([{"question": "怎么查物流"}]))
    assert created == 1
    data = _parse(queue.list_pending()[0]["yaml_content"])
    assert "怎么查物流" in data["anchors"]
