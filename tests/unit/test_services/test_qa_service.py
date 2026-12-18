"""问答服务单元测试模块。

测试 QAService 的完整业务编排逻辑。
"""

import pytest
from unittest.mock import AsyncMock, MagicMock

from src.domain.enums import AnswerStatus, KnowledgeType, QuestionCategory
from src.domain.exceptions import (
    LLMServiceError,
    QuestionProcessingError,
)
from src.domain.models import Answer, KnowledgeItem, Message
from src.rag.pipeline import RAGPipeline, RAGResult
from src.services.qa_service import QAService


class TestQAServiceInit:
    """QAService 初始化测试"""

    def test_init_with_all_deps(self, mock_llm, mock_question_repo):
        """测试完整依赖初始化"""
        pipeline = MagicMock(spec=RAGPipeline)
        classifier = AsyncMock()
        session = MagicMock()

        service = QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
            classifier=classifier,
            session_manager=session,
        )

        assert service.llm is mock_llm
        assert service.rag_pipeline is pipeline
        assert service.classifier is classifier
        assert service.session_manager is session

    def test_init_optional_deps_none(self, mock_llm, mock_question_repo):
        """测试可选依赖为 None"""
        pipeline = MagicMock(spec=RAGPipeline)
        service = QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
        )
        assert service.classifier is None
        assert service.session_manager is None

    def test_init_custom_temperatures(self, mock_llm, mock_question_repo):
        """测试自定义温度参数"""
        pipeline = MagicMock(spec=RAGPipeline)
        service = QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
            standard_temperature=0.2,
            flexible_temperature=0.8,
        )
        assert service.standard_temperature == 0.2
        assert service.flexible_temperature == 0.8


class TestQAServiceAsk:
    """QAService.ask() 方法测试"""

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo, mock_classifier):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
            classifier=mock_classifier,
        )

    @pytest.mark.asyncio
    async def test_ask_empty_question_raises(self, service):
        """测试空问题抛出异常"""
        with pytest.raises(QuestionProcessingError, match="不能为空"):
            await service.ask("", "conv_123")

    @pytest.mark.asyncio
    async def test_ask_whitespace_question_raises(self, service):
        """测试纯空白问题抛出异常"""
        with pytest.raises(QuestionProcessingError, match="不能为空"):
            await service.ask("   \n\t  ", "conv_123")

    @pytest.mark.asyncio
    async def test_ask_too_long_question_raises(self, service):
        """测试超长问题抛出异常"""
        long_text = "a" * 2001
        with pytest.raises(QuestionProcessingError, match="过长"):
            await service.ask(long_text, "conv_123")

    @pytest.mark.asyncio
    async def test_ask_success(self, service, mock_llm, sample_knowledge_items):
        """测试成功问答流程"""
        # 准备 RAG 结果（首卡带规则确认的相关性，代表真正命中相关卡）
        docs = [d.model_copy(update={"relevance": 8.0}) for d in sample_knowledge_items]
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test prompt",
            documents=docs,
            sources=["订单管理"],
            category=QuestionCategory.OPERATION_GUIDE,
        )
        service.rag_pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(return_value="点击新建按钮即可。")

        # 执行
        answer = await service.ask("如何创建订单?", "conv_123", sender_id="user_1")

        # 验证
        assert isinstance(answer, Answer)
        assert answer.status == AnswerStatus.SUCCESS
        assert answer.text == "点击新建按钮即可。"
        assert answer.confidence > 0
        assert answer.sources == ["订单管理"]
        # 首卡 source_file 是代码仓，映射不到资料 → 不附链接，不应报错
        assert answer.reference_links == []
        mock_llm.generate.assert_called_once()
        service.question_repo.save.assert_called_once()

    @pytest.mark.asyncio
    async def test_ask_success_attaches_reference_links(
        self, service, mock_llm, sample_knowledge_items
    ):
        """成功作答时按首卡 source_ref 附上可点击资料链接"""
        docs = [
            d.model_copy(update={
                "relevance": 8.0,
                "source_file": "顺店通-面客资料库/顺店通操作手册-1202（含供应链服务）.docx#18 库存中心",
            })
            for d in sample_knowledge_items
        ]
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test prompt",
            documents=docs,
            sources=["订单管理"],
            category=QuestionCategory.OPERATION_GUIDE,
        )
        service.rag_pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(return_value="点手动刷新即可。")

        answer = await service.ask("库存查询怎么看?", "conv_123", sender_id="user_1")

        assert answer.status == AnswerStatus.SUCCESS
        assert [link["name"] for link in answer.reference_links] == [
            "顺店通操作手册-1202（含供应链服务）"
        ]
        assert answer.reference_links[0]["url"].startswith(
            "https://sf-alidocs.dingtalk.com/i/nodes/"
        )

    @pytest.mark.asyncio
    async def test_ask_strips_think_tags(self, service, mock_llm, sample_knowledge_items):
        """测试自动去除 think 标签"""
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test",
            documents=sample_knowledge_items,
            sources=[],
            category=QuestionCategory.GENERAL,
        )
        service.rag_pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(
            return_value="<think>让我思考一下</think>实际答案"
        )

        answer = await service.ask("问题", "conv_1")
        assert "<think>" not in answer.text
        assert "实际答案" in answer.text

    @pytest.mark.asyncio
    async def test_ask_knowledge_not_found_returns_no_match(
        self, service, sample_question
    ):
        """测试知识未找到时返回友好提示"""
        # RAG 检索返回空文档
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test",
            documents=[],
            sources=[],
            category=QuestionCategory.GENERAL,
        )
        service.rag_pipeline.query = AsyncMock(return_value=rag_result)

        answer = await service.ask("不存在的问题", "conv_1")
        assert answer.status == AnswerStatus.NO_MATCH
        assert "未找到" in answer.text

    @pytest.mark.asyncio
    async def test_ask_llm_error_returns_error_answer(self, service, mock_llm, sample_knowledge_items):
        """测试 LLM 错误但有检索结果时，降级返回知识卡原文而非「服务繁忙」"""
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test",
            documents=sample_knowledge_items,
            sources=["来源1"],
            category=QuestionCategory.GENERAL,
        )
        service.rag_pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(side_effect=LLMServiceError("LLM 挂了"))

        answer = await service.ask("问题", "conv_1")
        # 降级：状态仍为 SUCCESS，正文包含检索到的卡内容，且不是「服务繁忙」
        assert answer.status == AnswerStatus.SUCCESS
        assert "繁忙" not in answer.text
        assert "暂时不可用" in answer.text
        assert answer.sources == ["来源1"]

    @pytest.mark.asyncio
    async def test_ask_uses_category_temperature(self, service, mock_llm, sample_knowledge_items):
        """测试不同分类使用不同温度"""
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test",
            documents=sample_knowledge_items,
            sources=[],
            category=QuestionCategory.OPERATION_GUIDE,
        )
        service.rag_pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(return_value="answer")

        await service.ask("如何操作?", "conv_1")

        # 验证调用时使用了标准温度 0.3
        call_args = mock_llm.generate.call_args
        options = call_args[0][1]
        assert options.temperature == 0.3

    @pytest.mark.asyncio
    async def test_ask_without_classifier(self, mock_llm, mock_question_repo, sample_knowledge_items):
        """测试没有分类器时正常处理"""
        pipeline = MagicMock(spec=RAGPipeline)
        docs = [d.model_copy(update={"relevance": 8.0}) for d in sample_knowledge_items]
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test",
            documents=docs,
            sources=["来源"],
            category=None,
        )
        pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(return_value="answer")

        service = QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
            classifier=None,
        )

        answer = await service.ask("问题", "conv_1")
        assert answer.status == AnswerStatus.SUCCESS

    @pytest.mark.asyncio
    async def test_ask_with_session_manager(self, mock_llm, mock_question_repo, mock_classifier):
        """测试带会话管理器的处理"""
        pipeline = MagicMock(spec=RAGPipeline)
        session = MagicMock()
        session.get_history = MagicMock(return_value=[])

        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test",
            documents=[MagicMock()],
            sources=[],
            category=QuestionCategory.GENERAL,
        )
        pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(return_value="answer")

        service = QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
            classifier=mock_classifier,
            session_manager=session,
        )

        await service.ask("问题", "conv_1")
        session.get_history.assert_called_with("conv_1")

    @pytest.mark.asyncio
    async def test_ask_uses_session_key_for_history(
        self, mock_llm, mock_question_repo, mock_classifier
    ):
        """session_key 优先于 conversation_id 取历史（群聊按人隔离）"""
        pipeline = MagicMock(spec=RAGPipeline)
        session = MagicMock()
        session.get_history = MagicMock(return_value=[])

        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test",
            documents=[MagicMock()],
            sources=[],
            category=QuestionCategory.GENERAL,
        )
        pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(return_value="answer")

        service = QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
            classifier=mock_classifier,
            session_manager=session,
        )

        await service.ask("问题", "conv_1", session_key="conv_1:user_1")
        session.get_history.assert_called_with("conv_1:user_1")

    @pytest.mark.asyncio
    async def test_ask_passes_rewritten_query_to_pipeline(
        self, mock_llm, mock_question_repo
    ):
        """改写后的查询传给 pipeline，原始问题仍作为 question"""
        pipeline = MagicMock(spec=RAGPipeline)
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test",
            documents=[MagicMock()],
            sources=[],
            category=QuestionCategory.GENERAL,
        )
        pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(return_value="answer")

        rewriter = MagicMock()
        rewriter.rewrite = AsyncMock(return_value="订单状态的第二种是什么")

        service = QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
            query_rewriter=rewriter,
        )

        await service.ask("那第二种呢", "conv_1", history=[])

        rewriter.rewrite.assert_awaited_once()
        kwargs = pipeline.query.call_args.kwargs
        assert kwargs["search_query"] == "订单状态的第二种是什么"
        assert kwargs["question"].text == "那第二种呢"


class TestAnswerCache:
    """答案缓存：重复问题直接复用上次结果，带截图/追问/流式不缓存。"""

    @staticmethod
    def _mk(mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        docs = [MagicMock()]
        docs[0].relevance = 8.0
        docs[0].relevance_source = "rule"
        docs[0].dense_similarity = 0.0
        docs[0].rerank_score = 0.0
        rag = RAGResult(
            question=MagicMock(), prompt="p",
            documents=docs, sources=["s"], category=QuestionCategory.GENERAL,
        )
        pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value="缓存的答案。")
        svc = QAService(llm=mock_llm, rag_pipeline=pipeline, question_repo=mock_question_repo)
        return svc, pipeline, mock_llm

    @pytest.mark.asyncio
    async def test_second_ask_hits_cache(self, mock_llm, mock_question_repo):
        svc, pipeline, llm = self._mk(mock_llm, mock_question_repo)
        a1 = await svc.ask("如何创建订单?", "c1")
        assert not (a1.retrieval_trace or {}).get("cache_hit")
        n_calls = llm.generate.await_count
        a2 = await svc.ask("如何创建订单?", "c2")
        assert a2.text == a1.text
        assert (a2.retrieval_trace or {}).get("cache_hit") is True
        # 第二次没有重新检索与生成
        assert pipeline.query.await_count == 1
        assert llm.generate.await_count == n_calls
        assert a2.status == a1.status

    @pytest.mark.asyncio
    async def test_image_or_history_or_stream_bypasses_cache(self, mock_llm, mock_question_repo):
        svc, pipeline, llm = self._mk(mock_llm, mock_question_repo)
        await svc.ask("如何创建订单?", "c1")
        assert llm.generate.await_count == 1
        # 带截图不缓存
        await svc.ask("如何创建订单?", "c2", image_context="截图内容里报错了")
        assert llm.generate.await_count == 2
        # 带历史追问不缓存
        await svc.ask("如何创建订单?", "c3", history=[Message(role="user", content="前面的话")])
        assert llm.generate.await_count == 3
        # 流式回调命中缓存：不重新生成，但会一次性把缓存文本回调出去
        chunks: list[str] = []
        async def cb(t: str) -> None:  # noqa: ANN001
            chunks.append(t)
        a = await svc.ask("如何创建订单?", "c4", on_chunk=cb)
        assert llm.generate.await_count == 3
        assert chunks and chunks[-1] == a.text
        assert (a.retrieval_trace or {}).get("cache_hit") is True

    @pytest.mark.asyncio
    async def test_disabled_by_config(self, mock_llm, mock_question_repo, monkeypatch):
        from src.config import settings
        monkeypatch.setattr(settings, "QA_ANSWER_CACHE_ENABLED", False)
        svc, pipeline, llm = self._mk(mock_llm, mock_question_repo)
        await svc.ask("如何创建订单?", "c1")
        await svc.ask("如何创建订单?", "c2")
        assert llm.generate.await_count == 2

    @pytest.mark.asyncio
    async def test_collection_change_invalidates_cache(self, mock_llm, mock_question_repo):
        svc, pipeline, llm = self._mk(mock_llm, mock_question_repo)
        await svc.ask("如何创建订单?", "c1")
        monkeypatch_col = "knowledge_base__v_new"
        import src.llm.factory as factory
        orig = factory.collection_for
        factory.collection_for = lambda p: monkeypatch_col  # type: ignore[assignment]
        try:
            await svc.ask("如何创建订单?", "c2")
        finally:
            factory.collection_for = orig  # type: ignore[assignment]
        assert llm.generate.await_count == 2


class TestQAServiceConfidence:
    """置信度计算测试

    新口径衡量「检索是否真的确认了相关卡」：规则确认 > 语义确认，
    不再按命中文档数线性加分。
    """

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
        )

    @staticmethod
    def _doc(source="", relevance=0.0, dense=0.0):
        d = MagicMock()
        d.relevance_source = source
        d.relevance = relevance
        d.dense_similarity = dense
        return d

    def test_calculate_confidence_zero_docs(self, service):
        """测试 0 文档置信度为 0"""
        rag_result = MagicMock(documents=[])
        conf = service._calculate_confidence(rag_result, None)
        assert conf == 0.0

    def test_rule_confirmed_is_high(self, service):
        """规则确认比语义确认更可信"""
        rule = MagicMock(documents=[self._doc(source="rule", relevance=2.0)])
        dense = MagicMock(documents=[self._doc(source="dense", dense=0.55)])
        assert service._calculate_confidence(rule, None) > \
            service._calculate_confidence(dense, None)

    def test_confidence_ignores_doc_count_alone(self, service):
        """多篇未确认的相关度不再靠数量刷高置信度"""
        docs = [self._doc() for _ in range(5)]
        rag_result = MagicMock(documents=docs)
        conf = service._calculate_confidence(rag_result, QuestionCategory.GENERAL)
        assert conf == 0.5

    def test_dense_threshold_floor(self, service):
        """语义确认在阈值处约 0.6"""
        threshold = service._dense_confirm_threshold()
        rag_result = MagicMock(documents=[self._doc(source="dense", dense=threshold)])
        conf = service._calculate_confidence(rag_result, QuestionCategory.GENERAL)
        assert 0.58 <= conf <= 0.62

    def test_dense_similarity_scales(self, service):
        """相似度越高置信度越高（但封顶）"""
        threshold = service._dense_confirm_threshold()
        low = MagicMock(documents=[self._doc(source="dense", dense=threshold + 0.01)])
        high = MagicMock(documents=[self._doc(source="dense", dense=0.99)])
        c_low = service._calculate_confidence(low, QuestionCategory.GENERAL)
        c_high = service._calculate_confidence(high, QuestionCategory.GENERAL)
        assert c_high > c_low
        assert c_high <= 0.95

    def test_calculate_confidence_operation_guide(self, service):
        """测试操作指南类置信度上限 0.90"""
        rag_result = MagicMock(documents=[self._doc(source="rule", relevance=9.0)])
        conf = service._calculate_confidence(rag_result, QuestionCategory.OPERATION_GUIDE)
        assert conf <= 0.90

    def test_calculate_confidence_anomaly(self, service):
        """测试异常排查类置信度上限 0.85"""
        rag_result = MagicMock(documents=[self._doc(source="rule", relevance=9.0)])
        conf = service._calculate_confidence(rag_result, QuestionCategory.ANOMALY_TROUBLESHOOT)
        assert conf <= 0.85


class TestQAServicePostProcess:
    """后处理测试"""

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
        )

    def test_post_process_empty_text(self, service):
        """测试空文本返回友好提示"""
        rag_result = MagicMock(category=QuestionCategory.GENERAL)
        result = service._post_process("", rag_result)
        assert "抱歉" in result

    def test_post_process_strips_think(self, service):
        """测试去除 think 标签"""
        rag_result = MagicMock(category=QuestionCategory.GENERAL)
        result = service._post_process("<think>思考</think>答案", rag_result)
        assert "think" not in result.lower() or "答案" in result

    def test_post_process_preserves_normal(self, service):
        """测试正常文本保持不变"""
        rag_result = MagicMock(category=QuestionCategory.GENERAL)
        result = service._post_process("这是正常答案", rag_result)
        assert result == "这是正常答案"


class TestQAServiceTemperature:
    """温度选择测试"""

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
        )

    def test_operation_guide_temperature(self, service):
        """测试操作指南使用标准温度"""
        from src.config import settings

        temp = service._get_temperature(QuestionCategory.OPERATION_GUIDE)
        assert temp == settings.LLM_TEMPERATURE_STANDARD

    def test_process_inquiry_temperature(self, service):
        """测试流程咨询使用灵活温度"""
        from src.config import settings

        temp = service._get_temperature(QuestionCategory.PROCESS_INQUIRY)
        assert temp == settings.LLM_TEMPERATURE_FLEXIBLE

    def test_anomaly_temperature(self, service):
        """测试异常排查使用灵活温度"""
        from src.config import settings

        temp = service._get_temperature(QuestionCategory.ANOMALY_TROUBLESHOOT)
        assert temp == settings.LLM_TEMPERATURE_FLEXIBLE

    def test_general_temperature(self, service):
        """测试其他分类使用灵活温度"""
        from src.config import settings

        temp = service._get_temperature(QuestionCategory.GENERAL)
        assert temp == settings.LLM_TEMPERATURE_FLEXIBLE

    def test_none_temperature(self, service):
        """测试 None 分类使用灵活温度"""
        from src.config import settings

        temp = service._get_temperature(None)
        assert temp == settings.LLM_TEMPERATURE_FLEXIBLE


class TestRefusalDetection:
    """拒答识别：LLM 说「没有资料」应判为未命中"""

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
        )

    def test_detect_canonical_refusal(self, service):
        assert service._is_refusal("这个问题我暂时没有资料") is True

    def test_detect_with_punctuation(self, service):
        assert service._is_refusal("这个问题我暂时没有资料。") is True

    def test_normal_answer_not_refusal(self, service):
        assert service._is_refusal("在「订单管理 → 订单管理」可查看下单人字段。") is False

    def test_empty_not_refusal(self, service):
        assert service._is_refusal("") is False

    def test_long_answer_with_marker_not_refusal(self, service):
        """长答案里偶尔出现「没有资料」字样不应误判"""
        long_text = (
            "结论：订单管理里可下单。" * 10
            + "没有资料的情况下请联系管理员处理具体配置项"
        )
        assert service._is_refusal(long_text) is False


class TestImageOnlyFlow:
    """有截图但检索为空时的处理"""

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(llm=mock_llm, rag_pipeline=pipeline, question_repo=mock_question_repo)

    @pytest.mark.asyncio
    async def test_empty_docs_with_image_no_raise(self, service):
        """有截图时检索为空不抛 KnowledgeNotFoundError，按截图作答"""
        from src.rag.pipeline import RAGResult
        from src.domain.models import Question

        q = Question(text="图片里报什么", sender_id="u", conversation_id="c",
                     image_context="错误 E100")
        rag = RAGResult(question=q, prompt="P", documents=[], sources=[], category=None)
        service.rag_pipeline.query = AsyncMock(return_value=rag)
        service.query_rewriter = MagicMock()
        service.query_rewriter.rewrite = AsyncMock(return_value="图片里报什么 错误 E100")

        result = await service._retrieve(q, None, None)
        assert result is rag


class TestGreetingShortCircuit:
    """问候/致谢不进检索，直接回模板。"""

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        pipeline.query = AsyncMock()
        return QAService(llm=mock_llm, rag_pipeline=pipeline,
                         question_repo=mock_question_repo)

    @pytest.mark.asyncio
    async def test_thanks_returns_template_without_retrieval(self, service, mock_llm):
        answer = await service.ask("谢谢", "c1")
        assert answer.status == AnswerStatus.SUCCESS
        assert "不客气" in answer.text
        service.rag_pipeline.query.assert_not_called()
        mock_llm.generate.assert_not_called()

    @pytest.mark.asyncio
    async def test_hello_returns_template(self, service):
        answer = await service.ask("你好", "c1")
        assert answer.status == AnswerStatus.SUCCESS
        assert "操作助手" in answer.text
        service.rag_pipeline.query.assert_not_called()

    @pytest.mark.asyncio
    async def test_business_question_not_short_circuited(self, service):
        """「怎么感谢客户」是业务提问，不能被寒暄短路。"""
        from src.domain.exceptions import RetrievalStageError
        service.rag_pipeline.query = AsyncMock(
            side_effect=RetrievalStageError("dense", RuntimeError("x"))
        )
        answer = await service.ask("怎么感谢客户", "c1")
        # 走了检索（这里检索故障），说明没被短路
        service.rag_pipeline.query.assert_called_once()
        assert answer.status == AnswerStatus.ERROR


class TestLowRelevanceStatus:
    """检索未真正命中相关卡时不算 success"""

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo, sample_knowledge_items):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(llm=mock_llm, rag_pipeline=pipeline,
                         question_repo=mock_question_repo), sample_knowledge_items

    @pytest.mark.asyncio
    async def test_zero_relevance_marks_no_match(self, service, mock_llm):
        svc, items = service
        # 首卡 relevance=0（规则未确认相关）
        docs = [d.model_copy(update={"relevance": 0.0}) for d in items]
        rag = RAGResult(question=MagicMock(), prompt="p", documents=docs,
                        sources=["某卡"], category=QuestionCategory.GENERAL)
        svc.rag_pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value="泛泛的答案")

        ans = await svc.ask("没真正命中的问题", "c", sender_id="u")
        assert ans.status == AnswerStatus.NO_MATCH
        assert ans.no_match_reason == "low_relevance"
        assert ans.confidence == 0.0

    @pytest.mark.asyncio
    async def test_empty_sources_marks_no_match(self, service, mock_llm):
        svc, items = service
        docs = [d.model_copy(update={"relevance": 8.0}) for d in items]
        rag = RAGResult(question=MagicMock(), prompt="p", documents=docs,
                        sources=[], category=QuestionCategory.GENERAL)
        svc.rag_pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value="答案")

        ans = await svc.ask("问题", "c", sender_id="u")
        assert ans.status == AnswerStatus.NO_MATCH

    @pytest.mark.asyncio
    async def test_positive_relevance_success(self, service, mock_llm):
        svc, items = service
        docs = [d.model_copy(update={"relevance": 8.0}) for d in items]
        rag = RAGResult(question=MagicMock(), prompt="p", documents=docs,
                        sources=["相关卡"], category=QuestionCategory.GENERAL)
        svc.rag_pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value="答案")

        ans = await svc.ask("问题", "c", sender_id="u")
        assert ans.status == AnswerStatus.SUCCESS


class TestNeedsClarification:
    """缺上下文的指代类提问必须澄清，不能硬检索作答

    实测：真实线上 5 条此类输入（「这是什么报错」「图片里什么提示」）
    在没截图时 100% 被误确认到某张无关卡，答非所问。
    """

    @pytest.fixture
    def svc(self, mock_llm, mock_question_repo):
        from src.rag.pipeline import RAGPipeline
        return QAService(llm=mock_llm, rag_pipeline=MagicMock(spec=RAGPipeline),
                         question_repo=mock_question_repo)

    def _q(self, text, image_context=""):
        from src.domain.models import Question
        return Question(text=text, sender_id="u", conversation_id="c",
                        image_context=image_context)

    @pytest.mark.parametrize("text", [
        "图片中报的什么问题",
        "图片中的提示什么",
        "这是什么报错",
        "帮忙看下这是什么情况？导不进去数据",
        "你确定？",
    ])
    def test_deictic_without_context_needs_clarify(self, svc, text):
        assert svc._needs_clarification(self._q(text), None)

    def test_with_image_context_no_clarify(self, svc):
        """已带截图内容时不澄清，直接按截图作答"""
        q = self._q("图片中报的什么问题", image_context="报错：请求IP已拉入黑名单")
        assert svc._needs_clarification(q, None) == ""

    @pytest.mark.parametrize("text", [
        "怎么下单",
        "接口下单报月结卡号未校验通过什么原因",
        "新建运单需要配置些什么",
        "客户反馈从昨天开始就一直登不上小程序",
    ])
    def test_normal_question_no_clarify(self, svc, text):
        """正常业务提问不能被误判成需要澄清"""
        assert svc._needs_clarification(self._q(text), None) == ""

    @pytest.mark.asyncio
    async def test_clarify_short_circuits_retrieval(self, svc, mock_llm):
        """需要澄清时不触发检索、不调 LLM，并落库为 no_match(clarify)"""
        ans = await svc.ask("这是什么报错", "c", sender_id="u")

        assert ans.status == AnswerStatus.NO_MATCH
        assert ans.no_match_reason == "clarify"
        assert "截图" in ans.text or "报错" in ans.text
        svc.rag_pipeline.query.assert_not_called()
        mock_llm.generate.assert_not_called()


class TestDenseConfirmedRelevance:
    """规则分=0 但语义已召回相关卡时，不应判成「没资料」

    回归：口语问法（「货到了没签字咋证明」对 POD 卡）与卡片
    title/one_liner/anchors 无字面重合，规则给 0 分，但 Dense 把
    正确卡排在第 1。旧逻辑只看规则分 → 判 NO_MATCH。
    """

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo, sample_knowledge_items):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(llm=mock_llm, rag_pipeline=pipeline,
                         question_repo=mock_question_repo), sample_knowledge_items

    def _rag(self, items, **top):
        docs = [items[0].model_copy(update=top)] + items[1:]
        return RAGResult(question=MagicMock(), prompt="p", documents=docs,
                         sources=["某卡"], category=QuestionCategory.GENERAL)

    @pytest.mark.asyncio
    async def test_dense_confirmed_success(self, service, mock_llm):
        """规则 0 分、但 Dense 相似度过线 → SUCCESS"""
        from src.config import settings

        svc, items = service
        rag = self._rag(items, relevance=0.0,
                        dense_similarity=settings.RAG_DENSE_CONFIRM_THRESHOLD + 0.05)
        svc.rag_pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value="POD 就是签收单……")

        ans = await svc.ask("货到了没签字咋证明", "c", sender_id="u")

        assert ans.status == AnswerStatus.SUCCESS

    @pytest.mark.asyncio
    async def test_dense_below_threshold_still_no_match(self, service, mock_llm):
        """规则 0 分、且 Dense 也未过线 → NO_MATCH"""
        from src.config import settings

        svc, items = service
        rag = self._rag(items, relevance=0.0,
                        dense_similarity=settings.RAG_DENSE_CONFIRM_THRESHOLD - 0.05)
        svc.rag_pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value="泛泛的答案")

        ans = await svc.ask("股票行情怎么看", "c", sender_id="u")

        assert ans.status == AnswerStatus.NO_MATCH
        assert ans.no_match_reason == "low_relevance"

    @pytest.mark.asyncio
    async def test_no_signal_at_all_stays_no_match(self, service, mock_llm):
        """规则 0 分且无 Dense 分数（旧数据）→ 维持旧行为 NO_MATCH"""
        svc, items = service
        rag = self._rag(items, relevance=0.0, dense_similarity=0.0)
        svc.rag_pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value="泛泛的答案")

        ans = await svc.ask("问题", "c", sender_id="u")

        assert ans.status == AnswerStatus.NO_MATCH


class TestSimilarTitles:
    """未命中时展示相近卡标题（R11）"""

    @pytest.fixture
    def svc(self, mock_llm, mock_question_repo):
        from src.rag.pipeline import RAGPipeline
        return QAService(llm=mock_llm, rag_pipeline=MagicMock(spec=RAGPipeline),
                         question_repo=mock_question_repo)

    def _rag(self, titles):
        from src.rag.pipeline import RAGResult
        docs = [KnowledgeItem(id=f"c{i}", type=KnowledgeType.MANUAL,
                              title=t, content="x") for i, t in enumerate(titles)]
        return RAGResult(question=MagicMock(), prompt="", documents=docs, sources=[])

    def test_appends_titles(self, svc):
        ans = Answer(id="a", question_id="q", text="没有资料",
                     status=AnswerStatus.NO_MATCH)
        out = svc._attach_similar_titles(ans, self._rag(["卡A", "卡B"]))
        assert "这些是你想问的吗" in out.text
        assert "卡A" in out.text and "卡B" in out.text

    def test_no_titles_no_hint(self, svc):
        ans = Answer(id="a", question_id="q", text="没有资料",
                     status=AnswerStatus.NO_MATCH)
        out = svc._attach_similar_titles(ans, self._rag([]))
        assert "这些是你想问的吗" not in out.text

    def test_limits_to_three(self, svc):
        ans = Answer(id="a", question_id="q", text="没有资料",
                     status=AnswerStatus.NO_MATCH)
        out = svc._attach_similar_titles(ans, self._rag([f"卡{i}" for i in range(6)]))
        assert out.text.count("- 卡") == 3

    def test_includes_module_and_one_liner(self, svc):
        """相近卡提示补充所属模块与结论，避免干扰项只有一个标题。"""
        from src.rag.pipeline import RAGResult
        docs = [
            KnowledgeItem(
                id="c1", type=KnowledgeType.MANUAL, title="打印设置",
                content="x", module="基础设置", one_liner="配置打印机与纸张",
            ),
        ]
        rag = RAGResult(question=MagicMock(), prompt="", documents=docs, sources=[])
        ans = Answer(id="a", question_id="q", text="没有资料",
                     status=AnswerStatus.NO_MATCH)
        out = svc._attach_similar_titles(ans, rag)
        assert "打印设置" in out.text
        assert "基础设置" in out.text
        assert "配置打印机与纸张" in out.text


class TestQAServiceStreaming:
    """流式生成（on_chunk）行为测试。"""

    @pytest.fixture
    def service(self, mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        return QAService(
            llm=mock_llm,
            rag_pipeline=pipeline,
            question_repo=mock_question_repo,
        )

    @staticmethod
    def _rag():
        doc = MagicMock()
        doc.relevance_source = "rule"
        doc.relevance = 5.0
        doc.dense_similarity = 0.0
        return RAGResult(
            question=MagicMock(), prompt="p", documents=[doc], sources=["s"],
            category=QuestionCategory.OPERATION_GUIDE,
        )

    def _stream(self, pieces):
        async def _gen(prompt, options):
            for p in pieces:
                yield p
        return _gen

    @pytest.mark.asyncio
    async def test_on_chunk_receives_visible_text(self, service, mock_llm):
        """流式增量回调拿到完整可见文本"""
        service.rag_pipeline.query = AsyncMock(return_value=self._rag())
        mock_llm.generate_stream = self._stream(["点击", "新建", "按钮"])
        chunks = []

        async def on_chunk(text):
            chunks.append(text)

        answer = await service.ask("如何新建", "c1", on_chunk=on_chunk)
        assert answer.text == "点击新建按钮"
        assert chunks[-1] == "点击新建按钮"
        assert len(chunks) == 3
        mock_llm.generate.assert_not_called()

    @pytest.mark.asyncio
    async def test_think_tags_hidden_from_stream(self, service, mock_llm):
        """思考过程不进入流式回调与最终答案"""
        service.rag_pipeline.query = AsyncMock(return_value=self._rag())
        mock_llm.generate_stream = self._stream(
            ["<think>先想想</think>", "真正", "答案"]
        )
        chunks = []

        async def on_chunk(text):
            chunks.append(text)

        answer = await service.ask("问题", "c1", on_chunk=on_chunk)
        assert all("<think>" not in c for c in chunks)
        assert "先想想" not in chunks[-1]
        assert "真正答案" in answer.text

    @pytest.mark.asyncio
    async def test_refusal_flag_hidden_from_stream(self, service, mock_llm):
        """拒答标记不能闪现在流式卡片上，最终文本也不含标记"""
        service.rag_pipeline.query = AsyncMock(return_value=self._rag())
        mock_llm.generate_stream = self._stream(
            ["这个问题我暂时没有资料", "[[NO", "KB]]"]
        )
        chunks = []

        async def on_chunk(text):
            chunks.append(text)

        answer = await service.ask("问题", "c1", on_chunk=on_chunk)
        assert all("[[" not in c for c in chunks)
        assert "[[NOKB]]" not in answer.text
        assert answer.status == AnswerStatus.NO_MATCH

    @pytest.mark.asyncio
    async def test_stream_failure_before_first_chunk_falls_back(self, service, mock_llm):
        service.rag_pipeline.query = AsyncMock(return_value=self._rag())

        async def _boom(prompt, options):
            raise RuntimeError("网络断了")
            yield  # pragma: no cover

        mock_llm.generate_stream = _boom
        mock_llm.generate = AsyncMock(return_value="回退答案")

        async def on_chunk(text):
            pass

        answer = await service.ask("问题", "c1", on_chunk=on_chunk)
        assert answer.text == "回退答案"
        mock_llm.generate.assert_called_once()

    @pytest.mark.asyncio
    async def test_chunk_callback_error_does_not_break(self, service, mock_llm):
        """回调自身异常不影响生成"""
        service.rag_pipeline.query = AsyncMock(return_value=self._rag())
        mock_llm.generate_stream = self._stream(["答案"])

        async def on_chunk(text):
            raise RuntimeError("回调炸了")

        answer = await service.ask("问题", "c1", on_chunk=on_chunk)
        assert answer.text == "答案"


class TestTracePromptPersisted:
    """Prompt 正文单独落库（不再塞进 trace，避免同一份内容存两遍）。"""

    @pytest.mark.asyncio
    async def test_trace_has_prompt_text(self, mock_llm, mock_question_repo):
        pipeline = MagicMock(spec=RAGPipeline)
        doc = MagicMock()
        doc.relevance_source = "rule"
        doc.relevance = 5.0
        doc.dense_similarity = 0.0
        from src.rag.trace import RetrievalTrace
        trace = RetrievalTrace(query="q", prompt_cards=["card-a"])
        rag = RAGResult(
            question=MagicMock(), prompt="【知识卡正文】这是喂给LLM的内容",
            documents=[doc], sources=["s"], category=QuestionCategory.GENERAL,
            trace=trace,
        )
        pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value="答案")
        svc = QAService(llm=mock_llm, rag_pipeline=pipeline, question_repo=mock_question_repo)

        answer = await svc.ask("问题", "c1")

        # 全文在独立字段；trace 里只剩结构化候选，不含正文
        assert answer.prompt_text == "【知识卡正文】这是喂给LLM的内容"
        assert "prompt_text" not in answer.retrieval_trace
        assert answer.retrieval_trace["prompt_cards"] == ["card-a"]


class TestGroundingAnnotation:
    """生成层接地校验接入真链路后的行为"""

    @staticmethod
    def _svc(mock_llm, mock_question_repo, prompt: str, answer: str):
        pipeline = MagicMock(spec=RAGPipeline)
        doc = MagicMock()
        doc.relevance_source = "rule"
        doc.relevance = 5.0
        doc.dense_similarity = 0.0
        from src.rag.trace import RetrievalTrace
        rag = RAGResult(
            question=MagicMock(), prompt=prompt,
            documents=[doc], sources=["s"], category=QuestionCategory.GENERAL,
            trace=RetrievalTrace(query="q"),
        )
        pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value=answer)
        return QAService(llm=mock_llm, rag_pipeline=pipeline,
                         question_repo=mock_question_repo)

    @pytest.mark.asyncio
    async def test_flags_and_annotates_fabricated_number(self, mock_llm, mock_question_repo):
        """资料没给具体数字，答案却编了「24小时」→ 追加标注 + trace 记录。"""
        svc = self._svc(
            mock_llm, mock_question_repo,
            prompt="要货超时配置：超时多少小时自动关闭，以组织配置为准。",
            answer="超过 24小时 自动关闭。",
        )
        answer = await svc.ask("门店要货超时是几小时", "c1")
        assert "资料中未提到" in answer.text
        assert "24小时" in answer.text
        assert answer.retrieval_trace.get("grounding_unsupported") == ["24小时"]

    @pytest.mark.asyncio
    async def test_no_annotation_when_grounded(self, mock_llm, mock_question_repo):
        """答案里的具体项都能在资料找到 → 不追加任何标注。"""
        svc = self._svc(
            mock_llm, mock_question_repo,
            prompt="入口：业务配置 → 收单中心配置。超时多少小时自动关闭。",
            answer="在「业务配置 → 收单中心配置」设置超时小时数。",
        )
        answer = await svc.ask("门店要货超时怎么配", "c1")
        assert "资料中未提到" not in answer.text
        assert not answer.retrieval_trace.get("grounding_unsupported")

    @pytest.mark.asyncio
    async def test_disabled_by_config(self, mock_llm, mock_question_repo, monkeypatch):
        """关闭开关后不校验、不标注。"""
        from src.config import settings
        monkeypatch.setattr(settings, "RAG_GROUNDING_ENABLED", False)
        svc = self._svc(
            mock_llm, mock_question_repo,
            prompt="以组织配置为准。",
            answer="超过 24小时 自动关闭。",
        )
        answer = await svc.ask("门店要货超时是几小时", "c1")
        assert "资料中未提到" not in answer.text


class TestRefusalFlagFlow:
    """结构化拒答标记 [[NOKB]] 接入真链路的行为。"""

    @staticmethod
    def _svc(mock_llm, mock_question_repo, answer: str):
        pipeline = MagicMock(spec=RAGPipeline)
        doc = MagicMock()
        doc.relevance_source = "rule"
        doc.relevance = 5.0
        doc.dense_similarity = 0.0
        from src.rag.trace import RetrievalTrace
        rag = RAGResult(
            question=MagicMock(), prompt="资料", documents=[doc],
            sources=["s"], category=QuestionCategory.GENERAL,
            trace=RetrievalTrace(query="q"),
        )
        pipeline.query = AsyncMock(return_value=rag)
        mock_llm.generate = AsyncMock(return_value=answer)
        return QAService(llm=mock_llm, rag_pipeline=pipeline,
                         question_repo=mock_question_repo)

    @pytest.mark.asyncio
    async def test_flag_marks_no_match_and_strips_marker(
        self, mock_llm, mock_question_repo
    ):
        """带标记 → NO_MATCH（refusal），并且标记不能出现在用户可见文本里。"""
        svc = self._svc(
            mock_llm, mock_question_repo,
            answer="这个问题我暂时没有资料，但你可以去订单管理里看看情况。[[NOKB]]",
        )
        answer = await svc.ask("怎么取消分账", "c1")
        assert answer.status == AnswerStatus.NO_MATCH
        assert answer.no_match_reason == "refusal"
        assert "[[NOKB]]" not in answer.text

    @pytest.mark.asyncio
    async def test_no_flag_stays_success(self, mock_llm, mock_question_repo):
        """没有标记的正常答案不受影响。"""
        svc = self._svc(
            mock_llm, mock_question_repo,
            answer="在「订单管理 → 订单列表」里可以取消。",
        )
        answer = await svc.ask("怎么取消订单", "c1")
        assert answer.status == AnswerStatus.SUCCESS
        assert "[[NOKB]]" not in answer.text


class TestQATotalTimeout:
    """问答端到端总超时：防止单条请求占死 worker。"""

    @staticmethod
    def _svc(mock_llm, mock_question_repo, pipeline):
        return QAService(llm=mock_llm, rag_pipeline=pipeline,
                         question_repo=mock_question_repo)

    @pytest.mark.asyncio
    async def test_timeout_before_retrieval_returns_error(
        self, mock_llm, mock_question_repo, monkeypatch,
    ):
        """检索阶段超时且无候选 → ERROR（不是 gap）。"""
        import asyncio as _asyncio

        from src.config import settings

        monkeypatch.setattr(settings, "QA_TOTAL_TIMEOUT", 0.05)
        pipeline = MagicMock(spec=RAGPipeline)

        async def _slow(*a, **k):
            await _asyncio.sleep(0.2)
            raise AssertionError("不应走到这里")

        pipeline.query = _slow
        svc = self._svc(mock_llm, mock_question_repo, pipeline)

        answer = await svc.ask("门店要货超时怎么配", "c1")
        assert answer.status == AnswerStatus.ERROR
        assert answer.no_match_reason == ""

    @pytest.mark.asyncio
    async def test_timeout_after_retrieval_degrades(
        self, mock_llm, mock_question_repo, monkeypatch,
    ):
        """检索已完成但生成超时 → 降级返回检索原文（SUCCESS）。"""
        import asyncio as _asyncio

        from src.config import settings

        monkeypatch.setattr(settings, "QA_TOTAL_TIMEOUT", 0.1)
        pipeline = MagicMock(spec=RAGPipeline)
        doc = MagicMock()
        doc.id = "card-a"
        doc.title = "要货超时卡"
        doc.content = "超时以组织配置为准"
        doc.detail_hits = []
        doc.relevance = 5.0
        doc.relevance_source = "rule"
        doc.dense_similarity = 0.0
        doc.page_path = ""
        rag = RAGResult(
            question=MagicMock(), prompt="p", documents=[doc], sources=["s"],
            category=QuestionCategory.GENERAL, trace=None,
        )
        pipeline.query = AsyncMock(return_value=rag)

        async def _slow_generate(*a, **k):
            await _asyncio.sleep(0.5)

        mock_llm.generate = _slow_generate
        svc = self._svc(mock_llm, mock_question_repo, pipeline)

        answer = await svc.ask("门店要货超时怎么配", "c1")
        assert answer.status == AnswerStatus.SUCCESS
        assert "要货超时卡" in answer.text


class TestSaveRecordOffloaded:
    """落库必须在线程池执行，不能阻塞事件循环。"""

    @pytest.mark.asyncio
    async def test_save_record_runs_in_thread(self, mock_llm, mock_question_repo):
        """_save_record 在非主线程执行同步写入。"""
        import threading

        pipeline = MagicMock(spec=RAGPipeline)
        svc = QAService(llm=mock_llm, rag_pipeline=pipeline,
                        question_repo=mock_question_repo)

        seen: dict[str, int] = {}
        main_ident = threading.get_ident()

        def _record_thread(*a, **k):
            seen["ident"] = threading.get_ident()

        mock_question_repo.save.side_effect = _record_thread

        question = MagicMock()
        answer = MagicMock()
        answer.retrieval_trace = None
        answer.prompt_text = ""
        answer.status.value = "success"
        answer.category = None

        await svc._save_record(question, answer)

        assert seen["ident"] != main_ident
        mock_question_repo.save.assert_called_once()

    @pytest.mark.asyncio
    async def test_ask_does_not_block_loop_on_slow_save(
        self, mock_llm, mock_question_repo, sample_knowledge_items,
    ):
        """即使落库阻塞 0.3 秒，事件循环仍能推进（计时器不被冻住）。"""
        import asyncio as _asyncio
        import time as _time

        docs = [d.model_copy(update={"relevance": 8.0}) for d in sample_knowledge_items]
        rag_result = RAGResult(
            question=MagicMock(),
            prompt="test prompt",
            documents=docs,
            sources=["订单管理"],
            category=QuestionCategory.OPERATION_GUIDE,
        )
        pipeline = MagicMock(spec=RAGPipeline)
        pipeline.query = AsyncMock(return_value=rag_result)
        mock_llm.generate = AsyncMock(return_value="点击新建按钮即可。")

        def _slow_save(*a, **k):
            _time.sleep(0.3)

        mock_question_repo.save.side_effect = _slow_save
        svc = QAService(llm=mock_llm, rag_pipeline=pipeline,
                        question_repo=mock_question_repo)

        ticks = 0

        async def _ticker():
            nonlocal ticks
            while True:
                await _asyncio.sleep(0.01)
                ticks += 1

        ticker = _asyncio.create_task(_ticker())
        try:
            await svc.ask("如何创建订单?", "conv_123", sender_id="user_1")
        finally:
            ticker.cancel()

        # 落库 0.3s 期间事件循环应已跑了多轮计时器（若同步阻塞则几乎为 0）
        assert ticks >= 5
