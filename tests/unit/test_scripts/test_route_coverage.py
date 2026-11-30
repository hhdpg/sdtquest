"""路由覆盖率匹配逻辑测试。

match_route 决定「一张卡算不算覆盖了某条路由」，是补卡优先级的判定核心。
2026-11-27 实测踩过的坑：
    · 卡片的 entry_path 只写一个菜单名，但同一页面在导航里有多个入口
      （如「标签管理 / 标签设置 / 自动打标策略」是三个菜单、一套逻辑），
      只按整串比较会把已覆盖的路由误判为未覆盖。
    · 菜单名是别名（如「顺丰月结设置」对应路由「月结账号设置」）时必须
      以路由真实菜单名为准，否则永远匹配不上。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent))

from scripts.route_coverage import match_route


def make_route(menu_root: str, menu_title: str) -> dict:
    """构造一条最小路由事实。"""
    return {
        "menu_root": menu_root,
        "menu_title": menu_title,
        "menu_path": f"{menu_root} → {menu_title}",
        "route_path": "/x",
        "buttons": 0,
        "hidden": False,
    }


class TestMatchRoute:
    """路由与卡片的匹配"""

    def test_exact_menu_path(self) -> None:
        route = make_route("业务配置", "数据字典")
        cards = [{"card_id": "c1", "entry_path": "业务配置 → 数据字典", "anchors": []}]
        m = match_route(route, cards)
        assert m["exact"] == ["c1"]

    def test_multi_menu_entry_path(self) -> None:
        """entry_path 用 / 并列多个菜单时，命中任一段都算覆盖"""
        route = make_route("业务配置", "标签设置")
        cards = [{
            "card_id": "c1",
            "entry_path": "业务配置 → 标签管理 / 标签设置 / 自动打标策略",
            "anchors": [],
        }]
        m = match_route(route, cards)
        assert "c1" in m["leaf"]

    def test_full_width_comma_separator(self) -> None:
        route = make_route("业务配置", "打印机选择")
        cards = [{"card_id": "c1", "entry_path": "业务配置 → 模板配置、打印机选择", "anchors": []}]
        assert "c1" in match_route(route, cards)["leaf"]

    def test_alias_does_not_match(self) -> None:
        """用别名（路由里不存在）不该被算作覆盖，避免虚高覆盖率"""
        route = make_route("业务配置", "月结账号设置")
        cards = [{"card_id": "c1", "entry_path": "业务配置 → 顺丰月结设置", "anchors": []}]
        m = match_route(route, cards)
        assert not (m["exact"] or m["leaf"])

    def test_same_leaf_different_parent_not_covered(self) -> None:
        """末级菜单同名但父菜单不同，不算覆盖。

        2026-11-27 实测：叶子名「下单」只有两个字，
        子串匹配把「微信小程序 → 顺店通 → 下单」误判成覆盖了
        「阿迪运单管理 → 下单」，导致该路由长期被漏统计。
        """
        route = make_route("阿迪运单管理", "下单")
        cards = [{"card_id": "c1", "entry_path": "微信小程序 → 顺店通 → 下单", "anchors": []}]
        m = match_route(route, cards)
        assert not (m["exact"] or m["leaf"])

    def test_same_leaf_same_parent_covered(self) -> None:
        """父菜单与末级菜单都对上，才算覆盖"""
        route = make_route("阿迪运单管理", "下单")
        cards = [{"card_id": "c1", "entry_path": "阿迪运单管理 → 下单 / 完善下单", "anchors": []}]
        assert "c1" in match_route(route, cards)["leaf"]

    def test_card_without_parent_is_lenient(self) -> None:
        """卡片只写末级菜单（无父菜单）时，不应因父菜单缺失而失配。

        覆盖场景：新业务接入时还没来得及记录完整菜单路径。
        """
        route = make_route("阿迪运单管理", "客户主数据")
        cards = [{"card_id": "c1", "entry_path": "客户主数据", "anchors": []}]
        m = match_route(route, cards)
        assert "c1" in (m["exact"] + m["leaf"])

    def test_anchor_hit_is_weak(self) -> None:
        """仅锚点命中只进 anchor 桶，不算已覆盖"""
        route = make_route("智能监控", "工单处理")
        cards = [{"card_id": "c1", "entry_path": "", "anchors": ["工单处理流程"]}]
        m = match_route(route, cards)
        assert m["anchor"] == ["c1"]
        assert not (m["exact"] or m["leaf"])

    def test_no_match(self) -> None:
        route = make_route("运营管理", "商户管理")
        cards = [{"card_id": "c1", "entry_path": "业务配置 → 数据字典", "anchors": []}]
        m = match_route(route, cards)
        assert not (m["exact"] or m["leaf"])
