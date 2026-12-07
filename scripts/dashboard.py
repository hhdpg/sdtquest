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

