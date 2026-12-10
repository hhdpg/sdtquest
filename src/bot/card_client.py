"""互动卡片客户端（AI 卡片 / A2UI）。

在钉钉 AI 卡片上做「先出卡片、再逐段刷新」的流式回复，并用卡片按钮
承载 👍/👎 一键反馈。

为什么用 AI 卡片（A2UI）而不是普通互动卡片：
- 普通卡片受「卡片平台模板」约束，宽度/组件/正文 @ 高亮都不可控；
- AI 卡片用 A2UI JSON 定义结构（Column / Markdown / Button），可做宽卡片、
  正文 @ 高亮、按钮，且支持流式 update。

接口（与普通卡片不同）：
- POST /v1.0/card/ai/instances/createAndDeliver   创建并投放，首帧 PROCESSING
- PUT  /v1.0/card/ai/instances/update             更新（updateComponents/DataModel）
权限：AICard.Instance.Write。

卡片回调（按钮点击）仍走 Stream 的 Card_Callback_Router_Topic，
按钮用 action.event.context 携带 {kind, record_id, reason, stage} 等标识
（实测 event.name 不会回传，必须用 context）。

设计要点：
- 全部异步 httpx，异常自吞并返回失败，绝不打断问答链路；
- 失败时由上层回退到普通 Markdown 卡片，再失败回退纯文本；
- 不展示模型思考内容，只给正文。
"""

import json
from typing import Any
from uuid import uuid4

from loguru import logger

from src.config import settings
from src.infrastructure.external.dingtalk_client import DingTalkClient
from src.shared.http import create_direct_client

OPENAPI_ENDPOINT = "https://api.dingtalk.com"
CATALOG_ID = "https://dingtalk.com/card/a2ui/catalogs/public/catalog.json"

# ── 卡片视觉风格约定（固定下来，后续改卡按此保持一致）──
# 结构：Column(root, gap=10) > [CardHeader(theme=blue) + Markdown 正文 + 反馈区]
# - 头部固定用品牌标题（settings.CARD_TITLE），蓝色主题，不把问题塞进标题栏
# - 正文用 Markdown：小标题加粗独占一行、编号/列表条目间留空行、路径 → 两侧空格
# - 反馈区：👍 有帮助 / 👎 没解决 → 点没解决展开两行原因（每行 3 个，Row 排列）+ 提交按钮
# - 颜色/字号全部走 A2UI 设计 Token，不写死色值
CARD_HEADER_THEME = "blue"
CARD_ROOT_GAP = 10
CARD_SECTION_GAP = 8

# 「没解决」原因选项（参考原生 AI 助理的反馈原因）。
# 两阶段交互：点原因仅高亮选中（stage=select），点提交才落库（stage=submit）。
REASON_BUTTONS: list[dict[str, str]] = [
    {"id": "reason_mismatch", "reason": "内容不匹配"},
    {"id": "reason_incomplete", "reason": "内容不完整"},
    {"id": "reason_illogic", "reason": "表达不合逻辑"},
    {"id": "reason_bias", "reason": "存在事实偏差"},
    {"id": "reason_sensitive", "reason": "有敏感词或观点"},
    {"id": "reason_not_needed", "reason": "回答不是我想要的"},
]


def _surface_for(out_track_id: str) -> str:
    """
    由 outTrackId 推导固定的 surfaceId。

    A2UI 更新必须带创建时的同一个 surfaceId；把它做成 outTrackId 的纯函数，
    回调（可能跨进程/重启）无需依赖内存映射也能算出正确值。
    """
    return f"sdtqa-sfc-{out_track_id}"


class CardClient:
    """
    AI 卡片（A2UI）客户端。

    Attributes:
        dingtalk: 钉钉客户端（复用其 access_token 与 robot_code）
        answer_loader: 可选的异步回调，按 record_id 取回答正文。
            用于「已提交」态在跨进程/重启后重建正文——回调可能落到另一个
            副本，进程内缓存拿不到原正文。为 None 时退化为只用缓存。
    """

    # 进程内缓存上限：超出后按插入顺序淘汰一半，避免长期运行无限增长。
    _CACHE_LIMIT = 2000

    def __init__(self, dingtalk: DingTalkClient | None = None):
        """
        初始化卡片客户端。

        Args:
            dingtalk: 钉钉客户端，默认新建（用于取 token / robotCode）
        """
        self.dingtalk = dingtalk or DingTalkClient()
        # 卡片实例 -> 标题，完结/更新时复用
        self._cards: dict[str, str] = {}
        # 卡片实例 -> 完结正文，点击反馈时据此重绘「已提交」态
        self._contents: dict[str, str] = {}
        # 跨进程取正文的回调（record_id -> 正文）；生产由 main 注入
        self.answer_loader = None
        logger.info("CardClient 初始化")

    @staticmethod
    def _remember(cache: dict[str, str], key: str, value: str, limit: int) -> None:
        """写入进程内缓存；超出上限时淘汰最早插入的一半。"""
        cache[key] = value
        if len(cache) > limit:
            for k in list(cache)[: len(cache) - limit // 2]:
                cache.pop(k, None)

    @property
    def enabled(self) -> bool:
        """是否启用卡片（开关打开）。A2UI 不需要模板 ID。"""
        return bool(settings.CARD_ENABLED)

    # ── 创建并投放 ─────────────────────────────────────
    async def create_and_deliver(
        self,
        conversation_id: str,
        conversation_type: str,
        sender_staff_id: str,
        question_text: str = "",
        out_track_id: str = "",
        at_user_ids: list[str] | None = None,
        at_nick: str = "",
        card_at_user_ids: list[str] | None = None,
    ) -> str:
        """
        创建并投放一张「处理中」的 AI 卡片。

        Args:
            conversation_id: 群 openConversationId（群聊）
            conversation_type: "2" 群聊 / "1" 单聊
            sender_staff_id: 单聊接收人 staffId
            question_text: 用户问题（标题展示用）
            out_track_id: 外部唯一追踪 ID；为空时自动生成
            at_user_ids: 群聊投放 @ 提醒的 staffId 列表
            at_nick: @ 展示昵称
            card_at_user_ids: 正文 @ 高亮登记的 userId 列表

        Returns:
            outTrackId；失败返回空串
        """
        if not out_track_id:
            out_track_id = f"sdtqa-{uuid4().hex}"
        # surfaceId 由 outTrackId 确定性推导：后续更新（含跨进程/重启后的回调）
        # 都能算出同一 surface，不依赖进程内存映射。
        surface = _surface_for(out_track_id)

        token = await self._token()
        if not token:
            return ""

        title = settings.CARD_TITLE or (question_text[:40] if question_text else "回答")
        messages = self._initial_messages(surface, title)
        body: dict[str, Any] = {
            "outTrackId": out_track_id,
            "userIdType": 1,
            "openSpaceId": (
                f"dtv1.card//im_group.{conversation_id}"
                if conversation_type == "2"
                else f"dtv1.card//im_robot.{sender_staff_id}"
            ),
            "imGroupOpenSpaceModel": {"supportForward": False},
            "callbackType": "STREAM",
            "flowStatus": "PROCESSING",
            "protocolVersion": "1.0",
            "surfaceId": surface,
            "a2uiMessages": [json.dumps(m, ensure_ascii=False) for m in messages],
        }
        if conversation_type == "2":
            deliver: dict[str, Any] = {"robotCode": self.dingtalk.robot_code}
            if at_user_ids:
                deliver["atUserIds"] = {uid: (at_nick or uid) for uid in at_user_ids}
            body["imGroupOpenDeliverModel"] = deliver
        else:
            body["imRobotOpenDeliverModel"] = {"robotCode": self.dingtalk.robot_code}
        if card_at_user_ids:
            body["cardAtUserIds"] = list(card_at_user_ids)

        try:
            async with create_direct_client(timeout=15.0) as client:
                resp = await client.post(
                    f"{OPENAPI_ENDPOINT}/v1.0/card/ai/instances/createAndDeliver",
                    headers=self._headers(token),
                    json=body,
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "AI 卡片投放失败 | status={} | body={}",
                        resp.status_code, resp.text[:300],
                    )
                    return ""
            self._remember(self._cards, out_track_id, title, self._CACHE_LIMIT)
            logger.info(
                "AI 卡片已投放 | conv={} | track={}",
                conversation_id[:20], out_track_id[:20],
            )
            return out_track_id
        except Exception as e:
            logger.error("AI 卡片投放异常 | error={}", str(e))
            return ""

    # ── 流式更新正文 ───────────────────────────────────
    async def stream_text(
        self,
        out_track_id: str,
        content: str,
        finished: bool = False,
    ) -> None:
        """
        流式刷新正文（updateComponents 全量替换 Markdown 内容）。

        Args:
            out_track_id: 卡片 outTrackId
            content: 当前正文 Markdown
            finished: 是否完结态
        """
        await self._update(
            out_track_id,
            [{"id": "body", "component": "Markdown", "content": content}],
            flow_status="FINISH" if finished else "PROCESSING",
        )

    # ── 完结（正文 + 按钮）─────────────────────────────
    async def finish(
        self,
        out_track_id: str,
        content: str,
        record_id: str = "",
        title: str = "",
    ) -> None:
        """
        完结卡片：更新正文并挂上 👍/👎 反馈按钮。

        Args:
            out_track_id: 卡片 outTrackId
            content: 最终正文 Markdown
            record_id: 问答记录 ID（按钮回填用）
            title: 卡片标题（A2UI 无独立标题字段，仅日志用）
        """
        comps_title = title or self._cards.get(out_track_id) or settings.CARD_TITLE
        components: list[dict[str, Any]] = [
            # 显式设定 root.children，保证从任意前序状态恢复成「头部 + 正文 + 按钮」
            {"id": "root", "component": "Column",
             "children": ["header", "body", "actions"], "gap": CARD_ROOT_GAP},
            {"id": "header", "component": "CardHeader",
             "title": comps_title, "theme": CARD_HEADER_THEME},
            {"id": "body", "component": "Markdown", "content": content},
            {"id": "actions", "component": "Row", "gap": CARD_SECTION_GAP,
             "children": ["btn-yes", "btn-no"]},
        ]
        # 按钮动作：用 event.context 携带 kind + record_id（回调据此定位）。
        # 仅靠 event.name 时钉钉回调的 action.context 为空，带不出按钮标识。
        for cid, kind, label in (
            ("btn-yes", "resolved", "👍 有帮助"),
            ("btn-no", "useless", "👎 没解决"),
        ):
            components.append({
                "id": cid, "component": "Button",
                "variant": "primary" if cid == "btn-yes" else "default",
                "child": f"{cid}-label",
                "action": {"event": {
                    "name": "feedback",
                    "context": {"kind": kind, "record_id": record_id},
                }},
            })
            components.append({"id": f"{cid}-label", "component": "Text", "text": label})
        self._remember(self._contents, out_track_id, content, self._CACHE_LIMIT)
        await self._update(out_track_id, components, flow_status="FINISH")

    async def show_reasons(
        self,
        out_track_id: str,
        content: str,
        record_id: str = "",
        selected: str = "",
    ) -> None:
        """
        展开原因选择区：原因横向排列 + 提交按钮（参考图的两阶段交互）。

        全部用已验证的 Button 实现（不依赖未验证的 CheckBox 回传）：
        - 点某个原因 → 重绘本区，该原因变 primary 高亮，并记住选中项；
        - 点「提交」→ 带选中原因落库。

        Args:
            out_track_id: 卡片 outTrackId
            content: 当前正文 Markdown（空则用缓存）
            record_id: 问答记录 ID（按钮 context 回填用）
            selected: 当前选中的原因（用于高亮与提交）
        """
        base = content or self._contents.get(out_track_id, "")
        prompt = "\n\n---\n**请选择没解决的原因：**"

        # 原因分两行横向排列（每行 3 个），避免竖排占满整屏
        rows = [REASON_BUTTONS[0:3], REASON_BUTTONS[3:6]]
        row_ids = ["reasons_r1", "reasons_r2"]
        components: list[dict[str, Any]] = [
            # 必须同时更新 root.children，把原因区与提交按钮挂进组件树
            {"id": "root", "component": "Column",
             "children": ["header", "body", "reasons_r1", "reasons_r2", "submit_row"], "gap": CARD_SECTION_GAP},
            {"id": "header", "component": "CardHeader",
             "title": self._cards.get(out_track_id) or settings.CARD_TITLE, "theme": CARD_HEADER_THEME},
            {"id": "body", "component": "Markdown", "content": base + prompt},
        ]
        for rid, group in zip(row_ids, rows):
            components.append({"id": rid, "component": "Row", "gap": CARD_SECTION_GAP,
                               "children": [r["id"] for r in group]})
        for r in REASON_BUTTONS:
            is_sel = bool(selected) and r["reason"] == selected
            components.append({
                "id": r["id"], "component": "Button",
                "variant": "primary" if is_sel else "borderless",
                "child": f'{r["id"]}-label',
                # stage=select：仅重绘选中态，不提交
                "action": {"event": {"name": "reason", "context": {
                    "kind": "useless", "record_id": record_id,
                    "reason": r["reason"], "stage": "select",
                }}},
            })
            components.append({"id": f'{r["id"]}-label', "component": "Text", "text": r["reason"]})
        # 提交按钮：未选原因时置灰
        components.append({"id": "submit_row", "component": "Row", "gap": CARD_SECTION_GAP,
                           "children": ["submit-btn"]})
        components.append({
            "id": "submit-btn", "component": "Button", "variant": "primary",
            "disabled": not bool(selected), "child": "submit-btn-label",
            "action": {"event": {"name": "submit", "context": {
                "kind": "useless", "record_id": record_id,
                "reason": selected or "", "stage": "submit",
            }}},
        })
        components.append({"id": "submit-btn-label", "component": "Text", "text": "提交"})

        self._remember(self._contents, out_track_id, base, self._CACHE_LIMIT)
        await self._update(out_track_id, components, flow_status="FINISH")

    async def mark_submitted(
        self,
        out_track_id: str,
        content: str,
        kind: str,
        reason: str = "",
        record_id: str = "",
    ) -> None:
        """
        点击后把卡片改为「已提交」持久态：正文末尾追加确认行，按钮换为只读结果。

        用户点完按钮只看到一下转圈、卡片无变化，无法确认是否成功；这里用
        一次 updateComponents 把选中项写成 ✅ 选中、另一项保持原样，并禁用
        按钮交互，给出「已提交」提示。

        正文来源优先级：显式传入的 content > 进程内缓存 > 按 record_id 回库取。
        卡片回调可能落到**另一个副本**（多副本部署）或重启后的新进程，
        此时进程内缓存为空；只有回库才能拿到原正文，否则卡片会被刷成
        只剩「已提交」一行、答案丢失。

        Args:
            out_track_id: 卡片 outTrackId
            content: 当前正文 Markdown（可为空）
            kind: "resolved" / "useless"
            reason: 没解决时选择的原因（可选）
            record_id: 问答记录 ID（缓存缺失时回库重建正文用）
        """
        base = (
            content
            or self._contents.get(out_track_id, "")
            or await self._load_body(record_id)
        )
        chosen = "👍 有帮助" if kind == "resolved" else "👎 没解决"
        if reason:
            chosen = f"{chosen}（{reason}）"
        result_line = f"\n\n---\n✅ 已提交反馈：**{chosen}**，感谢你的反馈！"
        components: list[dict[str, Any]] = [
            # 同步收缩 root.children：提交后不再显示按钮/原因区
            {"id": "root", "component": "Column",
             "children": ["header", "body"], "gap": CARD_ROOT_GAP},
            {"id": "header", "component": "CardHeader",
             "title": self._cards.get(out_track_id) or settings.CARD_TITLE, "theme": CARD_HEADER_THEME},
            {"id": "body", "component": "Markdown", "content": base + result_line},
        ]
        self._remember(self._contents, out_track_id, base, self._CACHE_LIMIT)
        await self._update(out_track_id, components, flow_status="FINISH")

    async def _load_body(self, record_id: str) -> str:
        """
        按 record_id 取回答正文（跨进程/重启后重建卡片用）。

        answer_loader 由应用启动时注入（读取仓储）。未注入或查询失败时
        返回空串——此时卡片会只显示「已提交」一行，但仍不报错。

        Args:
            record_id: 问答记录 ID

        Returns:
            正文 Markdown；取不到返回空串
        """
        if not record_id or self.answer_loader is None:
            return ""
        import asyncio
        import inspect

        try:
            if inspect.iscoroutinefunction(self.answer_loader):
                body = await self.answer_loader(record_id)
            else:
                # 同步 loader（如 MySQL 仓储的 find_by_id）会阻塞事件循环，
                # 放线程池执行。注意必须先判断类型再 to_thread——直接
                # to_thread(lambda: body) 在参数已求值时不解决问题。
                body = await asyncio.to_thread(self.answer_loader, record_id)
            return str(body or "").strip()
        except Exception as e:
            logger.warning("卡片正文回库失败 | record={} | error={}", record_id[:8], e)
            return ""

    # ── 内部 ───────────────────────────────────────────
    async def _update(
        self,
        out_track_id: str,
        components: list[dict[str, Any]],
        flow_status: str,
    ) -> None:
        """调用 AI 卡片更新接口。"""
        token = await self._token()
        if not token:
            return
        surface = _surface_for(out_track_id)
        msg = {
            "version": "v1.0",
            "updateComponents": {"surfaceId": surface, "components": components},
        }
        body = {
            "outTrackId": out_track_id,
            # 幂等标识：重试保持不变
            "outUpdateId": f"{out_track_id}-{uuid4().hex[:8]}",
            "flowStatus": flow_status,
            "a2uiMessages": [json.dumps(msg, ensure_ascii=False)],
        }
        try:
            async with create_direct_client(timeout=15.0) as client:
                resp = await client.put(
                    f"{OPENAPI_ENDPOINT}/v1.0/card/ai/instances/update",
                    headers=self._headers(token),
                    json=body,
                )
                if resp.status_code >= 400:
                    logger.warning(
                        "AI 卡片更新失败 | status={} | body={}",
                        resp.status_code, resp.text[:200],
                    )
        except Exception as e:
            logger.warning("AI 卡片更新异常 | error={}", str(e))

    async def _token(self) -> str:
        """取 access_token，失败返回空串。"""
        try:
            return await self.dingtalk.get_access_token()
        except Exception as e:
            logger.warning("AI 卡片获取 token 失败 | error={}", str(e))
            return ""

    @staticmethod
    def _initial_messages(surface: str, title: str) -> list[dict[str, Any]]:
        """首帧 A2UI 消息：建 surface + 初始化数据 + 处理中组件。"""
        return [
            {"version": "v1.0", "createSurface": {"surfaceId": surface, "catalogId": CATALOG_ID}},
            {"version": "v1.0", "updateDataModel": {"surfaceId": surface, "path": "/", "value": {}}},
            {"version": "v1.0", "updateComponents": {"surfaceId": surface, "components": [
                {"id": "root", "component": "Column", "children": ["header", "body"], "gap": CARD_ROOT_GAP},
                {"id": "header", "component": "CardHeader", "title": title, "theme": CARD_HEADER_THEME},
                {"id": "body", "component": "Markdown", "content": "正在为你查找答案…"},
            ]}},
        ]

    @staticmethod
    def _headers(token: str) -> dict[str, str]:
        """构造开放接口请求头。"""
        return {
            "Content-Type": "application/json",
            "x-acs-dingtalk-access-token": token,
        }
