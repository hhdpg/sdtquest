"""统一排序：把规则 / dense / 精排 / RRF 归一后加权打分。

背景（问题清单 #11）：原排序链路是「RRF → 九条规则 → 向量首位提回 →
ONNX 精排 → 规则确认卡保底」五段手写分支，每段各有一套阈值和例外，
改一处容易漏另一处。这里把它们改成「对每个候选算一个 0..1 总分」：

    total = Σ(w_i · x_i) / Σ w_i

权重只对**当前可用**的特征求和归一——没有精排分时不拉低总分，也不会让
「未精排」和「精排分低」混为一谈。

归一化都在 0..1，且与查询集合无关（rule 用饱和函数、dense 用确认阈值，
而不是 min-max），这样分数可解释、阈值语义稳定，也便于上层复用。
"""

from __future__ import annotations

from dataclasses import dataclass, field

# 默认参数；配置文件 config/retrieval.yaml 的 ranking 段可覆盖
DEFAULT_WEIGHTS: dict[str, float] = {
    "rule": 0.45,
    "dense": 0.30,
    "ce": 0.25,
    "rrf": 0.05,
}
DEFAULT_RULE_K = 10.0
DEFAULT_DENSE_SCALE = 2.0
DEFAULT_MODE = "unified"
# 总分近分档宽：差值小于该值时视为平局，按 CE / 规则分决胜。
# 0.02 约为「一个弱命中 token」对总分的贡献量级。
DEFAULT_CE_TIEBREAK_EPSILON = 0.02
SUPPORTED_MODES = ("unified", "legacy")


@dataclass(frozen=True)
class RankingConfig:
    """排序参数（从 retrieval.yaml 的 ranking 段加载后的不可变快照）。"""

    mode: str = DEFAULT_MODE
    weights: dict[str, float] = field(default_factory=lambda: dict(DEFAULT_WEIGHTS))
    rule_saturation_k: float = DEFAULT_RULE_K
    dense_scale: float = DEFAULT_DENSE_SCALE
    ce_tiebreak_epsilon: float = DEFAULT_CE_TIEBREAK_EPSILON


def load_ranking_config(raw: dict | None) -> RankingConfig:
    """
    从 retrieval.yaml 的 ranking 段构造配置，缺省回退默认值。

    Args:
        raw: `RetrievalConfig.ranking`（可能为空 dict）

    Returns:
        RankingConfig（非法 mode 回退 unified 而不是报错，避免配置笔误打断服务）
    """
    raw = raw or {}
    mode = str(raw.get("mode") or DEFAULT_MODE).strip().lower()
    if mode not in SUPPORTED_MODES:
        mode = DEFAULT_MODE
    weights = dict(DEFAULT_WEIGHTS)
    for key, value in (raw.get("weights") or {}).items():
        if key in weights:
            try:
                weights[key] = float(value)
            except (TypeError, ValueError):
                continue
    return RankingConfig(
        mode=mode,
        weights=weights,
        rule_saturation_k=float(raw.get("rule_saturation_k", DEFAULT_RULE_K)),
        dense_scale=float(raw.get("dense_scale", DEFAULT_DENSE_SCALE)),
        ce_tiebreak_epsilon=float(
            raw.get("ce_tiebreak_epsilon", DEFAULT_CE_TIEBREAK_EPSILON)
        ),
    )


def normalize_rule(rule_raw: float, k: float) -> float:
    """规则分饱和归一：0 → 0，强命中趋近 1（rule / (rule + k)）。"""
    if rule_raw <= 0:
        return 0.0
    return rule_raw / (rule_raw + max(k, 1e-6))


def normalize_dense(dense: float, confirm_threshold: float, scale: float) -> float:
    """
    语义相似度归一：确认阈值处 ≈ 1/scale，scale 倍阈值处封顶 1。

    Args:
        dense: 余弦相似度（0..1）
        confirm_threshold: 当前 provider 的语义确认阈值
        scale: 归一尺度（默认 2.0）
    """
    if dense <= 0 or confirm_threshold <= 0:
        return 0.0
    return min(1.0, dense / (scale * confirm_threshold))


def normalize_ce(ce: float) -> float:
    """精排分已是 sigmoid(0..1)，直接截断即可。"""
    return max(0.0, min(1.0, float(ce)))


def normalize_rrf(rrf: float, rrf_k: int) -> float:
    """RRF 分归一：双路都排第 1（2/(k+1)）≈ 1.0。"""
    denom = 2.0 / (rrf_k + 1)
    if denom <= 0:
        return 0.0
    return min(1.0, max(0.0, rrf) / denom)


@dataclass
class RankFeatures:
    """一个候选的原始特征（未归一）。缺失特征用 None，表示「不参与」。"""

    rule_raw: float = 0.0
    dense: float = 0.0
    ce: float | None = None
    rrf: float = 0.0


def fuse_scores(
    features: RankFeatures,
    config: RankingConfig,
    confirm_threshold: float,
    rrf_k: int,
) -> float:
    """
    把候选特征合成为 0..1 总分。

    只对**可用**的特征做加权平均：ce 为 None（精排关闭/失败）时其权重
    不参与分母，避免「没有精排」被当成「精排分 0」而整体压低。

    Args:
        features: 候选特征
        config: 排序参数
        confirm_threshold: 当前 provider 的语义确认阈值
        rrf_k: RRF 的 k 参数

    Returns:
        0..1 的总分（没有任何可用特征时为 0）
    """
    w = config.weights
    contributions = [
        (w.get("rule", 0.0), normalize_rule(features.rule_raw, config.rule_saturation_k)),
        (w.get("dense", 0.0), normalize_dense(features.dense, confirm_threshold, config.dense_scale)),
        (w.get("rrf", 0.0), normalize_rrf(features.rrf, rrf_k)),
    ]
    if features.ce is not None:
        contributions.append((w.get("ce", 0.0), normalize_ce(features.ce)))

    total_weight = sum(weight for weight, _ in contributions if weight > 0)
    if total_weight <= 0:
        return 0.0
    return sum(weight * value for weight, value in contributions if weight > 0) / total_weight
