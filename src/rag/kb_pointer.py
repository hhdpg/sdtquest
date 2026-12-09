"""知识库集合指针（blue-green 切换的「当前版本」开关）。

作用
----
把「当前用哪个 Chroma 集合」从写死的配置变成**可原子更新的指针文件**。
重建索引时先建好一个新的版本化集合（如 knowledge_base__v20261209_1430），
校验通过后把指针切过去；检索器读到指针变化即切换到新集合，实现不重启、
不空窗的蓝绿切换。

为什么用文件而不是只写内存
--------------------------
- 跨进程：重建脚本（另一个进程）建完集合后要通知在线服务；文件是二者
  都能读的共享载体。
- 持久：服务重启后仍能读到「当前版本」，不会退回旧的默认集合。
- 原子：写临时文件 + os.replace 原子改名，避免读到写了一半的 JSON。

指针格式（data/active_kb.json）
------------------------------
    {"local": "knowledge_base__v20261209_1430",
     "glm": "knowledge_base_glm__v20261209_1430"}

缺省回退
--------
指针文件不存在 / 缺某个 provider 的键时，回退到配置里的默认集合名
（settings.CHROMA_COLLECTION / CHROMA_COLLECTION_GLM），保证「还没切过
版本」的部署行为不变。
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from loguru import logger

# 指针文件默认位置（相对进程 cwd；与 CHROMA_PERSIST_DIR 同属 data/ 下）
DEFAULT_POINTER_PATH = Path("data/active_kb.json")


def pointer_path(path: str | Path | None = None) -> Path:
    """返回指针文件路径（可覆盖，便于测试）。"""
    return Path(path) if path else DEFAULT_POINTER_PATH


def read_pointer(path: str | Path | None = None) -> dict[str, str]:
    """
    读取当前集合指针。

    Args:
        path: 指针文件路径，默认 data/active_kb.json

    Returns:
        {provider: collection_name}；文件不存在/损坏时返回空 dict
    """
    p = pointer_path(path)
    if not p.exists():
        return {}
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as e:
        logger.warning("指针文件读取失败，按缺省处理 | path={} | error={}", p, e)
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if v}


def active_collection(provider: str, default: str, path: str | Path | None = None) -> str:
    """
    取某 provider 的当前集合名（指针优先，缺省回退默认名）。

    Args:
        provider: local / glm
        default: 指针缺省时的默认集合名
        path: 指针文件路径

    Returns:
        集合名
    """
    return read_pointer(path).get(provider) or default


def set_active_collection(
    provider: str,
    collection: str,
    path: str | Path | None = None,
) -> None:
    """
    原子地把某 provider 的当前集合指向 collection。

    实现：读现有指针 → 改该 provider 的键 → 写临时文件 → os.replace 原子替换。
    只改指定 provider，保留其它 provider 的指针不变。

    Args:
        provider: local / glm
        collection: 目标集合名
        path: 指针文件路径
    """
    p = pointer_path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    current = read_pointer(p)
    current[provider] = collection

    tmp = p.with_suffix(p.suffix + f".tmp.{os.getpid()}")
    tmp.write_text(
        json.dumps(current, ensure_ascii=False, indent=2), encoding="utf-8",
    )
    os.replace(tmp, p)  # 原子替换，避免读方看到半截文件
    logger.info("集合指针已更新 | provider={} | collection={}", provider, collection)


def versioned_name(base: str, version: str) -> str:
    """
    由基础集合名 + 版本串拼出合法集合名。

    Chroma 集合名只允许 [a-zA-Z0-9._-]，且首字符须为字母/数字。
    版本串里冒号、空格等一律转成下划线；双下划线 ``__`` 作为「基础名/版本」
    分隔约定，便于识别与清理。

    Args:
        base: 基础集合名（如 knowledge_base）
        version: 版本串（如 20261209_1430）

    Returns:
        合法集合名（如 knowledge_base__v20261209_1430）
    """
    safe_version = "".join(
        c if (c.isalnum() or c in "._-") else "_" for c in version
    ).strip("._-")
    name = f"{base}__v{safe_version}"
    # 兜底：确保以字母数字开头/结尾且 >=3 字符（Chroma 规则）
    if not name or not name[0].isalnum():
        name = f"kb__v{safe_version or '0'}"
    return name
