"""互动卡片客户端。

在钉钉 AI Markdown 卡片上做「先出卡片、再逐段刷新」的流式回复，
并用卡片按钮承载 👍/👎 一键反馈。

为什么不用 SDK 的 AICardReplier：
- 它依赖 DingTalkStreamClient 的 credential 与 access_token，且 callback 基于
  「incoming_message」，而我们拿到的是 router 解析后的普通字典；
- 它内部用阻塞 `requests`，会卡主事件循环。

这里直接用 httpx 异步调用同样的开放接口：
- POST /v1.0/card/instances       创建卡片实例
- POST /v1.0/card/instances/deliver  投放到会话
- PUT  /v1.0/card/streaming       流式追加/全量刷新正文
- PUT  /v1.0/card/instances       整卡更新（完结态带按钮）

卡片回调（按钮点击）由 router 注册 Card_Callback_Router_Topic 接收。
"""

from typing import Any

from loguru import logger

from src.config import settings
from src.infrastructure.external.dingtalk_client import DingTalkClient
from src.shared.http import create_direct_client

# 钉钉开放接口域名（与 SDK utils.DINGTALK_OPENAPI_ENDPOINT 一致）
OPENAPI_ENDPOINT = "https://api.dingtalk.com"


class CardClient:
    """
    互动卡片客户端。

    负责卡片实例的创建、投放、流式刷新与完结。

    Attributes:
        dingtalk: 钉钉客户端（复用其 access_token 与 robot_code）
    """

    def __init__(self, dingtalk: DingTalkClient | None = None):
        """
        初始化卡片客户端。

        Args:
            dingtalk: 钉钉客户端，默认新建（用于取 token / robotCode）
        """
        self.dingtalk = dingtalk or DingTalkClient()
        logger.info("CardClient 初始化")

    @property
    def enabled(self) -> bool:
        """是否启用卡片（开关打开且配置了模板 ID）。"""
        return bool(settings.CARD_ENABLED and settings.CARD_TEMPLATE_ID)

    async def create_and_deliver(
        self,
        conversation_id: str,
        conversation_type: str,
        sender_staff_id: str,
        card_data: dict[str, Any],
        out_track_id: str,
    ) -> str:
        """
        创建并投放卡片实例。

        Args:
            conversation_id: 会话 ID（群 openConversationId）
            conversation_type: "2" 群聊 / "1" 单聊
            sender_staff_id: 单聊时的接收人 staffId
            card_data: 卡片参数（cardParamMap）
            out_track_id: 卡片实例外部唯一追踪 ID

        Returns:
            outTrackId（钉钉卡片实例 ID）；失败返回空串

        Raises:
            DingTalkAPIError: 获取 token 失败等致命错误
        """
        try:
            token = await self.dingtalk.get_access_token()
        except Exception as e:
            logger.warning("卡片获取 token 失败 | error={}", str(e))
            return ""
        body: dict[str, Any] = {
            "cardTemplateId": settings.CARD_TEMPLATE_ID,
            "outTrackId": out_track_id,
            "cardData": {"cardParamMap": card_data},
            # STREAM：按钮回调走 Stream 长连接（router 已注册卡片主题）
            "callbackType": "STREAM",
            "imGroupOpenSpaceModel": {"supportForward": True},
            "imRobotOpenSpaceModel": {"supportForward": True},
        }
        if conversation_type == "2":
            body["openSpaceId"] = f"dtv1.card//IM_GROUP.{conversation_id}"
            body["imGroupOpenDeliverModel"] = {"robotCode": self.dingtalk.robot_code}
        else:
            body["openSpaceId"] = f"dtv1.card//IM_ROBOT.{sender_staff_id}"
            body["imRobotOpenDeliverModel"] = {"spaceType": "IM_ROBOT"}

        try:
            async with create_direct_client(timeout=15.0) as client:
                resp = await client.post(
                    f"{OPENAPI_ENDPOINT}/v1.0/card/instances/createAndDeliver",
                    headers=self._headers(token),
                    json=body,
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "卡片创建失败 | status={} | body={}",
                        resp.status_code, resp.text[:200],
                    )
                    return ""
            logger.info("卡片已投放 | conv={} | track={}", conversation_id[:20], out_track_id[:20])
            return out_track_id
        except Exception as e:
            logger.error("卡片投放异常 | error={}", str(e))
            return ""

    async def stream_text(
        self,
        out_track_id: str,
        content: str,
        finished: bool = False,
    ) -> None:
        """
        流式刷新卡片正文（全量替换 msgContent）。

        Args:
            out_track_id: 卡片实例 ID
            content: 当前完整正文
            finished: 是否完结态
        """
        try:
            token = await self.dingtalk.get_access_token()
        except Exception as e:
            logger.warning("卡片获取 token 失败 | error={}", str(e))
            return
        body = {
            "outTrackId": out_track_id,
            "guid": out_track_id,
            "key": "msgContent",
            "content": content,
            "isFull": True,
            "isFinalize": finished,
            "isError": False,
        }
        try:
            async with create_direct_client(timeout=15.0) as client:
                resp = await client.put(
                    f"{OPENAPI_ENDPOINT}/v1.0/card/streaming",
                    headers=self._headers(token),
                    json=body,
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "卡片流式刷新失败 | status={} | body={}",
                        resp.status_code, resp.text[:200],
                    )
        except Exception as e:
            logger.warning("卡片流式刷新异常 | error={}", str(e))

    async def finish(
        self,
        out_track_id: str,
        content: str,
        buttons: list[dict[str, Any]] | None = None,
    ) -> None:
        """
        完结卡片：整体更新正文并挂上反馈按钮。

        Args:
            out_track_id: 卡片实例 ID
            content: 最终正文
            buttons: 按钮列表（sys_full_json_obj.msgButtons 结构）
        """
        try:
            token = await self.dingtalk.get_access_token()
        except Exception as e:
            logger.warning("卡片获取 token 失败 | error={}", str(e))
            return
        card_data: dict[str, Any] = {"msgContent": content, "flowStatus": "3"}
        order = ["msgTitle", "msgContent", "staticMsgContent", "msgButtons"]
        sys_json: dict[str, Any] = {"order": order}
        if buttons:
            sys_json["msgButtons"] = buttons
        card_data["sys_full_json_obj"] = _json_dumps(sys_json)

        body = {
            "outTrackId": out_track_id,
            "cardData": {"cardParamMap": card_data},
        }
        try:
            async with create_direct_client(timeout=15.0) as client:
                resp = await client.put(
                    f"{OPENAPI_ENDPOINT}/v1.0/card/instances",
                    headers=self._headers(token),
                    json=body,
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "卡片完结更新失败 | status={} | body={}",
                        resp.status_code, resp.text[:200],
                    )
        except Exception as e:
            logger.warning("卡片完结更新异常 | error={}", str(e))

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        """构造开放接口请求头。"""
        return {
            "Content-Type": "application/json",
            "x-acs-dingtalk-access-token": token,
        }


def _json_dumps(obj: Any) -> str:
    """紧凑 JSON 序列化（保留中文）。"""
    import json

    return json.dumps(obj, ensure_ascii=False)


def build_feedback_buttons(record_id: str) -> list[dict[str, Any]]:
    """
    构造「已解决 / 未解决」反馈按钮。

    按钮点击回调里通过 request 携带 record_id，落到对应问答记录。
    钉钉卡片按钮结构：{text, color, id, request: true}。

    Args:
        record_id: 问答记录 ID（点击后回填反馈用）

    Returns:
        msgButtons 列表
    """
    return [
        {"text": "✅ 已解决", "color": "blue", "id": f"feedback_resolved:{record_id}", "request": True},
        {"text": "❌ 未解决", "color": "gray", "id": f"feedback_useless:{record_id}", "request": True},
    ]
