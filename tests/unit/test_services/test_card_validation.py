"""卡片校验核心（src/services/card_validation）单测。

确保从 scripts 抽出后，规则口径未变、validate_draft 能拦占位符。
"""

from src.services.card_validation import (
    check_duplicates,
    check_relations,
    validate_card,
    validate_draft,
)

_VALID = {
    "card_id": "order-faq-tracking",
    "type": "faq",
    "title": "怎么查物流进度",
    "one_liner": "进入订单详情页即可查看物流节点与运单信息。",
    "body": (
        "在订单列表进入目标订单，点击物流按钮，可查看揽收、运输、派送、签收等"
        "全部物流节点与时间。运单号可在订单详情页复制，用于第三方或承运商官网"
        "查询具体的配送进度。若长时间无物流更新，可在订单详情页核对接单网点与"
        "收件地址是否正确；如遇物流异常，可联系对应承运商核实在途状态，"
        "必要时在系统内提交物流异常反馈，由运营同学跟进处理。此外，订单在"
        "不同环节的状态含义不同：已导入表示尚未下发、已接单表示物流商已接收、"
        "运输中表示在途、派送中表示网点正在派送、已签收表示收件人已确认收货。"
        "如需批量查询，可在运单列表按运单号或订单号筛选后导出。"
    ),
    "anchors": ["查物流", "物流进度", "运单查询"],
    "module": "订单",
    "source_ref": ["united-store-be/order/logistics.md#3 查询"],
    "owner": "01415465",
    "verified_at": "2026-12-09",
}


def test_valid_card_passes() -> None:
    assert validate_card(dict(_VALID)) == []


def test_missing_field() -> None:
    bad = dict(_VALID)
    del bad["one_liner"]
    errs = validate_card(bad)
    assert any("one_liner" in e for e in errs)


def test_too_few_anchors() -> None:
    bad = dict(_VALID)
    bad["anchors"] = ["只有一个"]
    assert any("anchors" in e for e in validate_card(bad))


def test_source_ref_non_string_rejected() -> None:
    """source_ref 里 YAML 误写成 dict 时应报错（否则链接映射会被静默跳过）"""
    bad = dict(_VALID)
    bad["source_ref"] = [{"Nacos SIT": "hd-united-store-openserver.yaml"}]
    assert any("source_ref" in e and "字符串" in e for e in validate_card(bad))


def test_code_leak_detected() -> None:
    bad = dict(_VALID)
    bad["one_liner"] = "调用 us_order_api 即可查询运单物流节点信息"
    assert any("双视图" in e for e in validate_card(bad))


def test_duplicates() -> None:
    from pathlib import Path

    cards = [(Path("a.yaml"), _VALID), (Path("b.yaml"), _VALID)]
    assert any("重复" in e for e in check_duplicates(cards))


def test_relations_broken() -> None:
    from pathlib import Path

    card = dict(_VALID)
    card["related"] = ["not-exist-card"]
    errs = check_relations([(Path("a.yaml"), card)])
    assert any("断链" in e for e in errs)


def test_validate_draft_blocks_placeholder() -> None:
    bad = dict(_VALID)
    bad["body"] = "【待补：业务事实正文】"
    bad["one_liner"] = "【待补：一句话结论】"
    errs = validate_draft(bad)
    assert any("待补" in e for e in errs)


def test_validate_draft_ok_for_real_card() -> None:
    assert validate_draft(dict(_VALID)) == []


class TestBodyLimitAndWarnings:
    """#13：body 上限 800 + 接近上限时提示下沉 detail。"""

    def _card(self, body_len: int, detail: str = "") -> dict:
        c = dict(_VALID)
        c["body"] = "测" * body_len
        if detail:
            c["detail"] = detail
        return c

    def test_body_800_passes(self):
        assert not any("body 长度" in e for e in validate_card(self._card(800)))

    def test_body_801_rejected(self):
        errs = validate_card(self._card(801))
        assert any("body 长度" in e for e in errs)

    def test_warn_when_long_body_without_detail(self):
        from src.services.card_validation import card_warnings

        warns = card_warnings(self._card(600))
        assert warns and "detail" in warns[0]

    def test_no_warn_when_detail_present(self):
        from src.services.card_validation import card_warnings

        assert card_warnings(self._card(600, detail="## 细节\n补充说明")) == []

    def test_no_warn_for_short_body(self):
        from src.services.card_validation import card_warnings

        assert card_warnings(self._card(200)) == []


def test_draft_blocks_placeholder_in_owner_and_expiry() -> None:
    """占位符检查必须覆盖 owner/expires_at，不能只看正文。

    真实事故：导入草稿把 expires_at 留成「【待补：到期日】」，
    审核门禁只看 one_liner/body/detail → 带占位符的卡入索引，
    validate_cards 的过期检查随之报错。
    """
    card = dict(_VALID)
    card["expires_at"] = "【待补：到期日 YYYY-MM-DD】"
    errs = validate_draft(card)
    assert any("待补" in e for e in errs)

    card2 = dict(_VALID)
    card2["owner"] = "【待补：负责人】"
    assert any("待补" in e for e in validate_draft(card2))
