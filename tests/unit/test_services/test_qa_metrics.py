"""问答/检索埋点接线测试。

验证 ask() 确实产生指标，而不只是注册表本身可用。
"""

import pytest

from unittest.mock import AsyncMock, MagicMock

from src.domain.enums import AnswerStatus, QuestionCategory
from src.rag.pipeline import RAGPipeline, RAGResult
from src.services.qa_service import QAService
from src.shared import metrics

PA = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _clean():
    metrics.reset()
    yield
    metrics.reset()


def _service(mock_llm, mock_question_repo, rag_result):
    pipeline = MagicMock(spec=RAGPipeline)
    pipeline.query = AsyncMock(return_value=rag_result)
    return QAService(llm=mock_llm, rag_pipeline=pipeline, question_repo=mock_question_repo)


@PA
async def test_success_records_status_metric(mock_llm, mock_question_repo, sample_knowledge_items):
    docs = [d.model_copy(update={"relevance": 8.0}) for d in sample_knowledge_items]
    rag_result = RAGResult(
        question=MagicMock(), prompt="p", documents=docs,
        sources=["订单管理"], category=QuestionCategory.OPERATION_GUIDE,
    )
    mock_llm.generate = AsyncMock(return_value="点击新建按钮即可。")
    service = _service(mock_llm, mock_question_repo, rag_result)

    await service.ask("如何创建订单?", "conv_1")

    out = metrics.render_prometheus()
    assert 'sdt_qa_answers_total{status="success"} 1' in out
    assert "sdt_qa_seconds_count 1" in out


@PA
async def test_clarify_records_metrics(mock_llm, mock_question_repo):
    # 「这是什么报错」无截图 → 澄清分支，也应记录埋点
    rag_result = RAGResult(
        question=MagicMock(), prompt="", documents=[], sources=[],
        category=QuestionCategory.GENERAL,
    )
    service = _service(mock_llm, mock_question_repo, rag_result)

    await service.ask("这是什么报错", "conv_2")

    out = metrics.render_prometheus()
    assert "sdt_qa_answers_total" in out
    assert "sdt_qa_seconds_count 1" in out


@PA
async def test_llm_failure_counts_error_and_degrade(
    mock_llm, mock_question_repo, sample_knowledge_items,
):
    docs = [d.model_copy(update={"relevance": 8.0}) for d in sample_knowledge_items]
    rag_result = RAGResult(
        question=MagicMock(), prompt="p", documents=docs,
        sources=["订单管理"], category=QuestionCategory.OPERATION_GUIDE,
    )
    from src.domain.exceptions import LLMServiceError

    mock_llm.generate = AsyncMock(side_effect=LLMServiceError("down"))
    service = _service(mock_llm, mock_question_repo, rag_result)

    answer = await service.ask("如何创建订单?", "conv_3")

    # 降级回答仍为成功状态，同时 LLM 错误与降级计数各 +1
    assert answer.status == AnswerStatus.SUCCESS
    out = metrics.render_prometheus()
    assert 'sdt_llm_errors_total{stage="generate"} 1' in out
    assert "sdt_llm_degraded_total 1" in out
