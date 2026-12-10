"""追问查询改写模块。

把依赖上下文的一句话（「那第二种呢」「这个要多久」）改写成可独立检索的问题。

为什么必须改写：
    检索只看当前这句话。历史只进 Prompt，不进召回。
    实测「那第二种呢」单独检索返回 0 条，改写为
    「订单状态的第二种是什么」后能正确命中状态卡。

设计取舍：
    · 每次提问都改写，不做指代词规则判断。规则漏判的代价是
      「追问被当成孤立问题」，比多花 0.5 秒严重得多。
    · 历史为空或只有一条（即首次提问）时直接返回原文，不发无谓请求。
    · 改写失败一律降级为原文：改写错了会检索到错卡，答案比
      「没找到」更糟，因此宁可退回原行为。
    · 只对 GLM 生效（本地 9B 改写质量未验证），见 is_enabled()。

典型用法:
    >>> rewriter = QueryRewriter(provider_manager=manager)
    >>> q = await rewriter.rewrite("那第二种呢", history)
    >>> q
    '订单状态的第二种是什么？'
"""

from loguru import logger

from src.domain.models import Message
from src.domain.ports import GenerateOptions
from src.llm.templates import PromptTemplate

# 改写上限：一句话的问法通常 10-40 字，超过 200 字基本可判定模型在
# 「回答问题」而非「改写问题」。此时不直接丢弃，先让它压缩一次。
MAX_REWRITTEN_CHARS = 200

# 无实义词：指代词、疑问词、语气词、量词。它们本身不携带业务信息。
# 追问「那第二种呢」的正确改写会用历史里的实词替换掉它们，
# 因此这类句子不能用「与原句有交集」判断是否跑题。
NON_CONTENT_CHARS = frozenset("那这它他她呢吗呀吧的了是有个第几种样什么怎如何哪谁")

# 改写用的温度：要稳定，不要发挥
REWRITE_TEMPERATURE = 0.0
# 输出配额按 200 字留足余量（中文约 1 字 1-2 token）
REWRITE_MAX_TOKENS = 300

REWRITE_PROMPT = PromptTemplate(
    name="query_rewrite",
    template="""把用户的最后一句话改写成一句完整、可独立理解的问题。

规则：
1. 结合对话历史，补全最后一句话里省略的主语、对象、条件
2. 改写后的问题必须脱离上下文也能看懂，并能直接拿去检索知识库
3. 只输出改写后的问题本身，不要回答，不要解释，不要加引号
4. 如果最后一句话本身已经完整、不依赖上下文，原样输出
5. 不要编造历史里没有的信息
6. 控制在 ${max_chars} 字以内

对话历史：
${history}

最后一句话：${question}

改写结果：""",
)

# 超长时用的压缩 Prompt
COMPRESS_PROMPT = PromptTemplate(
    name="query_compress",
    template="""下面这段文字本应是一个问题，但写得太长，可能混入了回答内容。
请把它压缩成一个可以拿去检索知识库的问题。

规则：
1. 只保留「问的是什么」，删掉解释、结论、举例、步骤
2. 必须是一句完整的问题，脱离上下文也能看懂
3. 只输出压缩后的问题，不要解释
4. 控制在 ${max_chars} 字以内

原文：
${text}

压缩结果：""",
)


class QueryRewriter:
    """把追问改写成可独立检索的问题。"""

    def __init__(self, provider_manager=None, enabled_providers: tuple[str, ...] = ("glm",)):
        """
        初始化改写器。

        Args:
            provider_manager: LLM 供应商管理器。为 None 时改写器整体禁用，
                调用方得到原文（等价于关闭功能）。
            enabled_providers: 启用改写的 provider。默认仅 glm——
                本地 9B 的改写质量未验证，先不启用。
        """
        self.provider_manager = provider_manager
        self.enabled_providers = enabled_providers
        logger.info(
            "QueryRewriter 初始化 | enabled={} | providers={}",
            self.is_enabled(), ",".join(enabled_providers),
        )

    def is_enabled(self) -> bool:
        """
        当前是否启用改写。

        Returns:
            True 表示本次请求需要改写
        """
        if self.provider_manager is None:
            return False
        return getattr(self.provider_manager, "current", "") in self.enabled_providers

    async def rewrite(self, question: str, history: list[Message] | None) -> str:
        """
        改写问题；任何异常或可疑结果都退回原文。

        Args:
            question: 用户当前这句话
            history: 对话历史（可能包含当前问题本身，内部会剔除）

        Returns:
            用于检索的查询文本。未改写时等于 question
        """
        if not self.is_enabled():
            return question

        prior = self._prior_turns(question, history)
        if not prior:
            # 首次提问没有上下文可补，改写无从谈起
            return question

        prompt = REWRITE_PROMPT.render(
            history=self._format_history(prior),
            question=question,
            max_chars=MAX_REWRITTEN_CHARS,
        )

        try:
            text = await self.provider_manager.llm.generate(
                prompt,
                GenerateOptions(temperature=REWRITE_TEMPERATURE, max_tokens=REWRITE_MAX_TOKENS),
            )
        except Exception as e:
            logger.warning("查询改写失败，使用原问题 | error={}", str(e))
            return question

        rewritten = self._clean(text)

        # 超长说明模型把答案也写进来了：先压缩一次，仍然超长才放弃
        if len(rewritten) > MAX_REWRITTEN_CHARS:
            logger.info(
                "改写结果超长，尝试压缩 | length={} | limit={}",
                len(rewritten), MAX_REWRITTEN_CHARS,
            )
            rewritten = await self._compress(rewritten)
            if rewritten is None:
                logger.info(
                    "压缩后仍不可用，使用原问题 | original={}", question[:30]
                )
                return question

        if not self._is_sane(rewritten, question, prior):
            logger.info(
                "改写结果不可用，使用原问题 | original={} | rewritten={}",
                question[:30], rewritten[:60],
            )
            return question

        logger.info(
            "查询已改写 | original={} | rewritten={}",
            question[:30], rewritten[:40],
        )
        return rewritten

    async def _compress(self, text: str) -> str | None:
        """
        把超长的改写结果压缩回一个问题。

        Args:
            text: 超长的改写结果

        Returns:
            压缩后的问题；失败或仍然超长时返回 None
        """
        try:
            raw = await self.provider_manager.llm.generate(
                COMPRESS_PROMPT.render(text=text[:600], max_chars=MAX_REWRITTEN_CHARS),
                GenerateOptions(temperature=REWRITE_TEMPERATURE, max_tokens=REWRITE_MAX_TOKENS),
            )
        except Exception as e:
            logger.warning("压缩失败 | error={}", str(e))
            return None

        result = self._clean(raw)
        if not result or len(result) > MAX_REWRITTEN_CHARS:
            return None
        return result

    @staticmethod
    def _prior_turns(question: str, history: list[Message] | None) -> list[Message]:
        """
        取改写真正需要的上文。

        handler 会先把当前问题写进会话，因此历史末条常常就是当前问题本身；
        直接全量喂给模型会让它误以为问题已被问过。这里去掉末尾与
        question 相同的用户消息。

        Args:
            question: 当前问题
            history: 完整历史

        Returns:
            剔除当前问题后的历史
        """
        if not history:
            return []

        prior = list(history)
        if prior and prior[-1].is_user() and prior[-1].content.strip() == question.strip():
            prior = prior[:-1]
        return prior

    @staticmethod
    def _format_history(history: list[Message]) -> str:
        """把最近若干轮历史拼成「用户/助手」交替的纯文本。

        轮数与 Prompt 组装同源（SESSION_CONTEXT_TURNS），避免两处各写一个
        数字导致「改写看到的上下文」与「作答看到的上下文」不一致。
        """
        from src.config import settings

        limit = settings.SESSION_CONTEXT_TURNS * 2
        lines = []
        for msg in history[-limit:]:
            role = "用户" if msg.is_user() else "助手"
            content = msg.content.strip().replace("\n", " ")
            if len(content) > 200:
                content = content[:200] + "…"
            lines.append(f"{role}: {content}")
        return "\n".join(lines)

    @staticmethod
    def _clean(text: str) -> str:
        """
        去掉模型常见的包裹（前缀、引号、多行）。

        前缀和引号可能任意顺序叠加（如 `改写结果："问题"`），
        单次剥离只能去掉最外层一层，因此循环直到不再变化。
        """
        value = (text or "").strip()
        # 取第一个非空行，避免模型多输出一段解释
        for line in value.splitlines():
            line = line.strip()
            if line:
                value = line
                break

        prefixes = ("改写结果：", "改写结果:", "改写后：", "改写后:")
        while True:
            before = value
            value = value.strip("\"'“”「」《》 ")
            for prefix in prefixes:
                if value.startswith(prefix):
                    value = value[len(prefix):].strip()
                    break
            if value == before:
                break
        return value

    @staticmethod
    def _is_sane(
        rewritten: str,
        question: str,
        history: list[Message] | None = None,
    ) -> bool:
        """
        判断改写结果是否可用。

        拒绝三类：空/过短、过长（压缩后仍超限，说明模型在回答问题）、
        跑题（改写结果与原句无关）。

        跑题判断分两种情况，因为「那第二种呢」这类追问的正确改写
        必然用历史里的实词替换掉原句的代词，与原句零交集：
            · 原句含实词   → 要求改写结果保留原句的实词二元组
            · 原句全是代词 → 改为要求与历史有实词二元组交集

        Args:
            rewritten: 改写结果
            question: 原问题
            history: 改写所用的上文（用于代词句的跑题判断）

        Returns:
            True 表示可用
        """
        if not rewritten or len(rewritten) < 2:
            return False
        if len(rewritten) > MAX_REWRITTEN_CHARS:
            return False

        # 原句去掉指代/疑问/语气词后剩下的中文，按二元组判断——
        # 单字判断会被「怎」「单」这类共享字误伤（「月结卡怎么配置」
        # 也有「怎」，但和「订单状态怎么取消」是两回事）。
        content_chars = [
            ch for ch in question
            if "\u4e00" <= ch <= "\u9fff" and ch not in NON_CONTENT_CHARS
        ]
        content_bigrams = {
            content_chars[i] + content_chars[i + 1]
            for i in range(len(content_chars) - 1)
        }

        # 原句含实词：改写结果至少保留一个实词二元组，否则是跑题
        if content_bigrams:
            return any(bg in rewritten for bg in content_bigrams)

        # 原句全是代词：正确改写必然换用历史里的词，以「与历史有交集」判断
        if not history:
            return False
        history_text = "".join(msg.content for msg in history)
        history_bigrams = QueryRewriter._bigrams(history_text)
        return any(bg in rewritten for bg in history_bigrams)

    @staticmethod
    def _bigrams(text: str) -> set[str]:
        """取中文字符二元组，用于粗粒度的相关性判断。"""
        chars = [ch for ch in text if "\u4e00" <= ch <= "\u9fff"]
        return {chars[i] + chars[i + 1] for i in range(len(chars) - 1)}
