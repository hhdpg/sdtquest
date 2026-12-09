"""运营看板（Streamlit）：业务数据 + 运行指标一屏查看。

启动：
    uv sync --extra dashboard
    uv run streamlit run scripts/dashboard.py
    浏览器打开 http://localhost:8501

数据来源：
    · 业务数据：只读连接 SQLite question_records（不抢主服务写锁）
    · 运行指标：抓运行中应用的 GET /metrics（Prometheus 文本）

只读、容错：数据库/指标端点不可达时显示「无数据」而非崩溃。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import asyncio

import streamlit as st

from src.config import settings
from src.services.dashboard_data import (
    fetch_business_data,
    fetch_metrics,
    p95_from_histogram,
)
from src.services.metric_defs import GROUPS, explain

st.set_page_config(page_title="顺店通答疑看板", layout="wide")
st.title("顺店通答疑机器人 · 运营看板")

with st.sidebar:
    st.header("设置")
    days = st.slider("统计最近 N 天", 1, 30, 7)
    metrics_url = st.text_input(
        "指标地址 /metrics",
        value=settings.DASHBOARD_METRICS_URL,
        help="运行中机器人（src.main）的 /metrics 地址。"
             "注意默认 8000 端口极易被其他服务占用，"
             "请改用机器人实际监听端口，或留空只看业务数据。",
    )
    if st.button("刷新"):
        st.rerun()

biz = fetch_business_data(days=days)

# ── 业务总览 ──
st.subheader("业务总览")
if not biz["available"]:
    st.warning(
        f"未读到业务库（{settings.ANALYTICS_DB_PATH}）。"
        "请确认已产生问答记录，或检查 `ANALYTICS_DB_PATH` 配置。"
    )
else:
    s = biz["summary"]
    c1, c2, c3, c4 = st.columns(4)
    c1.metric("问答量", s["total"])
    c2.metric("成功率", f"{s['success_rate']:.0%}", help="status=success 占比")
    c3.metric("用户满意度", f"{s['satisfaction']:.0%}",
              help=f"已解决/有反馈（{s['feedback_count']} 条反馈）")
    c4.metric("未命中", s["no_match"], help="含 refusal/gap/low_relevance")

    if biz["by_day"]:
        st.caption("每日问答量")
        st.bar_chart({r["day"]: r["count"] for r in biz["by_day"]})

# ── 分类 & 高频 ──
col_left, col_right = st.columns(2)
with col_left:
    st.subheader("问题分类")
    if biz["categories"]:
        st.dataframe(
            [{"分类": k, "数量": v} for k, v in biz["categories"].items()],
            width="stretch", hide_index=True,
        )
    else:
        st.caption("无数据")
with col_right:
    st.subheader("高频问题 Top 10")
    if biz["top_questions"]:
        st.dataframe(biz["top_questions"], width="stretch", hide_index=True)
    else:
        st.caption("无数据")

# ── 未命中分型 & 未答问题 ──
col_a, col_b = st.columns(2)
with col_a:
    st.subheader("未命中分型")
    if biz["no_match_reason"]:
        label = {"refusal": "检索命中却拒答", "gap": "检索无结果",
                 "low_relevance": "候选未确认", "unknown": "旧记录无分型"}
        st.dataframe(
            [{"分型": label.get(k, k), "数量": v}
             for k, v in biz["no_match_reason"].items()],
            width="stretch", hide_index=True,
        )
    else:
        st.caption("无未命中记录")
with col_b:
    st.subheader("未答问题（知识库盲区）")
    if biz["unanswered"]:
        st.dataframe(biz["unanswered"], width="stretch", hide_index=True)
    else:
        st.caption("无")

st.divider()

# ── 运行指标 ──
st.subheader("运行指标")
st.caption(
    "数据来自运行中机器人的 /metrics。计数类为进程启动以来累计值，"
    "重启清零；用时看**趋势**，不要只看绝对值。"
)
metrics = asyncio.run(fetch_metrics(metrics_url))
if not metrics["available"]:
    st.info(f"指标端点不可达：{metrics_url}（应用未运行时正常）")
else:
    hists = metrics["histograms"]
    counters = metrics["counters"]

    # 顶部：三个耗时 p95
    col1, col2, col3 = st.columns(3)
    qa_p95 = p95_from_histogram(hists.get("sdt_qa_seconds", {}))
    rt_p95 = p95_from_histogram(hists.get("sdt_retrieval_seconds", {}))
    rk_p95 = p95_from_histogram(hists.get("sdt_rerank_seconds", {}))
    col1.metric("问答耗时 p95", f"{qa_p95:.2f}s" if qa_p95 else "—",
                help=explain("sdt_qa_seconds")["desc"])
    col2.metric("检索耗时 p95", f"{rt_p95:.2f}s" if rt_p95 else "—",
                help=explain("sdt_retrieval_seconds")["desc"])
    col3.metric("精排耗时 p95", f"{rk_p95:.2f}s" if rk_p95 else "—",
                help=explain("sdt_rerank_seconds")["desc"])

    # 按分组渲染：每组一个区块，指标名翻成中文 + 释义 + 当前值
    for group_key, group_title in GROUPS.items():
        # 收集该组的所有序列
        rows = []
        for raw_name, value in counters.items():
            meta = explain(raw_name)
            if not meta or meta["group"] != group_key:
                continue
            # 从带标签的序列名里取出标签，作为「细分」；无标签显示 —
            detail = "—"
            if "{" in raw_name:
                detail = raw_name[raw_name.index("{") + 1: raw_name.rindex("}")]
            rows.append({
                "指标": meta["label"],
                "细分": detail or "—",
                "当前值": value,
                "含义": meta["desc"],
                "正常范围": meta["expect"],
            })
        # 直方图组的 p95 也补一条
        for hname in ("sdt_qa_seconds", "sdt_retrieval_seconds", "sdt_rerank_seconds"):
            meta = explain(hname)
            if meta and meta["group"] == group_key:
                p95 = p95_from_histogram(hists.get(hname, {}))
                if p95:
                    rows.append({"指标": meta["label"], "细分": "p95",
                                 "当前值": round(p95, 3), "含义": meta["desc"],
                                 "正常范围": meta["expect"]})
        if not rows:
            continue
        st.markdown(f"**{group_title}**")
        st.dataframe(rows, width="stretch", hide_index=True)

    with st.expander("原始指标文本（Prometheus 格式，供运维/告警核对）"):
        st.code(metrics["raw_text"], language="text")

st.divider()
# 页面顺序执行：函数定义在下方，调用放在文件末尾（见最后一行）。


@st.cache_resource
def _get_card_lookup():
    """进程级缓存 CardLookup（含已加载的 245 张卡与打分器）。

    Streamlit 每次交互都会重跑脚本；若每轮都 new CardLookup 会反复解析
    全部 YAML。cache_resource 让实例跨 rerun 复用；卡片目录变更由
    CardLookup 内部的 mtime 签名自动感知并重载。
    """
    from src.services.card_lookup import CardLookup

    return CardLookup("data/cards")


def _render_review_page() -> None:
    """补卡待审页：编辑骨架草稿 → 校验 → 通过（写入 data/cards）/ 拒绝。

    只有「通过」会写卡片文件，且必须先过校验；amend（相似卡）草稿不会
    覆盖老卡，只产出一个合并建议文件，由人工并入。
    """
    st.header("补卡待审")
    st.caption(
        "这些是机器人答不上来（或用户反馈「没解决」）的问题。在下面表单里"
        "填写答案即可，无需改任何代码或 YAML。简单问答只需填标题+一句话答案。"
    )

    try:
        from src.config import settings as _s
        from src.infrastructure.review_queue import ReviewQueue as _RQ
        from src.services.review_actions import ReviewActions as _RA

        queue = _RQ(_s.REVIEW_QUEUE_DB_PATH)
        actions = _RA(queue, cards_dir="data/cards")
    except Exception as e:  # 队列库不可用时给提示而非崩溃
        st.warning(f"审核队列不可用：{e}")
        return

    stats = queue.stats()
    c1, c2, c3 = st.columns(3)
    c1.metric("待审", stats.get("pending", 0))
    c2.metric("已通过", stats.get("approved", 0))
    c3.metric("已拒绝", stats.get("rejected", 0))

    reviewer = st.text_input("审核人（记录用）", value="", key="reviewer")

    if st.button("重建索引（应用已通过的卡片）", key="rebuild_index"):
        _run_rebuild_index()

    _render_collection_cleanup()

    pending = queue.list_pending(limit=50)
    if not pending:
        st.info("没有待审草稿。夜间任务会在次日 3:00 生成。")
        return

    for d in pending:
        mode_cn = "改老卡" if d["mode"] == "amend" else "补新卡"
        head = f"【{mode_cn}】{d['question'][:50]}（被问 {d['count']} 次）"
        with st.expander(head):
            if d.get("similar_card"):
                st.caption(f"相似卡：{d['similar_card']}（优先考虑并入此卡）")
            key = d["draft_id"]
            _render_draft_form(actions, d, key, reviewer)

            reason = st.text_input("拒绝原因（拒绝后夜间不再重复生成）", key=f"rj_{key}")
            if st.button("拒绝", key=f"rjbtn_{key}"):
                if actions.reject(key, reviewer=reviewer, reason=reason):
                    st.warning("已拒绝")
                    st.rerun()
                else:
                    st.error("拒绝失败")


def _render_draft_form(actions, draft: dict, key: str, reviewer: str) -> None:
    """把一条草稿渲染成中文表单（非技术人可直接填，无需看 YAML）。"""
    from src.services import card_form

    # 从草稿 YAML 还原成表单初值；amend 时保留原卡未在表单暴露的字段
    try:
        base_card = actions.parse(draft)
    except Exception:
        base_card = {}
    init = card_form.card_to_form(base_card)
    if not init.get("_question"):
        init["_question"] = draft.get("question", "")

    kind_label = st.radio(
        "这是什么类型的知识？",
        options=["简单问答（一句话能答清）", "完整业务卡（流程/规则/排障）"],
        index=0 if init["kind"] == card_form.SIMPLE else 1,
        key=f"kind_{key}",
        horizontal=True,
    )
    kind = card_form.SIMPLE if kind_label.startswith("简单") else card_form.FULL

    title = st.text_input(
        "问题标题（用户会怎么问）", value=init["title"] or draft.get("question", ""),
        key=f"title_{key}",
    )

    # ── 自动查重：新建前先看现有卡池里有没有「像同一件事」的卡 ──
    merge_target, had_similar, answer_mode = _render_dedup(
        key, title or init["_question"], base_card,
    )

    one_liner = st.text_input(
        "一句话答案（≤80 字，说结论）", value=init["one_liner"], key=f"one_{key}",
    )
    body = st.text_area(
        "详细说明（简单问答可只写一句；完整卡要写清楚）",
        value=init["body"], height=140, key=f"body_{key}",
    )

    with st.expander("高级选项（选填，一般不填也能入库）"):
        id_hint = st.text_input(
            "卡片ID后缀（选填，英文/数字，如 qiwetongbu；不填自动生成）",
            value=init.get("card_id_hint", ""), key=f"cid_{key}",
        )
        patterns = st.text_area(
            "其它问法（一行一个，系统也会自动从问题生成）",
            value=init["question_patterns"], height=80, key=f"pat_{key}",
        )
        module = st.text_input("所属模块（如 组织/订单）", value=init["module"], key=f"mod_{key}")
        source = st.text_area(
            "来源（文档名或后端模块，一行一个）", value=init["source_ref"],
            height=70, key=f"src_{key}",
        )
        owner = st.text_input("负责人", value=init["owner"], key=f"own_{key}")
        expires = st.text_input("有效期（YYYY-MM-DD，可空）", value=init["expires_at"], key=f"exp_{key}")

    form = {
        "kind": kind,
        "title": title,
        "one_liner": one_liner,
        "body": body,
        "question_patterns": patterns,
        "module": module,
        "source_ref": source,
        "owner": owner or reviewer,
        "expires_at": expires,
        "card_id_hint": id_hint,
        "_question": init["_question"],
    }

    b1, b2 = st.columns(2)
    if b1.button("保存", key=f"save_{key}"):
        actions.save_edit(key, card_form.form_to_yaml(form, base_card=base_card))
        st.success("已保存")

    # ── 通过：按查重结果决定「并入老卡」还是「新建卡」 ──
    if merge_target:
        # 有高度相似卡：默认并入，无需额外确认
        approve_label = f"通过（并入 {merge_target}）"
        can_approve = True
    elif had_similar:
        # 查重有相似卡但用户选了「新建」→ 必须显式确认（防误建同质卡）
        approve_label = "通过（新建卡）"
        can_approve = st.checkbox(
            "我已确认这是**全新知识**（上面的相似卡都不覆盖这个问题），需要新建",
            key=f"newck_{key}",
        )
    else:
        # 查重没找到相似卡：直接允许新建
        approve_label = "通过（新建卡）"
        can_approve = True
    if b2.button(approve_label, key=f"appr_{key}", disabled=not can_approve):
        # 只在「答案会被采用」时校验答案；只并入问法时不该拦占位符。
        keep_only = bool(merge_target) and answer_mode == "keep"
        errs = [] if keep_only else card_form.validate_form(form)
        if errs:
            st.error("还不能入库：\n- " + "\n- ".join(errs))
        else:
            actions.save_edit(key, card_form.form_to_yaml(form, base_card=base_card))
            if merge_target:
                _approve_merge(actions, key, merge_target, reviewer, answer_mode)
            else:
                ok, msg = actions.approve(key, reviewer=reviewer)
                (st.success if ok else st.error)(msg)
                if ok:
                    st.rerun()


def _render_dedup(key: str, text: str, base_card: dict) -> tuple[str | None, bool, str]:
    """
    显示最相似的 1~3 张已有卡（含完整答案），决定「并入老卡」还是「新建」。

    Returns:
        (合并目标 card_id 或 None, 是否存在相似卡, 答案处理方式 keep/replace)
    """
    similar = _get_card_lookup().find(text, top_k=3) if text else []
    # 排除自身（amend 场景下 base_card 可能是老卡本身）
    self_id = str(base_card.get("card_id") or "") if base_card else ""
    similar = [s for s in similar if s["card_id"] != self_id]

    if not similar:
        st.caption("查重：现有卡池里没有明显相关的卡。")
        return None, False, "keep"

    top = similar[0]
    st.markdown("**查重结果：已有相似知识（请核对老卡答案是否一致）**")
    for s in similar:
        flag = "⚠️ 高度相似" if s["merge_suggested"] else "可能相关"
        with st.expander(f"{flag}（{s['score']}）`{s['card_id']}` 《{s['title'][:30]}》"):
            st.caption("老卡的一句话说答案：")
            st.info(s.get("one_liner") or "（无）")
            st.caption("老卡的详细说明：")
            st.text(s.get("body") or "（无）")
            if s.get("anchors"):
                st.caption("老卡已有问法：" + "、".join(s["anchors"][:12]))

    if top["merge_suggested"]:
        # 默认并入老卡
        choice = st.radio(
            "本次怎么处理？（默认并入老卡，避免同质卡膨胀）",
            options=[f"并入老卡 {top['card_id']}", "其它相似卡…", "确实是全新知识，新建卡"],
            key=f"merge_choice_{key}",
        )
        if choice.startswith("并入"):
            return top["card_id"], True, _answer_mode_choice(key)
        if choice == "其它相似卡…":
            ids = [s["card_id"] for s in similar]
            picked = st.selectbox("选择并入的目标卡", ids, key=f"merge_pick_{key}")
            return picked, True, _answer_mode_choice(key)
        # 选了新建：返回 None（had_similar=True），由调用方要求勾选确认
        return None, True, "keep"
    return None, True, "keep"


def _answer_mode_choice(key: str) -> str:
    """并入时让审核人员选择答案怎么处理。默认「只并问法、不动老卡答案」。"""
    mode = st.radio(
        "老卡的答案怎么处理？",
        options=[
            "只并入问法（老卡答案是对的，保持不变）",
            "用我上面的答案更新老卡（老卡答案过时/不全）",
        ],
        key=f"ansmode_{key}",
    )
    return "replace" if mode.startswith("用我上面的答案") else "keep"


def _approve_merge(actions, key: str, target_id: str, reviewer: str, answer_mode: str) -> None:
    """执行「并入老卡」：把草稿标记为 amend 并指向目标卡，再走 approve。"""
    from src.services.card_lookup import CardLookup  # noqa: F401  (保持导入一致性)

    try:
        actions.queue.set_mode(key, "amend", target_id)
    except Exception:
        pass
    ok, msg = actions.approve(key, reviewer=reviewer, answer_mode=answer_mode)
    (st.success if ok else st.error)(msg)
    if ok:
        st.rerun()


def _run_rebuild_index() -> None:
    """蓝绿重建索引：建新版本集合、切指针，然后尝试热切换在线服务。

    - 构建写新集合（不删旧），旧版本磁盘数据保留可回滚；
    - 构建成功后指针切到新集合；
    - 再调在线服务 /api/admin/kb/switch 热切换，做到不重启立即生效。
    """
    import subprocess
    with st.spinner("蓝绿重建索引中（可能需要数十秒）…"):
        try:
            proc = subprocess.run(
                ["uv", "run", "scripts/build_index.py", "--provider", "all"],
                capture_output=True, text=True, timeout=600,
            )
        except Exception as e:
            st.error(f"重建失败：{e}")
            return
    if proc.returncode != 0:
        st.error(f"重建失败（exit={proc.returncode}）：\n{proc.stderr[-1000:]}")
        return

    # 构建脚本已把指针切好；这里读取新指针，并尝试通知在线服务热切换。
    try:
        from src.rag.kb_pointer import read_pointer
        active = read_pointer()
    except Exception:
        active = {}

    base = settings.DASHBOARD_METRICS_URL.rsplit("/metrics", 1)[0]
    switched, failed = [], []
    for provider, coll in active.items():
        try:
            import httpx

            resp = httpx.post(
                f"{base}/api/admin/kb/switch",
                json={"collection": coll},
                timeout=30.0,
            )
            if resp.status_code == 200:
                switched.append(coll)
            else:
                failed.append(f"{coll}: HTTP {resp.status_code} {resp.text[:120]}")
        except Exception as e:
            failed.append(f"{coll}: {str(e)[:120]}")

    if switched:
        st.success(f"索引已重建并热切换：{', '.join(switched)}")
    elif failed:
        st.warning(
            "索引已重建、指针已切，但在线服务热切换未成功（多为服务未运行）：\n- "
            + "\n- ".join(failed)
            + "\n\n服务重启后会按新指针生效。"
        )
    else:
        st.success("索引已重建、指针已切（未检测到在线服务，重启后生效）")


def _render_collection_cleanup() -> None:
    """集合管理：查看版本、一键切换活跃集合、清理旧版本。

    - 每个集合一行，非活跃的可点「切换到此集合」；
    - 活跃集合与默认兜底集合不可删除（UI + 服务端双重保护）；
    - 删除 = 清理过期旧版本，回收磁盘。
    """
    from src.services import kb_admin

    st.divider()
    st.markdown("**集合管理（blue-green 版本切换 / 清理）**")
    st.caption(
        "「切换」把线上检索切到该集合（立即生效，不重启）；"
        "「删除」清理过期旧版本回收磁盘。**活跃集合与默认兜底集合不可删除。**"
    )

    try:
        items = kb_admin.list_collections()
    except Exception as e:
        st.warning(f"读取集合失败：{e}")
        return

    if not items:
        st.caption("没有集合")
        return

    st.dataframe(
        [
            {
                "集合": it["collection"],
                "条数": it["count"],
                "状态": ("活跃" if it["active"] else "") + ("（默认）" if it["default"] else ""),
                "可删": "是" if it["deletable"] else "否",
            }
            for it in items
        ],
        width="stretch", hide_index=True,
    )

    # ── 切换：给每个非活跃、非空的集合一个切换按钮 ──
    switchable = [
        it for it in items
        if not it["active"] and it["count"] > 0
    ]
    if switchable:
        st.markdown("切换活跃集合：")
        cols = st.columns(min(len(switchable), 3))
        for i, it in enumerate(switchable):
            name = it["collection"]
            with cols[i % len(cols)]:
                if st.button(f"切到 {name}（{it['count']} 条）", key=f"switch_{name}"):
                    _do_switch_collection(name)
                    st.rerun()
    else:
        st.caption("没有其它可切换的非空集合。")

    # ── 清理：勾选删除旧版本 ──
    deletable = [it["collection"] for it in items if it["deletable"]]
    if not deletable:
        st.caption("当前没有可清理的旧版本集合。")
        return

    picked = st.multiselect(
        "勾选要删除的旧版本集合（仅非活跃、非默认可选）",
        options=deletable,
        key="cleanup_pick",
    )
    if st.button("删除勾选的旧集合", key="cleanup_delete", disabled=not picked):
        result = kb_admin.delete_collections(picked)
        if result["deleted"]:
            st.success(f"已删除：{', '.join(result['deleted'])}")
        for s in result["skipped"]:
            st.warning(f"跳过 {s['collection']}：{s['reason']}")
        st.rerun()


def _do_switch_collection(collection: str) -> None:
    """界面「切换到此集合」：先写磁盘指针，再通知在线服务热切换。

    两步都要做：
    1. 写 data/active_kb.json（持久，重启后仍生效）；
    2. POST /api/admin/kb/switch（在线进程立即生效，不重启）。
    服务未运行时只写指针，下次启动按指针生效。
    """
    import httpx

    from src.config import settings

    # 推断是哪个 provider 的集合：glm 集合名含 _glm
    provider = "glm" if "glm" in collection.lower() else "local"
    try:
        from src.rag.kb_pointer import set_active_collection
        set_active_collection(provider, collection)
    except Exception as e:
        st.error(f"写指针失败：{e}")
        return

    base = settings.DASHBOARD_METRICS_URL.rsplit("/metrics", 1)[0]
    try:
        resp = httpx.post(
            f"{base}/api/admin/kb/switch",
            json={"collection": collection}, timeout=30.0,
        )
        if resp.status_code == 200:
            st.success(f"已切换并生效：{collection}")
        else:
            st.warning(
                f"指针已切到 {collection}，但在线服务未确认（HTTP {resp.status_code}）。"
                "服务重启后按指针生效。"
            )
    except Exception as e:
        st.warning(f"指针已切到 {collection}，但在线服务不可达（{str(e)[:80]}），重启后生效。")



# 末尾调用：Streamlit 自上而下执行，审核页函数定义在上方，这里渲染。
_render_review_page()
