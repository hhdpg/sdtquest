"""有效检索配置快照。

为什么需要
----------
阈值长期分散在两处：`src/config.py`（向量相似度阈值，可被 .env 覆盖）与
`config/retrieval.yaml`（字面规则分阈值与词表）。两者的量纲不同、调参时机
也不同，但没人能一眼看出「线上此刻实际用的是哪一套值、有没有被环境变量
悄悄盖掉」。

这里把它们合并成一份**只读快照**，同时标注：
- 配置文件的 version（规则解释器据此判断兼容性）；
- 每个阈值是否被环境变量/.env 覆盖（与代码默认值不同即为覆盖）。

注意这不是第二份真相：数值仍由 `settings` 与 `card_scoring` 提供，本模块
只做汇总展示，不参与任何判定。
"""

from __future__ import annotations

from typing import Any

from src.config import settings
from src.rag.card_scoring import (
    DEFAULT_CONFIG_PATH,
    SUPPORTED_CONFIG_VERSIONS,
    config_version,
    get_config,
)


def _env_overridden(field: str) -> bool:
    """该 settings 字段是否被环境/.env 覆盖（与代码默认值不同即视为覆盖）。"""
    try:
        return field in settings.model_fields_set
    except Exception:  # 理论上不会发生；不要让展示层拖垮启动
        return False


def effective_retrieval_config() -> dict[str, Any]:
    """
    汇总当前生效的检索配置。

    Returns:
        {
          file: {path, version, supported_versions, ok, error},
          vector_thresholds: {名称: {value, default, env_overridden}},
          keyword_layer: {threshold, small_corpus_size, weights, counts},
        }
    """
    # ── YAML 侧：版本与关键字层 ──
    file_info: dict[str, Any] = {
        "path": str(DEFAULT_CONFIG_PATH),
        "supported_versions": sorted(SUPPORTED_CONFIG_VERSIONS),
        "version": 0,
        "ok": False,
        "error": "",
    }
    keyword_layer: dict[str, Any] = {}
    try:
        import yaml

        raw = yaml.safe_load(DEFAULT_CONFIG_PATH.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            file_info["version"] = config_version(raw)
            file_info["ok"] = file_info["version"] in SUPPORTED_CONFIG_VERSIONS
        cfg = get_config()
        keyword_layer = {
            "threshold": cfg.threshold,
            "small_corpus_size": cfg.small_corpus_size,
            "weights": cfg.weights,
            "counts": {
                "domains": len(cfg.domains),
                "intents": len(cfg.intents),
                "exclusive_domains": len(cfg.exclusive_domains),
            },
        }
    except Exception as e:  # 配置缺失/非法：展示层如实报告，不抛
        file_info["error"] = str(e)

    # ── 环境侧：向量相似度阈值 ──
    fields = [
        "RAG_THRESHOLD_STANDARD",
        "RAG_THRESHOLD_PROCESS",
        "RAG_THRESHOLD_FLEXIBLE",
        "RAG_THRESHOLD_GENERAL",
        "RAG_THRESHOLD_GLM_STANDARD",
        "RAG_THRESHOLD_GLM_PROCESS",
        "RAG_THRESHOLD_GLM_FLEXIBLE",
        "RAG_THRESHOLD_GLM_GENERAL",
        "RAG_DENSE_CONFIRM_THRESHOLD",
        "RAG_GLM_DENSE_CONFIRM_THRESHOLD",
        "RAG_RERANK_CONFIRM_THRESHOLD",
        "RAG_DENSE_PROTECT_MARGIN",
    ]
    vector_thresholds = {}
    fields_defaults = type(settings).model_fields
    for f in fields:
        value = getattr(settings, f)
        default = fields_defaults[f].default
        vector_thresholds[f] = {
            "value": value,
            "default": default,
            "env_overridden": _env_overridden(f) and value != default,
        }

    return {
        "file": file_info,
        "vector_thresholds": vector_thresholds,
        "keyword_layer": keyword_layer,
    }


def describe_overrides(snapshot: dict[str, Any] | None = None) -> list[str]:
    """
    返回「被环境覆盖、与代码默认值不同」的阈值清单，供启动日志一行告警。

    Args:
        snapshot: 已有快照；省略时现算

    Returns:
        ["RAG_DENSE_CONFIRM_THRESHOLD=0.52（默认 0.48）", ...]
    """
    snap = snapshot or effective_retrieval_config()
    out = []
    for name, info in snap["vector_thresholds"].items():
        if info["env_overridden"]:
            out.append(f"{name}={info['value']}（默认 {info['default']}）")
    return out
