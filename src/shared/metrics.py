"""进程内轻量指标注册表（零外部依赖，Prometheus 文本格式输出）。

为什么自建而不引入 prometheus_client：
    当前只需要「计数器 / 仪表 / 直方图」三类最基础的埋点，且要能一键降级
    （测试、单机脚本不该受指标影响）。自建约百行即可，避免为观测再加一个
    运行时依赖。标签基数全部受控（不把用户输入、question_id 当标签）。

线程安全：埋点可能来自主事件循环 worker 与 SDK 线程，统一用一把锁。

典型用法:
    >>> from src.shared.metrics import inc, observe, set_gauge
    >>> inc("sdt_retrieval_total", {"outcome": "hit"})
    >>> observe("sdt_retrieval_seconds", 0.12)
    >>> set_gauge("sdt_index_vectors", 838, {"provider": "local"})
    >>> print(render_prometheus())
"""

import threading
from typing import TypedDict
from collections import defaultdict

_LOCK = threading.Lock()

# 直方图桶（秒）：覆盖检索/生成两类耗时的常见区间
_BUCKETS: tuple[float, ...] = (
    0.05, 0.1, 0.25, 0.5, 1.0, 2.0, 5.0, 10.0, 20.0, 30.0, 60.0,
)

LabelKey = tuple[tuple[str, str], ...]


class _Histogram(TypedDict):
    """单个标签组合下的直方图状态。"""

    buckets: list[int]
    sum: float
    count: int


_counters: dict[str, dict[LabelKey, float]] = defaultdict(dict)
_gauges: dict[str, dict[LabelKey, float]] = defaultdict(dict)
# 直方图：name → label_key → {桶计数列表, sum, count}
_histograms: dict[str, dict[LabelKey, _Histogram]] = defaultdict(dict)

_help: dict[str, str] = {}


def _label_key(labels: dict[str, str] | None) -> LabelKey:
    """把标签字典规整为可哈希且顺序稳定的键。"""
    if not labels:
        return ()
    return tuple(sorted((str(k), str(v)) for k, v in labels.items()))


def _render_labels(key: LabelKey, extra: str = "") -> str:
    """渲染 {k="v",...} 标签串；extra 用于追加 le 等伪标签。"""
    parts = [f'{k}="{v}"' for k, v in key]
    if extra:
        parts.append(extra)
    return "{" + ",".join(parts) + "}" if parts else ""


def inc(name: str, labels: dict[str, str] | None = None, value: float = 1.0) -> None:
    """
    计数器自增。

    Args:
        name: 指标名（Prometheus 约定 _total 结尾）
        labels: 标签字典
        value: 增量，默认 1
    """
    key = _label_key(labels)
    with _LOCK:
        bucket = _counters[name]
        bucket[key] = bucket.get(key, 0.0) + value


def set_gauge(name: str, value: float, labels: dict[str, str] | None = None) -> None:
    """
    仪表置值（可增可减，取最新值）。

    Args:
        name: 指标名
        value: 当前值
        labels: 标签字典
    """
    key = _label_key(labels)
    with _LOCK:
        _gauges[name][key] = float(value)


def observe(name: str, value: float, labels: dict[str, str] | None = None) -> None:
    """
    直方图观测（默认秒级桶）。

    Args:
        name: 指标名
        value: 观测值（秒）
        labels: 标签字典
    """
    key = _label_key(labels)
    with _LOCK:
        entry = _histograms[name].get(key)
        if entry is None:
            entry = {"buckets": [0] * len(_BUCKETS), "sum": 0.0, "count": 0}
            _histograms[name][key] = entry
        entry["sum"] += value
        entry["count"] += 1
        # 只累加首个满足 value≤bound 的桶（非累积桶），渲染时再做累积，
        # 避免 observe 与 render 双重累加导致桶值虚高。
        for i, bound in enumerate(_BUCKETS):
            if value <= bound:
                entry["buckets"][i] += 1
                break


def set_help(name: str, text: str) -> None:
    """登记指标说明（可选，缺失时 HELP 留空）。"""
    _help[name] = text


def register_histogram(name: str, labels: dict[str, str] | None = None) -> None:
    """
    登记一个空直方图（count=0），让指标在「尚无观测」时就出现在输出里。

    为什么不直接 observe(0)：那会污染分位数（把 0 秒当成一次真实耗时）。
    这里只建空桶，渲染出 `_bucket{le=...} 0` / `_count 0` / `_sum 0`，
    使 rate()/histogram_quantile() 在冷启动期间也有可计算的序列。

    Args:
        name: 指标名
        labels: 标签字典
    """
    key = _label_key(labels)
    with _LOCK:
        if key not in _histograms[name]:
            _histograms[name][key] = {"buckets": [0] * len(_BUCKETS), "sum": 0.0, "count": 0}


def _render_one(name: str, kind: str) -> list[str]:
    lines: list[str] = []
    help_text = _help.get(name)
    if help_text:
        lines.append(f"# HELP {name} {help_text}")
    lines.append(f"# TYPE {name} {kind}")
    return lines


def render_prometheus() -> str:
    """
    渲染全部指标为 Prometheus 文本格式。

    Returns:
        文本；无任何指标时返回空串
    """
    out: list[str] = []
    with _LOCK:
        for name, counter_series in sorted(_counters.items()):
            out.extend(_render_one(name, "counter"))
            for key, val in sorted(counter_series.items()):
                out.append(f"{name}{_render_labels(key)} {val:g}")

        for name, gauge_series in sorted(_gauges.items()):
            out.extend(_render_one(name, "gauge"))
            for key, val in sorted(gauge_series.items()):
                out.append(f"{name}{_render_labels(key)} {val:g}")

        for name, hist_series in sorted(_histograms.items()):
            out.extend(_render_one(name, "histogram"))
            for key, entry in sorted(hist_series.items()):
                cumulative = 0
                for bound, cnt in zip(_BUCKETS, entry["buckets"]):
                    cumulative += cnt
                    out.append(
                        f'{name}_bucket{_render_labels(key, f"le={bound:g}")} {cumulative}'
                    )
                out.append(f'{name}_bucket{_render_labels(key, "le=+Inf")} {entry["count"]}')
                out.append(f"{name}_sum{_render_labels(key)} {entry['sum']:g}")
                out.append(f"{name}_count{_render_labels(key)} {entry['count']}")
    return "\n".join(out) + ("\n" if out else "")


def reset() -> None:
    """清空全部指标（仅测试使用）。"""
    with _LOCK:
        _counters.clear()
        _gauges.clear()
        _histograms.clear()
        _help.clear()
