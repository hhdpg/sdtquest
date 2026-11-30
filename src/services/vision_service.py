"""截图识别服务模块。

把用户发来的截图「读懂成文字」，再交给同一套 RAG 链路作答。

设计要点:
- 视觉模型只当「眼睛」，不参与知识推理：输出结构化文字描述，
  真正的检索与作答仍由文本模型基于知识库完成。
- 视觉模型固定走 GLM（默认 glm-4v-flash），与文本 provider 切换无关。
- 图片只在内存处理，不落盘、不入库。
"""

import base64
import io
from dataclasses import dataclass

from loguru import logger

from src.config import settings
from src.infrastructure.external.dingtalk_client import DingTalkClient
from src.llm.glm_client import GLMClient
from src.domain.exceptions import DingTalkAPIError, LLMServiceError
from src.domain.ports import GenerateOptions

# 视觉转写提示词：要求产出可检索、可作答的文字，而不是泛泛描述
VISION_PROMPT = """你在帮一个业务系统（顺店通）的问答机器人理解用户发的截图。
请仔细看这张截图，用中文输出两部分，不要编造图里没有的内容：

【页面/内容概述】一句话说明这是什么页面、界面或报错。
【关键信息】逐条列出图中可见的文字、报错提示、字段名、按钮、单号、数字等
对排查问题有用的信息，每条一行。

如果图里是报错信息，务必原样抄出报错文字。
不要输出与截图无关的推测。"""


@dataclass
class VisionResult:
    """截图识别结果。

    Attributes:
        text: 视觉模型输出的文字描述；失败时为空串
        ok: 是否成功识别
        error: 失败原因（便于日志与用户提示）
    """

    text: str
    ok: bool
    error: str = ""


class VisionService:
    """截图识别服务。

    Attributes:
        dingtalk: 钉钉客户端（用于下载图片）
        glm: GLM 客户端（用于视觉调用）
    """

    def __init__(
        self,
        dingtalk: DingTalkClient | None = None,
        glm: GLMClient | None = None,
    ):
        """
        初始化截图识别服务。

        Args:
            dingtalk: 钉钉客户端，默认新建
            glm: GLM 客户端，默认新建
        """
        self.dingtalk = dingtalk or DingTalkClient()
        self.glm = glm or GLMClient()

    @property
    def enabled(self) -> bool:
        """是否启用视觉能力（需开关打开且配置了 GLM Key）"""
        return bool(settings.VISION_ENABLED and settings.GLM_API_KEY)

    async def describe_images(self, image_codes: list[str], user_text: str = "") -> VisionResult:
        """
        下载并识别一组图片，返回合并后的文字描述。

        Args:
            image_codes: 钉钉消息里的 downloadCode 列表
            user_text: 用户同条消息的文本（帮助视觉模型聚焦，可为空）

        Returns:
            VisionResult；全部失败时 ok=False
        """
        if not self.enabled:
            return VisionResult(text="", ok=False, error="视觉功能未启用")

        codes = [c for c in (image_codes or []) if c][: settings.VISION_MAX_IMAGES]
        if not codes:
            return VisionResult(text="", ok=False, error="没有可识别的图片")

        images_b64: list[str] = []
        for code in codes:
            try:
                raw = await self.dingtalk.download_robot_image(code)
                images_b64.append(self._to_b64(raw))
            except DingTalkAPIError as e:
                logger.warning("图片下载失败，跳过该图 | error={}", str(e))

        if not images_b64:
            return VisionResult(text="", ok=False, error="图片下载失败")

        prompt = VISION_PROMPT
        if user_text.strip():
            prompt += f"\n\n用户随图发送的说明（供参考）：{user_text.strip()[:200]}"

        try:
            text = await self.glm.generate_with_image(
                prompt=prompt,
                images_b64=images_b64,
                model=settings.GLM_VISION_MODEL,
                options=GenerateOptions(temperature=0.2, max_tokens=800),
            )
        except LLMServiceError as e:
            logger.error("视觉识别失败 | error={}", str(e))
            return VisionResult(text="", ok=False, error=str(e))

        if not text.strip():
            return VisionResult(text="", ok=False, error="视觉模型返回为空")

        logger.info(
            "截图识别完成 | images={} | text_len={}",
            len(images_b64), len(text),
        )
        return VisionResult(text=text.strip(), ok=True)

    def _to_b64(self, raw: bytes) -> str:
        """
        把图片字节转为 base64；过大时用 PIL 等比压缩。

        Args:
            raw: 原始图片字节

        Returns:
            base64 字符串（不含 data: 前缀）
        """
        max_bytes = int(settings.VISION_MAX_IMAGE_MB * 1024 * 1024)
        data = raw
        if len(raw) > max_bytes:
            data = self._compress(raw)

        return base64.b64encode(data).decode("ascii")

    def _compress(self, raw: bytes) -> bytes:
        """
        等比压缩图片到合理尺寸（长边不超过 1600px）。

        失败时原样返回，交由上层按原图尝试。

        Args:
            raw: 原始图片字节

        Returns:
            压缩后的图片字节
        """
        try:
            from PIL import Image

            with Image.open(io.BytesIO(raw)) as img:
                img = img.convert("RGB")
                max_side = 1600
                if max(img.size) > max_side:
                    ratio = max_side / max(img.size)
                    new_size = (int(img.width * ratio), int(img.height * ratio))
                    img = img.resize(new_size)
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=85)
                return buf.getvalue()
        except Exception as e:
            logger.warning("图片压缩失败，使用原图 | error={}", str(e))
            return raw
