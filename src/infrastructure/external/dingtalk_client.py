"""钉钉 API 客户端模块

封装钉钉开放平台 API 调用，支持消息发送、更新等操作。
"""

import json
from typing import Any

import httpx
from loguru import logger

from src.config import settings
from src.domain.exceptions import DingTalkAPIError
from src.shared.http import create_direct_client


class DingTalkClient:
    """
    钉钉 API 客户端

    封装钉钉开放平台 API 调用，提供消息发送、更新等功能。

    Attributes:
        app_key: 应用 AppKey
        app_secret: 应用 AppSecret
        access_token: 访问令牌（自动刷新）
    """

    API_BASE_URL = "https://oapi.dingtalk.com"
    NEW_API_BASE_URL = "https://api.dingtalk.com"

    def __init__(
        self,
        app_key: str | None = None,
        app_secret: str | None = None,
        robot_code: str | None = None,
    ):
        """
        初始化钉钉客户端

        Args:
            app_key: 应用 AppKey，默认从配置读取
            app_secret: 应用 AppSecret，默认从配置读取
            robot_code: 机器人编码，默认从配置读取；未配置时回退为 app_key
        """
        self.app_key = app_key or settings.DINGTALK_APP_KEY
        self.app_secret = app_secret or settings.DINGTALK_APP_SECRET
        # 钉钉规范中 robotCode 与 appKey 是两个独立标识，
        # 单机器人应用二者通常相同，但多机器人场景必须使用真实的 robotCode。
        self.robot_code = robot_code or settings.DINGTALK_BOT_CODE or self.app_key
        self._access_token: str | None = None
        self._token_expires_at: float = 0

        logger.info("DingTalkClient 初始化 | app_key={}***", self.app_key[:6] if self.app_key else "")

    async def get_access_token(self) -> str:
        """
        获取访问令牌

        Returns:
            访问令牌字符串

        Raises:
            DingTalkAPIError: 获取令牌失败
        """
        import time

        # 检查令牌是否过期
        if self._access_token and time.time() < self._token_expires_at:
            return self._access_token

        try:
            async with create_direct_client(timeout=10.0) as client:
                response = await client.post(
                    f"{self.NEW_API_BASE_URL}/v1.0/oauth2/accessToken",
                    json={
                        "appKey": self.app_key,
                        "appSecret": self.app_secret,
                    },
                )
                response.raise_for_status()
                result = response.json()

            self._access_token = result.get("accessToken")
            # 令牌有效期通常为 7200 秒，提前 5 分钟刷新
            self._token_expires_at = time.time() + result.get("expireIn", 7200) - 300

            logger.debug("获取访问令牌成功")
            return self._access_token

        except httpx.HTTPStatusError as e:
            logger.error("获取访问令牌失败 | status={}", e.response.status_code)
            raise DingTalkAPIError(f"获取访问令牌失败: {e.response.status_code}") from e
        except Exception as e:
            logger.error("获取访问令牌异常 | error={}", str(e))
            raise DingTalkAPIError(f"获取访问令牌异常: {e}") from e

    async def send_text(
        self,
        open_conversation_id: str,
        content: str,
        at_user_ids: list[str] | None = None,
        at_names: list[str] | None = None,
    ) -> str:
        """
        发送纯文本消息

        Args:
            open_conversation_id: 会话 ID
            content: 文本内容
            at_user_ids: 需要 @ 的用户 ID 列表（用于触发提醒）
            at_names: 与 at_user_ids 对应的显示姓名；未提供时用 ID 兜底

        Returns:
            消息 ID

        Raises:
            DingTalkAPIError: 发送失败
        """
        msg_content: dict[str, Any] = {"content": content}
        if at_user_ids:
            # 正文用姓名展示（避免出现工号/加密 ID），atUserIds 仍用工号触发提醒
            msg_content["content"] = self._format_at_prefix(
                at_user_ids, at_names
            ) + content
            msg_content["atUserIds"] = at_user_ids

        return await self._send_message(
            open_conversation_id=open_conversation_id,
            msg_type="text",
            msg_content=msg_content,
            at_user_ids=at_user_ids,
        )

    async def send_markdown(
        self,
        open_conversation_id: str,
        title: str,
        text: str,
        at_user_ids: list[str] | None = None,
        at_names: list[str] | None = None,
    ) -> str:
        """
        发送 Markdown 格式消息

        Args:
            open_conversation_id: 会话 ID
            title: 消息标题
            text: Markdown 内容
            at_user_ids: 需要 @ 的用户 ID 列表（用于触发提醒）
            at_names: 与 at_user_ids 对应的显示姓名；未提供时用 ID 兜底

        Returns:
            消息 ID

        Raises:
            DingTalkAPIError: 发送失败
        """
        msg_content: dict[str, Any] = {"title": title, "text": text}
        if at_user_ids:
            # 正文用姓名展示（避免出现工号/加密 ID），atUserIds 仍用工号触发提醒
            msg_content["text"] = self._format_at_prefix(
                at_user_ids, at_names
            ) + text
            msg_content["atUserIds"] = at_user_ids

        return await self._send_message(
            open_conversation_id=open_conversation_id,
            msg_type="markdown",
            msg_content=msg_content,
            at_user_ids=at_user_ids,
        )

    def _format_at_prefix(
        self,
        at_user_ids: list[str],
        at_names: list[str] | None = None,
    ) -> str:
        """
        生成正文中的 @ 前缀。

        钉钉消息中 @ 的提醒由 atUserIds 字段触发；正文里的 @xxx 只是展示文本。
        若直接写 @工号 会显示成 "01415465" 这种工号，观感差。
        因此这里优先用姓名展示，无姓名时回退为 ID。

        Args:
            at_user_ids: 用户 ID 列表
            at_names: 与 ID 对应的显示姓名

        Returns:
            形如 "@张三 @李四 " 的前缀字符串
        """
        names = at_names or []
        parts = []
        for idx, uid in enumerate(at_user_ids):
            display = names[idx] if idx < len(names) and names[idx] else uid
            parts.append(f"@{display} ")
        return "".join(parts)

    async def reply_by_webhook(
        self,
        webhook_url: str,
        msg_type: str,
        msg_content: dict[str, Any],
    ) -> str:
        """
        通过 Stream 回调返回的 session_webhook 回复消息。

        相比 robotCode 群发接口，session_webhook 的优势:
        - 无需 access_token
        - 天然绑定原会话，直接回复到提问所在群
        - 有效期由钉钉控制（通常数小时）

        Args:
            webhook_url: Stream 回调中的 session_webhook
            msg_type: 消息类型（text / markdown）
            msg_content: 消息内容

        Returns:
            钉钉返回的 messageId（可能为空）

        Raises:
            DingTalkAPIError: 发送失败
        """
        if not webhook_url:
            raise DingTalkAPIError("session_webhook 不能为空")

        payload = {
            "msgtype": msg_type,
            msg_type: msg_content,
        }

        try:
            async with create_direct_client(timeout=30.0) as client:
                response = await client.post(
                    webhook_url,
                    headers={"Content-Type": "application/json"},
                    json=payload,
                )
                response.raise_for_status()
                result = response.json()

            # 钉钉 webhook 返回 {"errcode":0,"errmsg":"ok","result":{"messageId":"..."}}
            if result.get("errcode", 0) != 0:
                raise DingTalkAPIError(
                    f"webhook 发送被拒绝: {result.get('errmsg')}"
                )

            message_id = (result.get("result") or {}).get("messageId", "")
            logger.info("webhook 发送成功 | type={} | msg_id={}", msg_type, message_id)
            return message_id

        except DingTalkAPIError:
            raise
        except httpx.HTTPStatusError as e:
            logger.error(
                "webhook 发送失败 | status={} | body={}",
                e.response.status_code, e.response.text[:200],
            )
            raise DingTalkAPIError(f"webhook 发送失败: {e.response.status_code}") from e
        except Exception as e:
            logger.error("webhook 发送异常 | error={}", str(e))
            raise DingTalkAPIError(f"webhook 发送异常: {e}") from e

    async def _send_message(
        self,
        open_conversation_id: str,
        msg_type: str,
        msg_content: dict[str, Any],
        at_user_ids: list[str] | None = None,
    ) -> str:
        """
        发送消息的内部实现（robotCode 群发接口）

        Args:
            open_conversation_id: 会话 ID
            msg_type: 消息类型 (text/markdown/action_card 等)
            msg_content: 消息内容
            at_user_ids: 需要 @ 的用户 ID 列表

        Returns:
            消息 ID

        Raises:
            DingTalkAPIError: 发送失败
        """
        token = await self.get_access_token()

        body: dict[str, Any] = {
            # msgParam 必须是合法 JSON 字符串；用 json.dumps 而非 str() 拼接，
            # 否则内容中的引号/换行会导致接口 400。
            "msgParam": json.dumps(msg_content, ensure_ascii=False),
            "msgKey": self._get_msg_key(msg_type),
            "openConversationId": open_conversation_id,
            "robotCode": self.robot_code,
        }
        if at_user_ids:
            body["atUserIds"] = at_user_ids

        try:
            async with create_direct_client(timeout=30.0) as client:
                response = await client.post(
                    f"{self.NEW_API_BASE_URL}/v1.0/robot/groupMessages/send",
                    headers={
                        "x-acs-dingtalk-access-token": token,
                        "Content-Type": "application/json",
                    },
                    json=body,
                )
                response.raise_for_status()
                result = response.json()

            message_id = result.get("processQueryKey", "")
            logger.info(
                "发送消息成功 | conversation={} | type={}",
                open_conversation_id[:20], msg_type
            )
            return message_id

        except httpx.HTTPStatusError as e:
            logger.error(
                "发送消息失败 | status={} | error={}",
                e.response.status_code, e.response.text[:200]
            )
            raise DingTalkAPIError(f"发送消息失败: {e.response.status_code}") from e
        except Exception as e:
            logger.error("发送消息异常 | error={}", str(e))
            raise DingTalkAPIError(f"发送消息异常: {e}") from e

    async def update_message(
        self,
        message_id: str,
        new_content: str,
    ) -> None:
        """
        更新已发送的机器人消息。

        钉钉的机器人消息更新接口需要额外的应用权限，默认不可用。
        这里显式抛出不支持异常，让上层（DingTalkMessageSender）走
        "撤回重发" 的可靠回退路径，而不是静默失败导致用户看不到回答。

        Args:
            message_id: 消息 ID
            new_content: 新的消息内容

        Raises:
            DingTalkAPIError: 该接口暂不支持，调用方应回退到撤回重发
        """
        logger.warning(
            "机器人消息更新接口不可用，需回退到撤回重发 | message_id={}",
            message_id,
        )
        raise DingTalkAPIError(
            "钉钉机器人消息更新接口不可用，请使用撤回重发"
        )

    async def recall_message(
        self,
        message_id: str,
    ) -> bool:
        """
        撤回消息

        Args:
            message_id: 消息 ID

        Returns:
            是否撤回成功
        """
        token = await self.get_access_token()

        try:
            async with create_direct_client(timeout=10.0) as client:
                response = await client.post(
                    f"{self.NEW_API_BASE_URL}/v1.0/robot/groupMessages/recall",
                    headers={
                        "x-acs-dingtalk-access-token": token,
                        "Content-Type": "application/json",
                    },
                    json={
                        "processQueryKey": message_id,
                        "robotCode": self.robot_code,
                    },
                )
                response.raise_for_status()

            logger.info("撤回消息成功 | message_id={}", message_id)
            return True

        except Exception as e:
            logger.error("撤回消息失败 | message_id={} | error={}", message_id, str(e))
            return False

    def _get_msg_key(self, msg_type: str) -> str:
        """
        获取消息类型的 msgKey

        Args:
            msg_type: 消息类型

        Returns:
            对应的 msgKey
        """
        msg_key_map = {
            "text": "sampleText",
            "markdown": "sampleMarkdown",
            "action_card": "sampleActionCard",
            "link": "sampleLink",
        }
        return msg_key_map.get(msg_type, "sampleText")

    async def download_robot_image(self, download_code: str) -> bytes:
        """
        下载用户发给机器人的图片内容。

        两步流程（与官方 SDK 一致）：
        1. POST /v1.0/robot/messageFiles/download 用 downloadCode 换取临时下载 URL
        2. GET 该 URL 拿到图片字节

        Args:
            download_code: 消息 image 内容里的 downloadCode

        Returns:
            图片二进制内容

        Raises:
            DingTalkAPIError: 缺少参数、换取 URL 失败或下载失败
        """
        if not download_code:
            raise DingTalkAPIError("downloadCode 不能为空")

        token = await self.get_access_token()
        timeout = float(getattr(settings, "VISION_TIMEOUT", 60))

        try:
            async with create_direct_client(timeout=timeout) as client:
                # ── 1. 换取下载地址 ──
                resp = await client.post(
                    f"{self.NEW_API_BASE_URL}/v1.0/robot/messageFiles/download",
                    headers={
                        "x-acs-dingtalk-access-token": token,
                        "Content-Type": "application/json",
                    },
                    json={"robotCode": self.robot_code, "downloadCode": download_code},
                )
                resp.raise_for_status()
                download_url = (resp.json() or {}).get("downloadUrl")
                if not download_url:
                    raise DingTalkAPIError(f"未获取到图片下载地址: {resp.text[:200]}")

                # ── 2. 下载图片字节 ──
                file_resp = await client.get(download_url)
                file_resp.raise_for_status()
                content = file_resp.content
        except DingTalkAPIError:
            raise
        except Exception as e:
            logger.error("下载机器人图片失败 | error={}", str(e))
            raise DingTalkAPIError(f"下载机器人图片失败: {e}") from e

        if not content:
            raise DingTalkAPIError("下载到的图片为空")
        return content

    async def health_check(self) -> bool:
        """
        检查钉钉 API 是否可用

        Returns:
            True 表示可用，False 表示不可用
        """
        try:
            await self.get_access_token()
            return True
        except Exception:
            return False


# ============================================================================
# Stream 模式处理器
# ============================================================================

class DingTalkStreamHandler:
    """
    钉钉 Stream 模式消息处理器

    用于接收群内 @机器人 的消息。
    """

    def __init__(self, client: DingTalkClient):
        """
        初始化 Stream 处理器

        Args:
            client: 钉钉客户端
        """
        self.client = client
        self._message_callback = None

    def register_callback(self, callback) -> None:
        """
        注册消息回调函数

        Args:
            callback: 回调函数，签名 async def callback(message_data: dict) -> None
        """
        self._message_callback = callback
        logger.info("消息回调已注册")

    async def start(self) -> None:
        """
        启动 Stream 连接

        注意: 需要安装 dingtalk-stream SDK
        """
        try:
            from dingtalk_stream import AckMessage, ChatbotHandler, ChatbotMessage, Credential, OpenDingTalkStreamClient
        except ImportError:
            logger.error("请先安装 dingtalk-stream: pip install dingtalk-stream")
            raise DingTalkAPIError("dingtalk-stream 未安装")

        class MyHandler(ChatbotHandler):
            """自定义消息处理器"""

            def __init__(self, callback):
                super().__init__()
                self.callback = callback

            async def process(self, callback: ChatbotMessage):
                """处理收到的消息"""
                try:
                    message_data = {
                        "conversation_id": callback.conversation_id,
                        "sender_id": callback.sender_id,
                        "sender_nick": callback.sender_nick,
                        "text": callback.text.content if callback.text else "",
                        "message_id": callback.message_id,
                        "conversation_type": callback.conversation_type,
                    }

                    if self.callback:
                        await self.callback(message_data)

                    return AckMessage.STATUS_OK, "OK"
                except Exception as e:
                    logger.error("处理消息异常 | error={}", str(e))
                    return AckMessage.STATUS_SYSTEM_EXCEPTION, str(e)

        credential = Credential(self.client.app_key, self.client.app_secret)
        handler = MyHandler(self._message_callback)

        stream_client = OpenDingTalkStreamClient(credential)
        stream_client.register_callback_handler(
            ChatbotMessage.TOPIC,
            handler,
        )

        logger.info("启动钉钉 Stream 连接...")
        stream_client.start_forever()
