"""答案接地校验（句子级回链）单测。

锁住三件事：
    · 凭空造的标识符/数字能被抓到；
    · 上下文里真实存在的 UI 名（含 markdown 强调、全角符号）不误报；
    · 菜单路径按分段顺序校验——顺序对则过、顺序错则抓。
"""

import pytest

from src.services.answer_grounding import (
    GroundingResult,
    extract_specific_items,
    verify_grounding,
)


class TestExtract:
    def test_extracts_identifier_quoted_number(self):
        ans = "传参数 `password`，在「订单管理 → 新建订单」里填，超过 30天 不能取消。"
        items = extract_specific_items(ans)
        kinds = {it.kind for it in items}
        texts = {it.text for it in items}
        assert "identifier" in kinds
        assert "path" in kinds
        assert "30天" in texts

    def test_dedupes(self):
        items = extract_specific_items("`password` 和 password 是同一个")
        # `password` 抽取为 identifier；重复归一化后只留一个
        assert sum(1 for it in items if it.normalized == "password") == 1

    def test_ignores_stopwords(self):
        items = extract_specific_items("在「订单管理」里操作")
        assert all(it.text not in ("订单管理",) for it in items)


class TestVerify:
    def test_flags_fabricated_identifier(self):
        """密码签幻觉：password/idCard 不在资料里 → 抓到。"""
        ctx = "增值服务名 IN59，验证密钥进行签收"
        res = verify_grounding("传参数 `password` 和 `idCard`", ctx)
        assert not res.passed
        assert set(res.unsupported_texts) == {"password", "idCard"}

    def test_flags_fabricated_number(self):
        ctx = "要货超时配置：超时多少小时自动关闭"
        res = verify_grounding("超过 24小时 自动关闭", ctx)
        assert "24小时" in res.unsupported_texts

    def test_supports_real_number_with_unit_variant(self):
        ctx = "保价金额 300.00 元"
        res = verify_grounding("保价 300元", ctx)
        assert res.passed

    def test_markdown_emphasis_does_not_cause_false_positive(self):
        """上下文常把 UI 名加粗为 **销售报表导入**，答案写纯文本不应误报。"""
        ctx = "销售数据来自「收单中心 → **销售报表导入**」。"
        res = verify_grounding("在「收单中心 → 销售报表导入」查看", ctx)
        assert res.passed

    def test_path_order_must_match(self):
        ctx = "业务配置 → 下单选项 里有【自动合单规则配置】"
        ok = verify_grounding("入口「业务配置 → 自动合单规则配置」", ctx)
        bad = verify_grounding("入口「自动合单规则配置 → 业务配置」", ctx)
        assert ok.passed
        assert not bad.passed

    def test_free_text_arrows_not_treated_as_path(self):
        """自由叙述里的箭头不应被当路径抽取（曾导致误报激增）。"""
        ans = "入仓单（供应商→阿迪仓库），出库单（阿迪→客户）"
        items = extract_specific_items(ans)
        assert not any(it.kind == "path" for it in items)

    def test_empty_answer_passes(self):
        res = verify_grounding("", "任意上下文")
        assert res == GroundingResult() or res.passed
