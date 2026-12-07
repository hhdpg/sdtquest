#!/usr/bin/env python3
"""监控配置自检（无 docker/promtool 环境下）。

校验：
  1. 四个 YAML 均语法合法、顶层结构符合 Prometheus/Alertmanager 约定
  2. rules.yml 每条告警有 expr / for / labels.severity / annotations
  3. expr 里引用的 sdt_* 指标名都能在 src/ 代码里找到（防止指标名写错导致规则永不触发）
  4. alertmanager 的 receiver 与 route 引用一致
  5. prometheus.yml 的 rule_files 指向真实存在的文件

退出码：任一不通过返回 1。
"""

import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import yaml

MON = Path("monitoring")
errors: list[str] = []


def _code_metric_names() -> set[str]:
    """从 src/ 提取所有 sdt_* 指标名（埋点处）。"""
    names: set[str] = set()
    for p in Path("src").rglob("*.py"):
        for m in re.finditer(r'"(sdt_[a-z0-9_]+)"', p.read_text(encoding="utf-8")):
            names.add(m.group(1))
    return names


def _check_yaml(name: str) -> dict:
    path = MON / name
    if not path.exists():
        errors.append(f"缺文件: {path}")
        return {}
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except yaml.YAMLError as e:
        errors.append(f"{name} YAML 语法错误: {e}")
        return {}
    if not isinstance(data, dict):
        errors.append(f"{name} 顶层应为映射")
        return {}
    return data


def main() -> int:
    code_metrics = _code_metric_names()
    if not code_metrics:
        errors.append("从 src/ 未提取到任何 sdt_* 指标名")

    # ── prometheus.yml ──
    prom = _check_yaml("prometheus.yml")
    for key in ("global", "scrape_configs", "rule_files"):
        if key not in prom:
            errors.append(f"prometheus.yml 缺 {key}")
    for rf in prom.get("rule_files", []):
        # 容器内路径 /etc/prometheus/rules.yml → 本地 monitoring/rules.yml
        local = MON / Path(rf).name
        if not local.exists():
            errors.append(f"prometheus.yml rule_files 指向不存在的本地文件: {rf}")
    jobs = {j.get("job_name") for j in prom.get("scrape_configs", [])}
    if "sdt-qa-bot" not in jobs:
        errors.append("prometheus.yml 缺 job_name=sdt-qa-bot")

    # ── rules.yml ──
    rules = _check_yaml("rules.yml")
    groups = rules.get("groups")
    if not isinstance(groups, list) or not groups:
        errors.append("rules.yml 无 groups")
        groups = []
    alert_count = 0
    for g in groups:
        for r in g.get("rules", []):
            name = r.get("alert")
            if not name:
                continue
            alert_count += 1
            if not r.get("expr"):
                errors.append(f"告警 {name} 缺 expr")
            if not r.get("for"):
                errors.append(f"告警 {name} 缺 for（易抖动）")
            if not r.get("labels", {}).get("severity"):
                errors.append(f"告警 {name} 缺 severity 标签")
            if not r.get("annotations", {}).get("summary"):
                errors.append(f"告警 {name} 缺 annotations.summary")
            # 校验 expr 中的 sdt_* 指标名都存在（含 _bucket/_sum/_count 后缀还原）
            for metric in re.findall(r"\b(sdt_[a-z0-9_]+)", r.get("expr", "")):
                base = re.sub(r"_(bucket|sum|count)$", "", metric)
                if base not in code_metrics:
                    errors.append(
                        f"告警 {name} 引用了代码中不存在的指标: {metric}"
                    )
    if alert_count < 8:
        errors.append(f"告警数量偏少（{alert_count}），预期 ≥8")

    # ── alertmanager.yml ──
    am = _check_yaml("alertmanager.yml")
    receivers = {r.get("name") for r in am.get("receivers", [])}
    route_recv = am.get("route", {}).get("receiver")
    if route_recv not in receivers:
        errors.append(f"alertmanager route.receiver={route_recv} 不在 receivers {receivers}")
    for sub in am.get("route", {}).get("routes", []):
        if sub.get("receiver") not in receivers:
            errors.append(f"alertmanager 子路由 receiver={sub.get('receiver')} 未定义")
    # 抑制规则引用的某告警名可不存在，只校验结构
    for rule in am.get("inhibit_rules", []):
        if "source_matchers" not in rule or "target_matchers" not in rule:
            errors.append("alertmanager inhibit_rules 缺 source/target matchers")

    # ── docker-compose.yml ──
    dc = _check_yaml("docker-compose.yml")
    services = dc.get("services", {})
    for need in ("prometheus", "alertmanager", "webhook"):
        if need not in services:
            errors.append(f"docker-compose 缺服务: {need}")

    # ── 结果 ──
    print(f"代码指标名: {len(code_metrics)} 个")
    print(f"告警规则: {alert_count} 条")

    # ── promtool（若可用）：规则语法 + 告警触发单元测试 ──
    import shutil
    import subprocess

    promtool = shutil.which("promtool") or next(
        (str(p) for p in Path("/tmp").glob("prometheus-*/promtool")), None
    )
    if promtool:
        for args, label in (
            ([promtool, "check", "rules", str(MON / "rules.yml")], "check rules"),
            ([promtool, "test", "rules", str(MON / "rules_test.yml")], "test rules"),
        ):
            r = subprocess.run(args, capture_output=True, text=True)
            if r.returncode != 0:
                errors.append(f"promtool {label} 失败: {r.stdout.strip()[-300:]}")
            else:
                print(f"promtool {label}: OK")
    else:
        print("promtool 不可用，跳过语法/单元测试（YAML+指标名校验已覆盖）")

    if errors:
        print("\n❌ 校验未通过:")
        for e in errors:
            print(f"  - {e}")
        return 1
    print("\n✅ 监控配置校验通过")
    return 0


if __name__ == "__main__":
    sys.exit(main())
