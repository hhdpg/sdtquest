#!/usr/bin/env python3
"""S1：给 trouble 卡补 error_signatures（报错原文）。

报错原文严格取自原资料（客服FAQ、同城报错集、后端错误码、业务规则），
不臆造。脚本按 card_id 映射，在 anchors 之后、module 之前插入
error_signatures 块；已存在则跳过（幂等）。

用法:
    uv run scripts/backfill_error_signatures.py --dry-run   # 只打印
    uv run scripts/backfill_error_signatures.py             # 实际写入
"""

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent.parent))

import yaml
from loguru import logger

# card_id → 报错原文列表（可精确子串匹配的报错片段）
SIGNATURES: dict[str, list[str]] = {
    # ── 客服 FAQ 报错 ──
    "sdt-trouble-reset-password": ["忘记密码", "登陆不上", "无法登录"],
    "sdt-trouble-no-order-permission": ["无法下单", "没有权限"],
    "order-trouble-missing-cost-type": [
        "缺少成本类型等，请联系管理员",
        "非可用成本类型,请正确填写成本类型",
        "非可用付款方式、非可用成本类型",
    ],
    "sdt-trouble-import-address": ["联系人、联系方式、地址等错误"],
    "sdt-trouble-system-exception": ["系统异常，请联系管理员"],
    "sdt-trouble-monthly-card": ["月结卡号不可用", "付款方式错误", "月结卡号注销", "月结卡号冻结", "接入码不匹配"],
    "sdt-trouble-biz-type-unavailable": ["业务类型不可用"],
    "order-trouble-duplicate": ["订单号已存在", "客户订单号重复"],
    "sdt-trouble-duplicate-waybill": ["重复运单号", "运单号重复"],
    "sdt-trouble-order-fail-no-reason": ["下单失败"],
    "sdt-trouble-input-convert-fail": ["请求入参对象转换失败"],
    "sdt-trouble-miniapp-no-access": ["用户无权访问", "用户无权限访问"],
    "sdt-trouble-no-phone": ["没有当前用户电话号码信息"],
    "sdt-trouble-import-excel-error": ["导入excle出错"],
    "sdt-trouble-order-method-mismatch": ["下单方式不符合"],
    # ── 订单规则类 ──
    "order-trouble-export-limit": ["导出数量超限", "导出超限"],
    "order-trouble-merge-box-no": ["箱号重复", "箱号已存在"],
    # ── 开放接口类 ──
    "sdt-api-create-order-fail-reasons": [
        "寄件组织不存在",
        "顾客编码,效验码没有配置",
        "月结卡号未验证",
    ],
    "sdt-api-auth-error-diff": ["参数异常", "非法请求", "appId非法", "签名不通过"],
    "sdt-trouble-wechat-ip-blacklist": ["请求IP已拉入黑名单"],
    # ── 同城/工单类 ──
    "sdt-trouble-ticket-not-found": ["未查到关联订单"],
    "sdt-trouble-receipt-info-incomplete": ["存在【收件信息】不完善的发货单"],
}


def yaml_block(sigs: list[str]) -> str:
    """生成 error_signatures 的 YAML 块（块状列表，转义引号）。"""
    lines = ["error_signatures:"]
    for s in sigs:
        # 用双引号包裹，内部双引号转义；报错原文含中文标点无需额外处理
        escaped = s.replace("\\", "\\\\").replace('"', '\\"')
        lines.append(f'  - "{escaped}"')
    return "\n".join(lines) + "\n"


def insert_signatures(path: Path, sigs: list[str], dry_run: bool = False) -> str:
    """
    在文件的 anchors: 行之后、module: 行之前插入 error_signatures。

    Returns:
        状态：inserted / exists / no-anchor
    """
    text = path.read_text(encoding="utf-8")
    if "error_signatures:" in text:
        return "exists"

    lines = text.splitlines(keepends=True)
    out: list[str] = []
    inserted = False
    for line in lines:
        out.append(line)
        if not inserted and line.lstrip().startswith("anchors:"):
            out.append(yaml_block(sigs))
            inserted = True
    if not inserted:
        return "no-anchor"

    if not dry_run:
        path.write_text("".join(out), encoding="utf-8")
    return "inserted"


def main() -> int:
    parser = argparse.ArgumentParser(description="给 trouble 卡补 error_signatures")
    parser.add_argument("--dir", default="data/cards")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    root = Path(args.dir)
    index = {}
    for p in root.rglob("*.yaml"):
        try:
            d = yaml.safe_load(p.read_text(encoding="utf-8"))
        except yaml.YAMLError:
            continue
        if isinstance(d, dict) and d.get("card_id"):
            index[d["card_id"]] = p

    stats = {"inserted": 0, "exists": 0, "missing": 0, "no-anchor": 0}
    for cid, sigs in SIGNATURES.items():
        p = index.get(cid)
        if p is None:
            logger.warning("卡片不存在，跳过 | card={}", cid)
            stats["missing"] += 1
            continue
        status = insert_signatures(p, sigs, dry_run=args.dry_run)
        stats[status] = stats.get(status, 0) + 1
        print(f"{status:10s} {cid}  {sigs}")

    print("\n统计:", stats)
    return 0


if __name__ == "__main__":
    sys.exit(main())
