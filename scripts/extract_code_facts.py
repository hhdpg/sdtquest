#!/usr/bin/env python3
"""从前端路由/页面与后端 Controller 抽取结构化事实。

为什么要有这一步：
    「把代码读一遍再写知识卡」不可复现——改完代码，卡片不会过期报警。
    本脚本把「菜单路径 → 页面 → 按钮/权限点/弹窗 → 后端接口/报错文案」
    抽成 JSON 事实表，补卡时按表取材，代码变更后重跑即可对比差异。

用法:
    uv run scripts/extract_code_facts.py
    uv run scripts/extract_code_facts.py --fe-root /path/eps-store-core-fenew \
        --be-root /path/eps-store-core-united-store-be --out data/code_facts/facts.json

输出:
    routes:      前端路由（菜单路径、页面文件、按钮、权限点、弹窗）
    controllers: 后端接口（模块、Controller、HTTP 方法、路径、报错文案）
"""

import argparse
import json
import os
import re
from pathlib import Path

DEFAULT_FE = Path(os.environ.get("SDT_FE_ROOT", "/Users/xie_cd/workproject/eps-store-core-fenew"))
DEFAULT_BE = Path(os.environ.get("SDT_BE_ROOT", "/Users/xie_cd/workproject/eps-store-core-united-store-be"))

BE_MODULES = (
    "united-store-manager",
    "united-store-open-server",
    "united-store-shop",
    "united-store-wechat",
    "united-store-extra",
    "united-store-drs",
    "united-store-job-executor",
)

TAG_RE = re.compile(r"<[^>]+>")
# 注释掉的代码行不参与抽取，否则会把已下线功能当成现存功能
COMMENT_LINE_RE = re.compile(r"^\s*//.*$", re.M)


def match_bracket(text: str, start: int) -> int:
    """
    返回与 text[start] 配对的括号下标，支持字符串内的括号与转义。

    Args:
        text: 源文本
        start: 左括号下标（{ 或 [）

    Returns:
        配对右括号下标，找不到返回 -1
    """
    pairs = {"{": "}", "[": "]"}
    opener = text[start]
    closer = pairs[opener]
    depth = 0
    quote = ""
    i = start
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\":
                i += 2
                continue
            if ch == quote:
                quote = ""
        elif ch in "'\"`":
            quote = ch
        elif ch == opener:
            depth += 1
        elif ch == closer:
            depth -= 1
            if depth == 0:
                return i
        i += 1
    return -1


def split_top_objects(body: str) -> list[str]:
    """把 children 数组体按顶层 {...} 切开，返回各路由对象源码。"""
    blocks: list[str] = []
    i = 0
    while True:
        start = body.find("{", i)
        if start < 0:
            return blocks
        end = match_bracket(body, start)
        if end < 0:
            return blocks
        blocks.append(body[start:end + 1])
        i = end + 1


def _first(pattern: str, text: str, default: str = "") -> str:
    """返回第一个捕获组，未匹配返回 default。"""
    m = re.search(pattern, text)
    return m.group(1) if m else default


def resolve_page(fe_root: Path, require_path: str) -> str:
    """把 '@/pages/x/y' 解析成实际 Vue 文件相对路径，找不到返回空串。"""
    rel = require_path.replace("@/", "src/")
    base = fe_root / rel
    for cand in (base, base.with_suffix(".vue"), base / "index.vue"):
        if cand.is_file():
            return str(cand.relative_to(fe_root))
    return ""


def parse_page_facts(fe_root: Path, rel: str) -> dict:
    """
    抽取页面上的按钮、权限点与弹窗标题。

    Args:
        fe_root: 前端仓库根目录
        rel: 页面文件相对路径

    Returns:
        含 buttons / permissions / dialogs / modals 四个列表的 dict
    """
    empty = {"buttons": [], "permissions": [], "dialogs": [], "modals": []}
    if not rel:
        return empty
    path = fe_root / rel
    if not path.is_file():
        return empty
    text = path.read_text(encoding="utf-8", errors="ignore")
    buttons: list[str] = []
    perms: set[str] = set()
    for attrs, inner in re.findall(r"<el-button\b([^>]*)>(.*?)</el-button>", text, re.S):
        label = TAG_RE.sub("", inner).strip()
        if label and "{{" not in label:
            buttons.append(label)
        perms.update(re.findall(r"v-has=\"\['([^']+)',\s*'api'\]\"", attrs))
    # 权限点也常挂在非 button 元素（span/a）上，单独再扫一遍
    perms.update(re.findall(r"v-has=\"\['([^']+)',\s*'api'\]\"", text))
    return {
        "buttons": list(dict.fromkeys(buttons)),
        "permissions": sorted(perms),
        "dialogs": list(dict.fromkeys(re.findall(r'<el-dialog[^>]*title="([^"]+)"', text))),
        "modals": list(dict.fromkeys(re.findall(r"\$modal\.show\(require\('([^']+)'\)", text))),
    }


def parse_router_module(fe_root: Path, mod_file: Path) -> list[dict]:
    """
    解析单个 router/modules/*.js，产出扁平的「菜单路径 + 页面」列表。

    Args:
        fe_root: 前端仓库根目录
        mod_file: 路由模块文件

    Returns:
        路由事实列表
    """
    raw = mod_file.read_text(encoding="utf-8", errors="ignore")
    # ai.js 整段注释掉，抽出来的都是死路由
    text = COMMENT_LINE_RE.sub("", raw)

    children_at = text.find("children:")
    if children_at < 0:
        return []

    # 根对象信息只在 children 之前查找，避免误取子路由的 path/title
    head = text[:children_at]
    root_path = _first(r"path:\s*'([^']+)'", head)
    root_title = _first(r"meta:\s*\{[^}]*?title:\s*'([^']+)'", head, re.S) or \
        _first(r"title:\s*'([^']+)'", head)

    arr_start = text.find("[", children_at)
    arr_end = match_bracket(text, arr_start)
    if arr_start < 0 or arr_end < 0:
        return []

    # 形如 const _import = file => resolve => require([`@/pages/service/${file}`], resolve)
    import_base = _first(r"require\(\[`@/pages/([^`$]+)\$\{file\}`", text)

    routes: list[dict] = []
    for block in split_top_objects(text[arr_start:arr_end + 1]):
        child_path = _first(r"path:\s*'([^']*)'", block)
        title = _first(r"meta:\s*\{[^}]*?title:\s*'([^']+)'", block, re.S)
        if not title or not child_path:
            continue
        require_path = _first(r"require\(\[?'([^']+)'", block)
        if not require_path:
            import_file = _first(r"_import\('([^']+)'\)", block)
            if import_file:
                require_path = f"@/pages/{import_base}{import_file}"
        if not require_path:
            require_path = _first(r"import\('(@/[^']+)'\)", block)
        page = resolve_page(fe_root, require_path) if require_path else ""
        facts = parse_page_facts(fe_root, page)
        full_path = (root_path.rstrip("/") + "/" + child_path.lstrip("/")).replace("//", "/")
        routes.append({
            "module_file": mod_file.name,
            "menu_root": root_title,
            "menu_title": title,
            "menu_path": f"{root_title} → {title}" if root_title else title,
            "route_path": full_path,
            "page_file": page,
            "hidden": bool(re.search(r"hidden:\s*true", block)),
            **facts,
        })
    return routes


def parse_controller(be_root: Path, module: str, ctrl: Path) -> dict:
    """
    抽取一个 Controller 的请求映射与报错文案。

    Args:
        be_root: 后端仓库根目录
        module: Maven 子模块名
        ctrl: Controller 文件路径

    Returns:
        Controller 事实
    """
    text = ctrl.read_text(encoding="utf-8", errors="ignore")
    base = _first(r'@RequestMapping\("([^"]+)"\)', text)
    endpoints: list[dict] = []
    for verb, sub in re.findall(
        r"@(Get|Post|Put|Delete)Mapping\((?:value\s*=\s*)?\"([^\"]+)\"\)", text
    ):
        endpoints.append({"method": verb.upper(), "path": base + sub})
    messages = sorted(set(re.findall(r'new BizException\([^,]+,\s*"([^"]{4,60})"', text)))
    messages += sorted(set(re.findall(r'R\.error\("([^"]{4,60})"', text)))
    return {
        "module": module,
        "controller": ctrl.stem,
        "class_path": str(ctrl.relative_to(be_root)),
        "base_path": base,
        "endpoints": endpoints,
        "messages": sorted(set(messages)),
    }


def parse_backend(be_root: Path) -> list[dict]:
    """抽取全部后端 Controller 事实。"""
    facts: list[dict] = []
    for module in BE_MODULES:
        src = be_root / module / "src" / "main" / "java"
        if not src.is_dir():
            continue
        for ctrl in sorted(src.rglob("*Controller.java")):
            facts.append(parse_controller(be_root, module, ctrl))
    return facts


def main() -> None:
    parser = argparse.ArgumentParser(description="抽取前后端代码事实")
    parser.add_argument("--fe-root", type=Path, default=DEFAULT_FE)
    parser.add_argument("--be-root", type=Path, default=DEFAULT_BE)
    parser.add_argument("--out", type=Path, default=Path("data/code_facts/facts.json"))
    args = parser.parse_args()

    routes: list[dict] = []
    for mod in sorted((args.fe_root / "src" / "router" / "modules").glob("*.js")):
        routes.extend(parse_router_module(args.fe_root, mod))

    result = {"routes": routes, "controllers": parse_backend(args.be_root)}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")

    visible = sum(1 for r in routes if not r["hidden"])
    print(f"✅ 路由 {len(routes)} 条（可见 {visible} / 隐藏 {len(routes) - visible}）")
    print(f"✅ 接口 Controller {len(result['controllers'])} 个")
    print(f"✅ 输出 {args.out}")


if __name__ == "__main__":
    main()

