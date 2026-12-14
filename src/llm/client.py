"""Ollama API 客户端模块

封装 Ollama HTTP API 的异步调用，支持：
- 文本生成 (generate)
- 流式生成 (generate_stream)
- 批量向量化 (embed)
- 超时控制和并发限制
"""

import asyncio
from typing import AsyncIterator

import httpx
from loguru import logger

from src.config import settings
from src.domain.exceptions import LLMServiceError
from src.domain.ports import GenerateOptions
from src.shared.http import create_direct_client


class OllamaClient:
    """
    Ollama API 客户端

    实现 LLMClient 接口，封装 Ollama HTTP API 调用。

    Attributes:
        base_url: Ollama 服务地址
        model: 默认使用的模型名称
        timeout: 请求超时时间（秒）
        max_concurrent: 最大并发数
    """

    def __init__(
        self,
        base_url: str | None = None,
        model: str | None = None,
        timeout: int | None = None,
        max_concurrent: int | None = None,
        think: bool | None = None,
    ):
        """
        初始化 Ollama 客户端

        Args:
            base_url: Ollama 服务地址，默认从配置读取
            model: 默认模型名称，默认从配置读取
            timeout: 请求超时时间（秒），默认从配置读取
            max_concurrent: 最大并发数，默认从配置读取
            think: 是否启用思考模式（None 表示不显式指定，交由模型决定）
        """
        self.base_url = (base_url or settings.OLLAMA_BASE_URL).rstrip("/")
        self.model = model or settings.OLLAMA_MODEL
        self.timeout = timeout or settings.OLLAMA_TIMEOUT
        self.max_concurrent = max_concurrent or settings.OLLAMA_MAX_CONCURRENT
        self.think = settings.OLLAMA_THINK if think is None else think

        # 并发控制信号量
        self._semaphore = asyncio.Semaphore(self.max_concurrent)

        logger.info(
            "OllamaClient 初始化 | base_url={} | model={} | timeout={}s | max_concurrent={} | think={}",
            self.base_url, self.model, self.timeout, self.max_concurrent, self.think
        )

    async def generate(
        self,
        prompt: str,
        options: GenerateOptions | None = None,
        model: str | None = None,
    ) -> str:
        """
        生成文本

        Args:
            prompt: LLM 提示词
            options: 生成选项（temperature, max_tokens 等）
            model: 模型名称，可选，默认使用初始化时的模型

        Returns:
            生成的文本

        Raises:
            LLMServiceError: LLM 服务调用失败
        """
        async with self._semaphore:
            try:
                opts = options or GenerateOptions()
                target_model = model or self.model

                payload = {
                    "model": target_model,
                    "prompt": prompt,
                    "stream": False,
                    "options": {
                        "temperature": opts.temperature,
                        "num_predict": opts.max_tokens,
                        "top_p": opts.top_p,
                        # 显式设置上下文窗口。Ollama 默认 num_ctx=4096，
                        # 而 RAG 的 prompt 常超过该值，超出后模型会截断输出
                        # （表现为只回复几个字）。这里按配置放大窗口。
                        "num_ctx": settings.LLM_CONTEXT_WINDOW,
                    },
                }

                if opts.stop:
                    payload["options"]["stop"] = opts.stop

                # 显式指定思考模式（仅在客户端配置了 think 时下发）
                if self.think is not None:
                    payload["think"] = self.think

                async with create_direct_client(timeout=self.timeout) as client:
                    response = await client.post(
                        f"{self.base_url}/api/generate",
                        json=payload,
                    )
                    response.raise_for_status()
                    result = response.json()

                text = result.get("response", "")
                # qwen3.5 等思考模型会把推理过程放在独立的 thinking 字段，
                # 若 num_predict 被思考消耗完，response 会为空，此时不能静默返回空串。
                if not text.strip() and result.get("thinking"):
                    logger.warning(
                        "LLM 回答为空但存在思考内容 | model={} | done_reason={} | "
                        "建议调大 LLM_MAX_TOKENS 或关闭思考模式",
                        target_model, result.get("done_reason")
                    )
                    raise LLMServiceError(
                        "LLM 未产出正式回答（思考过程已耗尽 token 配额），"
                        "请调大 LLM_MAX_TOKENS 或关闭思考模式"
                    )

                logger.debug(
                    "LLM 生成完成 | model={} | tokens={} | text_len={}",
                    target_model, result.get("eval_count", 0), len(text)
                )
                return text

            except httpx.TimeoutException as e:
                logger.error("LLM 生成超时 | timeout={}s", self.timeout)
                raise LLMServiceError(f"LLM 生成超时 ({self.timeout}s)") from e
            except httpx.HTTPStatusError as e:
                logger.error(
                    "LLM HTTP 错误 | status={} | error={}",
                    e.response.status_code, str(e)
                )
                raise LLMServiceError(
                    f"LLM HTTP 错误: {e.response.status_code}"
                ) from e
            except httpx.ConnectError as e:
                logger.error("LLM 连接失败 | url={}", self.base_url)
                raise LLMServiceError(
                    f"无法连接到 Ollama 服务: {self.base_url}"
                ) from e
            except Exception as e:
                logger.error("LLM 生成失败 | error={}", str(e))
                raise LLMServiceError(f"LLM 生成失败: {e}") from e

    async def generate_vision(
        self,
        prompt: str,
        images_b64: list[str],
        model: str | None = None,
        options: GenerateOptions | None = None,
    ) -> str:
        """
        使用本地 Ollama 多模态模型识别图片 + 文本（原生 /api/generate images）。

        与 GLM 视觉方法同签名，供 VisionService 在 VISION_BACKEND=local 时使用，
        使视觉能力不再强依赖 GLM Key。

        Args:
            prompt: 文本提示词
            images_b64: 图片 base64 字符串列表（不含 data: 前缀）
            model: 视觉模型名，默认取 OLLAMA_VISION_MODEL
            options: 生成选项

        Returns:
            生成的文本

        Raises:
            LLMServiceError: 调用失败
        """
        async with self._semaphore:
            try:
                opts = options or GenerateOptions(temperature=0.2)
                target_model = model or settings.OLLAMA_VISION_MODEL
                timeout = float(getattr(settings, "VISION_TIMEOUT", self.timeout))

                payload = {
                    "model": target_model,
                    "prompt": prompt,
                    "images": images_b64,
                    "stream": False,
                    "options": {
                        "temperature": opts.temperature,
                        "num_predict": opts.max_tokens,
                    },
                }

                async with create_direct_client(timeout=timeout) as client:
                    response = await client.post(
                        f"{self.base_url}/api/generate",
                        json=payload,
                    )
                    response.raise_for_status()
                    result = response.json()

                text = result.get("response", "")
                if not text.strip():
                    raise LLMServiceError("本地视觉模型返回为空")
                logger.info(
                    "本地视觉识别完成 | model={} | text_len={}", target_model, len(text)
                )
                return text

            except httpx.TimeoutException as e:
                logger.error("本地视觉超时 | timeout={}s", self.timeout)
                raise LLMServiceError("本地视觉识别超时") from e
            except httpx.ConnectError as e:
                logger.error("本地视觉连接失败 | url={}", self.base_url)
                raise LLMServiceError(f"无法连接 Ollama 服务: {self.base_url}") from e
            except httpx.HTTPStatusError as e:
                logger.error(
                    "本地视觉 HTTP 错误 | status={} | body={}",
                    e.response.status_code, e.response.text[:200],
                )
                raise LLMServiceError(
                    f"本地视觉 HTTP 错误: {e.response.status_code}"
                ) from e
            except LLMServiceError:
                raise
            except Exception as e:
                logger.error("本地视觉识别失败 | error={}", str(e))
                raise LLMServiceError(f"本地视觉识别失败: {e}") from e

    async def generate_stream(
        self,
        prompt: str,
        options: GenerateOptions | None = None,
        model: str | None = None,
    ) -> AsyncIterator[str]:
        """
        流式生成文本

        Args:
            prompt: LLM 提示词
            options: 生成选项
            model: 模型名称

        Yields:
            生成的文本片段

        Raises:
            LLMServiceError: LLM 服务调用失败
        """
        async with self._semaphore:
            try:
                opts = options or GenerateOptions()
                target_model = model or self.model

                payload = {
                    "model": target_model,
                    "prompt": prompt,
                    "stream": True,
                    "options": {
                        "temperature": opts.temperature,
                        "num_predict": opts.max_tokens,
                        "top_p": opts.top_p,
                        "num_ctx": settings.LLM_CONTEXT_WINDOW,
                    },
                }

                # 与非流式保持一致地下发思考开关：qwen3.5 等模型默认开启
                # 思考，不下发 think=False 时思考过程会先吃掉 num_predict
                # 配额，卡片上只剩空答案/半截答案（_visible_text 只做展示过滤，
                # 救不回已消耗的 token）。
                if self.think is not None:
                    payload["think"] = self.think

                async with create_direct_client(timeout=self.timeout) as client:
                    async with client.stream(
                        "POST",
                        f"{self.base_url}/api/generate",
                        json=payload,
                    ) as response:
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if line:
                                import json
                                data = json.loads(line)
                                if "response" in data:
                                    yield data["response"]
                                if data.get("done", False):
                                    break

            except httpx.TimeoutException as e:
                logger.error("LLM 流式生成超时")
                raise LLMServiceError("LLM 流式生成超时") from e
            except Exception as e:
                logger.error("LLM 流式生成失败 | error={}", str(e))
                raise LLMServiceError(f"LLM 流式生成失败: {e}") from e

    async def embed(
        self,
        texts: list[str],
        model: str | None = None,
    ) -> list[list[float]]:
        """
        批量向量化文本

        Args:
            texts: 待向量化的文本列表
            model: Embedding 模型名称，默认使用配置中的 Embedding 模型

        Returns:
            向量列表

        Raises:
            LLMServiceError: LLM 服务调用失败
        """
        async with self._semaphore:
            try:
                target_model = model or settings.OLLAMA_EMBEDDING_MODEL

                payload = {
                    "model": target_model,
                    "input": texts,
                }

                async with create_direct_client(timeout=self.timeout) as client:
                    response = await client.post(
                        f"{self.base_url}/api/embed",
                        json=payload,
                    )
                    response.raise_for_status()
                    result = response.json()

                embeddings = result.get("embeddings", [])
                logger.debug(
                    "Embedding 完成 | model={} | texts={} | dims={}",
                    target_model, len(texts),
                    len(embeddings[0]) if embeddings else 0
                )
                return embeddings

            except httpx.TimeoutException as e:
                logger.error("Embedding 超时")
                raise LLMServiceError("Embedding 超时") from e
            except httpx.HTTPStatusError as e:
                logger.error(
                    "Embedding HTTP 错误 | status={}",
                    e.response.status_code
                )
                raise LLMServiceError(
                    f"Embedding HTTP 错误: {e.response.status_code}"
                ) from e
            except Exception as e:
                logger.error("Embedding 失败 | error={}", str(e))
                raise LLMServiceError(f"Embedding 失败: {e}") from e

    async def health_check(self) -> bool:
        """
        检查 Ollama 服务是否可用

        Returns:
            True 表示服务可用，False 表示不可用
        """
        try:
            async with create_direct_client(timeout=5.0) as client:
                response = await client.get(f"{self.base_url}/api/tags")
                return response.status_code == 200
        except Exception:
            return False

    async def list_models(self) -> list[str]:
        """
        列出可用的模型

        Returns:
            模型名称列表
        """
        try:
            async with create_direct_client(timeout=10.0) as client:
                response = await client.get(f"{self.base_url}/api/tags")
                response.raise_for_status()
                result = response.json()
                return [m["name"] for m in result.get("models", [])]
        except Exception as e:
            logger.error("获取模型列表失败 | error={}", str(e))
            return []
