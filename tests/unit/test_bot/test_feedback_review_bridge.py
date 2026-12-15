"""反馈 → 审核队列桥接单测。

覆盖：用户对回答标「没解决」时，BotHandler.enqueue_review_draft 应把
该问题送进补卡审核队列（DraftService.generate），且取不到记录时不报错。
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock


from src.bot.handler import BotHandler
from src.bot.sender import DingTalkMessageSender
from src.bot.session import SessionManager


def _sender() -> MagicMock:
    s = MagicMock(spec=DingTalkMessageSender)
    for m in ["send_text", "send_markdown", "send_thinking_hint",
              "send_error_message", "reply_markdown_via_webhook",
              "send_thinking_hint_via_webhook"]:
        setattr(s, m, AsyncMock(return_value="id"))
    return s


def _handler(qa_service, draft_service) -> BotHandler:
    return BotHandler(
        qa_service=qa_service,
        sender=_sender(),
        session_manager=SessionManager(),
        rate_limit_seconds=0,
        draft_service=draft_service,
    )


def test_enqueue_generates_draft_via_asyncio_run() -> None:
    """无事件循环（脚本/脚本线程）时走 asyncio.run 同步入队。"""
    qa = MagicMock()
    qa.question_repo.find_by_id = MagicMock(
        return_value=(MagicMock(text="怎么停用组织但按钮置灰"), MagicMock())
    )
    draft = MagicMock()
    calls = []

    async def _gen(items):
        calls.append(items)
        return 1

    draft.generate = _gen

    handler = _handler(qa, draft)
    handler.enqueue_review_draft("rec-1", reason="内容不完整")

    assert len(calls) == 1
    assert calls[0][0]["question"] == "怎么停用组织但按钮置灰"
    assert calls[0][0]["no_match_reason"] == "low_relevance"


def test_enqueue_with_running_loop_schedules(monkeypatch) -> None:
    qa = MagicMock()
    qa.question_repo.find_by_id = MagicMock(
        return_value=(MagicMock(text="怎么停用组织但按钮置灰"), MagicMock())
    )
    draft = MagicMock()
    draft.generate = AsyncMock(return_value=1)

    handler = _handler(qa, draft)

    created = []
    monkeypatch.setattr(
        "asyncio.create_task", lambda coro: created.append(coro) or MagicMock(),
    )

    async def _run():
        handler.enqueue_review_draft("rec-2", reason="答非所问")

    asyncio.run(_run())
    assert created, "应在运行中的循环里 create_task 入队"
    # 清理未 await 的协程
    for c in created:
        c.close()


def test_enqueue_missing_record_noop() -> None:
    qa = MagicMock()
    qa.question_repo.find_by_id = MagicMock(return_value=None)
    draft = MagicMock()
    draft.generate = AsyncMock(return_value=1)

    handler = _handler(qa, draft)
    # 取不到记录 → 直接返回，不调用 generate
    handler.enqueue_review_draft("rec-missing")
    draft.generate.assert_not_called()


def test_enqueue_without_draft_service_noop() -> None:
    qa = MagicMock()
    handler = _handler(qa, None)
    # 没有 draft_service 时不应报错
    handler.enqueue_review_draft("rec-1")


def test_capture_feedback_case_writes_eval_sample(tmp_path, monkeypatch) -> None:
    """用户反馈 → 评测样本（#27）：负反馈落 needs_gold，正反馈用 trace 首卡标 gold。"""
    from types import SimpleNamespace

    from src.config import settings
    from src.services.eval_cases import FeedbackEvalStore

    db = tmp_path / "rq.db"
    monkeypatch.setattr(settings, "REVIEW_QUEUE_DB_PATH", str(db))

    answer = SimpleNamespace(
        text="进入订单页新建",
        retrieval_trace={"prompt_cards": ["order-task-create"]},
    )
    qa = MagicMock()
    qa.question_repo.find_by_id = MagicMock(
        return_value=(SimpleNamespace(text="怎么下单"), answer)
    )
    handler = _handler(qa, MagicMock())

    handler.capture_feedback_case("rec-1", "resolved")
    handler.capture_feedback_case("rec-2", "useless", reason="内容不完整")

    store = FeedbackEvalStore(db)
    assert store.get_by_record("rec-1")["gold_card"] == "order-task-create"
    assert store.get_by_record("rec-2")["status"] == "needs_gold"


def test_capture_feedback_case_swallows_errors() -> None:
    """评测库异常不得影响反馈主流程。"""
    qa = MagicMock()
    qa.question_repo.find_by_id = MagicMock(side_effect=RuntimeError("db down"))
    handler = _handler(qa, MagicMock())
    handler.capture_feedback_case("rec-1", "useless")  # 不应抛出
