"""自我进化洞察服务模块。

从群内问答记录里发现「机器人回答不了」的问题，并分型归类，形成夜间洞察报告。

两类未命中，处理方式完全不同:
- refusal（检索命中却被拒答）：知识其实在库里，是提示词/作答环节误伤，
  优先调优即可救回，不需要补知识。
- gap（检索无结果）：库里真的没有，需要补卡片。

设计边界:
- 本服务只做「发现问题 + 归类 + 出报告」，**不自动写知识卡**。
  业务真相以后端为准，自动生成卡片会污染检索库，必须人工审核后入库。
"""

from collections import Counter
from datetime import date

from loguru import logger

# 每类最多列出多少条示例问题
_SAMPLE_LIMIT = 10


class EvolutionService:
    """自我进化洞察服务。

    Attributes:
        question_repo: 问题仓储（读取未命中记录）
    """

    def __init__(self, question_repo: object):
        """
        初始化洞察服务。

        Args:
            question_repo: 实现 list_no_match / no_match_breakdown 的仓储
        """
        self.question_repo = question_repo

    def breakdown(self, days: int = 7) -> dict[str, int]:
        """
        L0：未命中分型统计。

        Args:
            days: 统计最近 N 天

        Returns:
            {"refusal": n, "gap": n, "unknown": n}
        """
        data = self.question_repo.no_match_breakdown(days=days)
        logger.info("未命中分型统计 | days={} | {}", days, data)
        return data

    def build_insight_report(self, days: int = 7) -> str:
        """
        生成夜间洞察报告（Markdown）。

        Args:
            days: 统计最近 N 天

        Returns:
            Markdown 文本
        """
        breakdown = self.breakdown(days=days)
        total = sum(breakdown.values())
        refusal = breakdown.get("refusal", 0)
        gap = breakdown.get("gap", 0)
        unknown = breakdown.get("unknown", 0)

        # 全量「没用」反馈（含 success 回答）：这是「答得很简陋 / 答非所问」
        # 的主要发现渠道 —— 状态是 success，但用户并不满意。
        # 必须在「无未命中」的早退之前取，否则这类问题会被整体吞掉。
        useless_all = self.question_repo.list_useless_feedback(days=days, limit=500)
        success_useless = [i for i in useless_all if i.get("status") == "success"]

        if total == 0 and not success_useless:
            return f"# 知识库洞察（近 {days} 天）\n\n近 {days} 天没有未命中的问题，状态良好。"

        lines = [f"# 知识库洞察（近 {days} 天，截至 {date.today().isoformat()}）", ""]
        lines.append(f"未命中合计 **{total}** 条，分两类处理：")
        lines.append("")
        lines.append(f"- **误伤（检索命中却拒答）**：{refusal} 条 —— 知识在库里，优先调提示词即可救回")
        lines.append(f"- **真缺知识（检索无结果）**：{gap} 条 —— 需要补卡片")
        if unknown:
            lines.append(f"- **历史遗留（无分型）**：{unknown} 条 —— 旧版本记录，仅供参考")
        lines.append("")

        # 误伤类：列出问题，提示去调优
        refusal_items = self.question_repo.list_no_match(days=days, limit=_SAMPLE_LIMIT, reason="refusal")
        if refusal_items:
            lines.append("## 需要调优（检索命中却拒答）")
            lines.append("这些问题检索到了卡片却被判定没资料，多半是提示词过保守，可先自查：")
            for item in refusal_items[:_SAMPLE_LIMIT]:
                lines.append(f"- {item['question'][:60]}")
            lines.append("")

        # 缺知识类：列出问题 + 是否已有用户反馈
        gap_items = self.question_repo.list_no_match(days=days, limit=_SAMPLE_LIMIT, reason="gap")
        if gap_items:
            lines.append("## 需要补知识（检索无结果）")
            lines.append("这些问题库里没有，建议补卡片（业务口径以后端为准）：")
            for item in gap_items[:_SAMPLE_LIMIT]:
                solved = "（用户反馈已解决）" if item.get("feedback") == "resolved" else ""
                lines.append(f"- {item['question'][:60]}{solved}")
            lines.append("")

        # 用户反馈汇总：已解决的问答是补充知识的最佳素材
        all_items = self.question_repo.list_no_match(days=days, limit=500)
        resolved = [i for i in all_items if i.get("feedback") == "resolved"]
        useless = [i for i in all_items if i.get("feedback") == "useless"]
        if resolved or useless:
            lines.append("## 用户反馈")
            lines.append(f"- 标记「已解决」：{len(resolved)} 条（可提炼为知识卡）")
            lines.append(f"- 标记「没用」：{len(useless)} 条（需重点跟进）")
            lines.append("")

        # 全量「没用」反馈（含 success 回答）：这是「答得很简陋 / 答非所问」
        # 的主要发现渠道 —— 状态是 success，但用户并不满意。
        if success_useless:
            lines.append("## 答非所问 / 太简陋（标记「没用」但状态为成功）")
            lines.append("这些回答没被拒答，但用户认为没用，"
                         "优先查卡内容是否太薄或召回错卡：")
            for item in success_useless[:_SAMPLE_LIMIT]:
                lines.append(f"- {item['question'][:60]}")
            lines.append("")

        # 高频问题归类：按问题的前若干字粗聚类，找出反复出现的主题
        top_themes = self._top_themes(all_items)
        if top_themes:
            lines.append("## 高频未命中主题")
            for theme, count in top_themes:
                lines.append(f"- {theme}（{count} 次）")
            lines.append("")

        lines.append("> 本报告只做发现与归类；补卡请以后端实际行为为准，审核后再入库。")
        report = "\n".join(lines)

        logger.info(
            "洞察报告生成完成 | days={} | total={} | refusal={} | gap={}",
            days, total, refusal, gap,
        )
        return report

    @staticmethod
    def _top_themes(items: list[dict], top_n: int = 5) -> list[tuple[str, int]]:
        """
        对未命中问题做粗略主题聚类（取问题前 8 字，同前缀视为同主题）。

        Args:
            items: 未命中记录列表
            top_n: 返回前 N 个主题

        Returns:
            [(主题前缀, 次数)]，按次数降序
        """
        counter: Counter[str] = Counter()
        for item in items:
            text = (item.get("question") or "").strip()
            if len(text) < 4:
                continue
            # 取前 6 字做粗聚类：「怎么创建订单」与「怎么创建订单啊」归为一类
            counter[text[:6]] += 1
        # 只保留出现 2 次以上的，避免全是单条噪声
        repeated = [(k, v) for k, v in counter.most_common() if v >= 2]
        return repeated[:top_n]
