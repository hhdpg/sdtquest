"""代码事实抽取的核心解析逻辑测试。

这些函数是所有补卡的取材基础：正则写错会把「注释掉的路由」当成现存功能、
把「父菜单」当成页面、或漏掉 _import 动态拼接的页面。
2026-11-26 实测：漏处理 _import 时 47 条路由全被误判为「无页面」。
"""

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent.parent.parent))

from scripts.extract_code_facts import (
    match_bracket,
    parse_router_module,
    resolve_page,
    split_top_objects,
)


class TestMatchBracket:
    """括号配对"""

    def test_simple_object(self) -> None:
        text = "{a:1}"
        assert match_bracket(text, 0) == 4

    def test_nested(self) -> None:
        text = "{a:{b:[1,2]}}"
        assert match_bracket(text, 0) == len(text) - 1

    def test_bracket_inside_string(self) -> None:
        """字符串里的括号不能影响配对"""
        text = "{title:'{不配对}',x:1}"
        assert match_bracket(text, 0) == len(text) - 1

    def test_unbalanced_returns_minus_one(self) -> None:
        assert match_bracket("{a:1", 0) == -1


class TestSplitTopObjects:
    """按顶层对象切分"""

    def test_splits_two_objects(self) -> None:
        body = "[{a:1},{b:2}]"
        blocks = split_top_objects(body[1:-1])
        assert len(blocks) == 2
        assert blocks[0].startswith("{a") and blocks[1].startswith("{b")


class TestRouterParsing:
    """路由模块解析"""

    def test_require_style_and_commented_routes(self, tmp_path: Path) -> None:
        """require 静态引用可解析；被注释掉的路由不产出"""
        (tmp_path / "src" / "pages" / "demo").mkdir(parents=True)
        (tmp_path / "src" / "pages" / "demo" / "index.vue").write_text(
            '<template><el-button>查询</el-button></template>', encoding="utf-8"
        )
        mod = tmp_path / "src" / "router" / "modules" / "demo.js"
        mod.parent.mkdir(parents=True)
        mod.write_text(
            "const r = {\n"
            "  path: '/demo',\n"
            "  meta: { title: '演示' },\n"
            "  children: [\n"
            "    { path: 'live', component: (resolve) => require(['@/pages/demo/index'], resolve),\n"
            "      name: 'live', meta: { title: '在线页' } },\n"
            "    // { path: 'dead', component: (resolve) => require(['@/pages/demo/index'], resolve),\n"
            "    //   name: 'dead', meta: { title: '注释页' } },\n"
            "  ]\n"
            "};\n",
            encoding="utf-8",
        )
        routes = parse_router_module(tmp_path, mod)
        titles = [r["menu_title"] for r in routes]
        assert "在线页" in titles
        assert "注释页" not in titles
        live = next(r for r in routes if r["menu_title"] == "在线页")
        assert live["menu_path"] == "演示 → 在线页"
        assert live["route_path"] == "/demo/live"
        assert live["buttons"] == ["查询"]

    def test_import_helper_style(self, tmp_path: Path) -> None:
        """_import 模板拼接的页面能解析到实际文件"""
        page_dir = tmp_path / "src" / "pages" / "svc" / "monitor"
        page_dir.mkdir(parents=True)
        (page_dir / "index.vue").write_text("<template></template>", encoding="utf-8")
        mod = tmp_path / "src" / "router" / "modules" / "svc.js"
        mod.parent.mkdir(parents=True)
        mod.write_text(
            "const _import = file => resolve => require([`@/pages/svc/${file}`], resolve)\n"
            "const r = { path: '/svc', meta: { title: '服务' }, children: [\n"
            "  { path: 'monitor/index', component: _import('monitor/index'),\n"
            "    name: 'm', meta: { title: '监控' } },\n"
            "] };\n",
            encoding="utf-8",
        )
        routes = parse_router_module(tmp_path, mod)
        assert len(routes) == 1
        assert routes[0]["page_file"] == "src/pages/svc/monitor/index.vue"

    def test_dynamic_import_style(self, tmp_path: Path) -> None:
        """import('@/pages/...') 也能解析"""
        page_dir = tmp_path / "src" / "pages" / "ro"
        page_dir.mkdir(parents=True)
        (page_dir / "manage.vue").write_text("<template></template>", encoding="utf-8")
        mod = tmp_path / "src" / "router" / "modules" / "ro.js"
        mod.parent.mkdir(parents=True)
        mod.write_text(
            "const r = { path: '/ro', meta: { title: '收单' }, children: [\n"
            "  { path: 'manage', component: () => import('@/pages/ro/manage'),\n"
            "    name: 'mg', meta: { title: '管理' } },\n"
            "] };\n",
            encoding="utf-8",
        )
        routes = parse_router_module(tmp_path, mod)
        assert routes[0]["page_file"] == "src/pages/ro/manage.vue"


class TestResolvePage:
    """页面路径解析"""

    @pytest.mark.parametrize(
        "rel,expected",
        [
            ("src/pages/a/index.vue", "src/pages/a/index.vue"),
        ],
    )
    def test_existing_file(self, tmp_path: Path, rel: str, expected: str) -> None:
        p = tmp_path / rel
        p.parent.mkdir(parents=True)
        p.write_text("", encoding="utf-8")
        assert resolve_page(tmp_path, "@/pages/a/index") == expected

    def test_missing_returns_empty(self, tmp_path: Path) -> None:
        assert resolve_page(tmp_path, "@/pages/nope") == ""
