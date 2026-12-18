"""答案接地校验（句子级回链）单测。

锁住三件事：
    · 凭空造的标识符/数字能被抓到；
    · 上下文里真实存在的 UI 名（含 markdown 强调、全角符号）不误报；
    · 菜单路径按分段顺序校验——顺序对则过、顺序错则抓。
"""


from src.services.answer_grounding import (
    GroundingResult,
    extract_specific_items,
    verify_grounding,
    verify_grounding_primary,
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

    def test_cue_path_extracted_without_quotes(self):
        """「入口：A → B」没有引号也要抽出来做硬校验（问题清单 #20）。"""
        items = extract_specific_items("入口：订单管理 → 新建订单")
        paths = [it.text for it in items if it.kind == "path"]
        assert paths == ["订单管理 → 新建订单"]

    def test_cue_path_wrong_order_flagged(self):
        """路径顺序与资料不符 → 不可回链。"""
        ctx = "收单中心 → 销售报表导入 可导出数据"
        res = verify_grounding("入口：销售报表导入 → 收单中心", ctx)
        assert not res.passed

    def test_cue_path_missing_flagged(self):
        """资料里根本没有这条路径 → 抓到。"""
        ctx = "订单管理只能查看订单列表"
        res = verify_grounding("入口：订单管理 → 新建订单", ctx)
        assert "订单管理 → 新建订单" in res.unsupported_texts

    def test_bare_arrow_statement_still_not_path(self):
        """「先做A→B」这类无锚定叙述仍不抽。"""
        items = extract_specific_items("先做A→B再说")
        assert not any(it.kind == "path" for it in items)

    def test_empty_answer_passes(self):
        res = verify_grounding("", "任意上下文")
        assert res == GroundingResult() or res.passed


class TestVerifyPrimary:
    """主卡回链：区分主要依据卡与补充卡里的具体项。"""

    def test_item_only_in_supplement_is_cross_card(self):
        primary = "运单列表可按运单号查询，支持导出。"
        supplement = "订单创建页有「勾选保价复选框」选项。"
        ctx = f"【主要依据】{primary}\n\n【补充资料】{supplement}"
        res = verify_grounding_primary("在「勾选保价复选框」勾选后下单。", primary, ctx)
        assert res.passed
        assert res.cross_card_texts == ["勾选保价复选框"]

    def test_item_in_primary_not_cross_card(self):
        primary = "云打印的 pdf 下载打开是空白页，重试即可。"
        ctx = f"【主要依据】{primary}\n\n【补充资料】其它内容"
        res = verify_grounding_primary("pdf 下载打开是空白页。", primary, ctx)
        assert res.passed
        assert res.cross_card_texts == []

    def test_fabricated_item_is_unsupported_not_cross_card(self):
        primary = "月结卡号需要先验证。"
        ctx = "【主要依据】月结卡号需要先验证。"
        res = verify_grounding_primary("传参数 `password` 即可。", primary, ctx)
        assert not res.passed
        assert "password" in res.unsupported_texts
        assert res.cross_card_texts == []

    def test_empty_primary_skips_cross_card_split(self):
        ctx = "订单创建页有「勾选保价复选框」选项。"
        res = verify_grounding_primary("在「勾选保价复选框」勾选。", "", ctx)
        assert res.passed
        assert res.cross_card_texts == []
