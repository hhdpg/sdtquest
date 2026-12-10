"""知识卡原始资料来源 → 可点击文档链接。

回答末尾附「参考资料」链接，用户点击直接跳转到钉钉里的原始手册/FAQ。

映射表在 `config/source_docs.yaml`：卡片 `source_ref` 的文件名（去掉
目录、扩展名、`#章节`）匹配映射表里的 name/aliases。匹配不到就不附链接
（代码仓、内部文档、已下线的旧文件等），宁缺毋滥。

匹配按卡片顺序（即检索相关性顺序）取前 N 份、按 URL 去重。
"""

import re
from functools import lru_cache
from pathlib import Path

import yaml

CONFIG_PATH = Path("config/source_docs.yaml")

# 资料文件扩展名：映射表里用无扩展名匹配
_EXT_RE = re.compile(r"\.(docx|doc|pptx|ppt|xlsx|xls|md|pdf)$", re.IGNORECASE)


def _normalize(raw: str) -> str:
    """
    把 source_ref / 映射表条目归一为可比较的文件名。

    去掉 `#章节`、目录前缀、文件扩展名与首尾空白。
    """
    text = str(raw or "").split("#", 1)[0].strip()
    text = text.rsplit("/", 1)[-1].strip()
    return _EXT_RE.sub("", text).strip()


@lru_cache(maxsize=1)
def _load_mapping_cached(path_str: str, mtime: float) -> dict[str, tuple[str, str]]:
    """读取映射表：归一化文件名 → (正式文件名, URL)。mtime 参与缓存键，改配置即时生效。"""
    path = Path(path_str)
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    mapping: dict[str, tuple[str, str]] = {}
    for item in data.get("docs") or []:
        if not isinstance(item, dict):
            continue
        url = str(item.get("url") or "").strip()
        name = str(item.get("name") or "").strip()
        if not url or not name:
            continue
        for key in [name, *(item.get("aliases") or [])]:
            norm = _normalize(key)
            if norm:
                mapping[norm] = (name, url)
    return mapping


def load_mapping(path: Path | None = None) -> dict[str, tuple[str, str]]:
    """加载资料文件名 → (正式文件名, URL) 映射（带缓存）。"""
    p = path or CONFIG_PATH
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return {}
    return _load_mapping_cached(str(p), mtime)


def docs_for_item(source_file: str) -> list[tuple[str, str]]:
    """
    从 KnowledgeItem.source_file（多个引用用 `;` 拼接）解析出链接。

    Args:
        source_file: 卡片 source_ref 拼接后的字符串

    Returns:
        [(显示名, URL)]，显示名用映射表里的正式文件名
    """
    mapping = load_mapping()
    if not mapping or not source_file:
        return []
    found: list[tuple[str, str]] = []
    for ref in str(source_file).split(";"):
        norm = _normalize(ref)
        if not norm:
            continue
        hit = mapping.get(norm)
        if hit:
            found.append(hit)
    return found


def reference_links(docs, limit: int = 2) -> list[dict[str, str]]:
    """
    按卡片顺序取前 N 份可链接资料。

    只取**规则/语义已确认相关**（relevance > 0）的卡：related 扩展进来的
    补充卡往往只是「顺带出现」，把它的资料当依据会让链接跑题（例如问库存
    却附上定价表）。若没有已确认的卡，退回首卡（主答案本身）。

    Args:
        docs: 检索结果 KnowledgeItem 列表（顺序即相关性顺序）
        limit: 最多返回几条

    Returns:
        [{"name": 文件名, "url": 文档链接}]，按 URL 去重
    """
    items = list(docs or [])
    relevant = [d for d in items if float(getattr(d, "relevance", 0.0) or 0.0) > 0]
    candidates = relevant or items[:1]

    links: list[dict[str, str]] = []
    seen: set[str] = set()
    for doc in candidates:
        for name, url in docs_for_item(getattr(doc, "source_file", "") or ""):
            if url in seen:
                continue
            seen.add(url)
            links.append({"name": name, "url": url})
            if len(links) >= limit:
                return links
    return links


def format_reference_markdown(links: list[dict[str, str]]) -> str:
    """
    渲染钉钉 Markdown 参考资料块。

    Args:
        links: reference_links() 的返回值

    Returns:
        以空行开头的 Markdown 片段；无链接时返回空串
    """
    if not links:
        return ""
    lines = ["", "", "📎 参考资料"]
    for link in links:
        name = str(link.get("name") or "").strip()
        url = str(link.get("url") or "").strip()
        if name and url:
            lines.append(f"- [{name}]({url})")
    return "\n".join(lines) if len(lines) > 3 else ""
