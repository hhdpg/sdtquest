"""生成回归评测的黄金集。

每条用例：问题 → 期望命中的卡片 → 答案里必须出现的关键事实。

为什么要有「必须出现的关键事实」：
    结构校验（validate_cards）和检索回归（eval_cards）都测不出
    「检索对了、答案却只说『去某页面查看』」这类缺陷。
    2026-11 实测：同一批卡片，提示词改前要点覆盖 72%，改后 97%，
    该指标是唯一能抓到这种退化的。

维护约定：
    · key_facts 取自卡片正文的原文用词，不要改写成同义词
      （否则模型用同义表述会被误判为缺失）
    · 一个事实用 2-6 个字、有区分度的词，别用「订单」这种泛词
    · 用户换个说法提问的用例（口语化）与标准问法都要有
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class GoldenCase:
    """一条黄金集用例。"""

    question: str
    expected_card: str
    key_facts: tuple[str, ...] = ()
    # 期望拒答：知识库没有答案，应回答「没有资料」
    should_refuse: bool = False
    # 可接受的替代卡片：两张卡内容边界重叠时，命中任意一张都算检索正确。
    # 只用于已确认的卡片设计重叠，不要拿来放宽检索标准。
    acceptable_cards: tuple[str, ...] = ()


# ── 有答案的问题：必须命中卡片，且答案含全部关键事实 ──
GOLDEN_CASES: tuple[GoldenCase, ...] = (
    # 订单域
    GoldenCase(
        "怎么下单",
        "order-task-create",
        ("新建订单", "下单"),
    ),
    GoldenCase(
        "订单怎么创建",
        "order-task-create",
        ("新建订单",),
    ),
    GoldenCase(
        "订单都有哪些状态",
        "order-state-machine",
        ("导入", "已下单", "已取件", "运输中", "派送中", "已完成"),
    ),
    GoldenCase(
        "订单状态有哪几种",
        "order-state-machine",
        ("导入", "运输中", "已完成"),
    ),
    GoldenCase(
        "下单类型有哪些区别",
        "order-glossary-order-types",
        ("标准", "异地代发", "调拨", "退货"),
    ),
    GoldenCase(
        "下单类型怎么选",
        "order-glossary-order-types",
        ("标准", "异地代发", "调拨", "退货"),
    ),
    GoldenCase(
        "怎么取消订单",
        "order-rule-cancel-delete",
        ("取消",),
    ),
    GoldenCase(
        "怎么修改订单",
        "order-rule-modify-limits",
        ("修改订单信息",),
    ),
    GoldenCase(
        "怎么批量导出POD",
        "order-task-export-pod",
        ("20", "zip"),
    ),
    GoldenCase(
        "取件时间选不了",
        "order-trouble-pick-time",
        ("2",),
    ),
    # 顺店通通用
    GoldenCase(
        "工单有哪些类型",
        "sdt-glossary-ticket-types",
        ("转寄", "退回", "破损", "遗失"),
    ),
    GoldenCase(
        "月结挂账有哪几种方式",
        "sdt-glossary-monthly-billing-modes",
        ("按组织", "按成本类型", "顺丰产品", "自选"),
    ),
    GoldenCase(
        "版本有哪些套餐",
        "sdt-glossary-pricing-edition",
        ("标准版", "专业版", "高级版", "旗舰版"),
    ),
    GoldenCase(
        "怎么加员工账号",
        "sdt-task-add-account",
        ("账号",),
    ),
    GoldenCase(
        "运费预算超了会怎样",
        "sdt-rule-freight-budget",
        ("审批", "寄付现结"),
    ),
    GoldenCase(
        "库存怎么管理",
        "sdt-task-inventory-query",
        ("库存",),
    ),
    GoldenCase(
        "面单打印怎么设置",
        "sdt-task-print-settings",
        ("打印",),
    ),
    GoldenCase(
        "怎么对账",
        "sdt-task-order-reconcile",
        ("对账",),
    ),
    # 人力资源
    GoldenCase(
        "怎么发起第三方测评",
        "hr-task-create-assessment",
        ("测评",),
    ),
    GoldenCase(
        "测评怎么导入参与人员",
        "hr-task-import-participants",
        ("导入",),
    ),
    # 供应链（2026-11-25 补卡）
    GoldenCase(
        "怎么开通外部WMS",
        "sdt-task-wms-setup",
        ("百川", "仓库"),
    ),
    GoldenCase(
        "WMS对接的秘钥怎么填",
        "sdt-task-wms-setup",
        ("秘钥",),
    ),
    GoldenCase(
        "物流计价规则怎么配",
        "sdt-task-logistics-pricing",
        ("标快", "特快", "卡航"),
    ),
    GoldenCase(
        "计价对账是干什么的",
        "sdt-task-logistics-pricing",
        ("计价",),
    ),
    GoldenCase(
        "订单执行统计能看什么",
        "sdt-task-order-execution-stats",
        ("在途路由",),
    ),
    GoldenCase(
        "要货单怎么建",
        "sdt-task-requirement-goods-list",
        ("发货仓库",),
    ),
    GoldenCase(
        "要货单和发货单有什么区别",
        "sdt-glossary-supply-concepts",
        ("要货单", "发货单"),
    ),
    GoldenCase(
        "补货建议会自动生成要货单吗",
        "sdt-glossary-supply-concepts",
        ("不会",),
    ),
    GoldenCase(
        "为什么发货仓库选不到",
        "sdt-rule-supply-tags",
        ("仓库", "标签"),
    ),
    GoldenCase(
        "提示收件信息不完善出不了运单",
        "sdt-trouble-receipt-info-incomplete",
        ("收件",),
    ),
    GoldenCase(
        "收单商品在哪里管理",
        "sdt-task-receipt-goods",
        ("收单商品管理",),
    ),
    # 运单管理（2026-11-25 补卡）
    GoldenCase(
        "运单审批怎么操作",
        "sdt-task-waybill-approval",
        ("审核", "驳回"),
    ),
    GoldenCase(
        "审批进度在哪查",
        "sdt-task-waybill-approval",
        ("审批进度查询",),
    ),
    GoldenCase(
        "合单发货怎么用",
        "sdt-task-waybill-merge",
        ("合并",),
    ),
    GoldenCase(
        "自动合单规则怎么配",
        "sdt-task-waybill-merge",
        ("自动合单规则配置", "一级组织管理员"),
    ),
    GoldenCase(
        "小程序下单支持快递包裹还是同城急送",
        "sdt-task-mini-program-order",
        ("快递包裹", "同城急送"),
    ),
    # 线上失败问题回归（2026-11-26）
    GoldenCase(
        "预充值账户服务在哪里",
        "sdt-task-prepay-account",
        ("服务开通", "预充值账户"),
    ),
    GoldenCase(
        "全渠道路由查询的额度在哪里充值",
        "sdt-task-prepay-account",
        ("服务开通", "充值"),
    ),
    GoldenCase(
        "安踏接口下单的月结配置在哪里配置",
        "sdt-task-anta-monthly-added-service",
        ("安踏配置", "月结增值服务配置"),
    ),
    GoldenCase(
        "多人共用一个账号下单能查到是谁下的单吗",
        "sdt-rule-order-creator-trace",
        ("下单人", "账号"),
    ),
    # 业务配置域（2026-11-27 补卡）
    GoldenCase(
        "预分配单号怎么用",
        "sdt-task-allot-order-no",
        ("一单一码", "单号"),
    ),
    GoldenCase(
        "业务分发渠道配置是干什么的",
        "sdt-task-distribution-channel",
        ("云链", "BSP"),
    ),
    GoldenCase(
        "业务类型配置怎么配",
        "sdt-task-business-type-config",
        ("重量", "业务类型"),
    ),
    GoldenCase(
        "商品信息维护怎么导入商品",
        "sdt-task-product-info",
        ("商品编码", "导入"),
    ),
    GoldenCase(
        "审批设置怎么配",
        "sdt-task-approval-settings",
        ("审批规则", "组织"),
    ),
    GoldenCase(
        "渠道物流映射和增值服务映射是干什么的",
        "sdt-glossary-electronic-face-mapping",
        ("电子面单", "编码"),
    ),
    GoldenCase(
        "自动打标策略怎么用",
        "sdt-task-order-tag",
        ("自动打标", "条件"),
    ),
    GoldenCase(
        "三方物流配置怎么配",
        "sdt-task-third-logistics",
        ("物流公司", "组织"),
    ),
    GoldenCase(
        "订单调度方案是干什么的",
        "sdt-task-order-scheduling",
        ("调度方案", "物流"),
    ),
    GoldenCase(
        "批量下单模板怎么自定义",
        "sdt-task-batch-template",
        ("自定义模板", "使用范围"),
    ),
    # 业务配置域第二批（2026-11-27）
    GoldenCase(
        "月结账号设置在哪",
        "sdt-task-monthly-card-rules",
        ("月结账号规则配置", "到付月结"),
    ),
    GoldenCase(
        "数据字典怎么维护",
        "sdt-task-data-dictionary",
        ("字典类型", "字典项"),
    ),
    GoldenCase(
        "企微同步过来的员工没有权限怎么办",
        "sdt-task-wecom-permission",
        ("默认授权", "分组"),
    ),
    GoldenCase(
        "微信绑定失效了怎么办",
        "sdt-task-wechat-binding",
        ("已失效", "重新绑定"),
    ),
    GoldenCase(
        "门店要货超时怎么配",
        "sdt-task-receipt-center-config",
        ("要货超时", "小时"),
    ),
    GoldenCase(
        "供应商扫码寄件怎么弄",
        "sdt-task-inbound-qrcode",
        ("外部人员", "下单选项"),
    ),
    GoldenCase(
        "安踏预埋运单是干什么的",
        "sdt-task-anta-prepare-waybill",
        ("母运单号", "合单"),
    ),
    # 运营管理域（2026-11-27）
    GoldenCase(
        "商户管理能做什么",
        "sdt-task-merchant-manage",
        ("变更负责人", "重置密码"),
    ),
    GoldenCase(
        "登录页的广告图在哪换",
        "sdt-task-advertising",
        ("投放位置", "PC端登录页"),
    ),
    GoldenCase(
        "售卖情况在哪看",
        "sdt-task-sell-info",
        ("购买记录", "导出"),
    ),
    GoldenCase(
        "客户反馈在哪登记",
        "sdt-task-customer-voice",
        ("反馈类型", "待处理"),
    ),
    GoldenCase(
        "月结卡服务费怎么配",
        "sdt-task-service-config",
        ("服务代码", "服务金额"),
    ),
    GoldenCase(
        "订阅订单在哪看",
        "sdt-task-subscription-order",
        ("订阅版本", "订阅周期"),
    ),
    GoldenCase(
        "数字商店订单在哪看",
        "sdt-task-digital-store-order",
        ("订单渠道", "兑换码"),
    ),
    GoldenCase(
        "商机管理是什么",
        "sdt-task-opportunity-manage",
        ("潜在客户", "脱敏"),
    ),
    GoldenCase(
        "同城订单明细在哪看",
        "sdt-task-local-order-details",
        ("大区", "同城店铺ID"),
    ),
    GoldenCase(
        "Agent额度管理是干什么的",
        "sdt-task-agent-quota",
        ("额度", "使用量"),
    ),
    GoldenCase(
        "怎么判断客户用没用起来",
        "sdt-task-merchant-monitor",
        ("登录天数", "业务单量"),
    ),
    # 履约中心域（2026-11-27）
    GoldenCase(
        "极速模式和标准模式有什么区别",
        "perf-task-system-mode",
        ("商品", "库存"),
    ),
    GoldenCase(
        "订单怎么自动分配到哪个仓库",
        "perf-task-split-config",
        ("收货地址", "默认仓库"),
    ),
    GoldenCase(
        "履约订单是什么流程",
        "perf-flow-order-fulfill",
        ("审核", "生成发货单"),
    ),
    GoldenCase(
        "发货单转仓怎么操作",
        "perf-task-deliver-order",
        ("转仓", "组合"),
    ),
    GoldenCase(
        "Zara订单在哪看",
        "perf-task-zara-ftp-order",
        ("FTP", "手动拉单"),
    ),
    GoldenCase(
        "订单没同步过来怎么排查",
        "perf-task-sync-task",
        ("同步任务", "重新同步"),
    ),
    GoldenCase(
        "博西订单怎么合单",
        "perf-task-bsh-order",
        ("收件地址", "合单"),
    ),
    GoldenCase(
        "博西发货单怎么批量下单",
        "perf-task-bsh-delivery",
        ("批量下单", "修改收件人信息"),
    ),
    GoldenCase(
        "收款方式能自定义吗",
        "perf-task-payment-method",
        ("系统预置", "启用"),
    ),
    GoldenCase(
        "怎么手工新增履约订单",
        "perf-task-manual-order",
        ("批量", "商品库"),
    ),
    # 阿迪运单管理域（2026-11-27）
    GoldenCase(
        "阿迪所有订单在哪看",
        "adi-task-all-order",
        ("推送状态", "手动推送"),
    ),
    GoldenCase(
        "阿迪IB订单是什么",
        "adi-task-ib-order",
        ("3PL", "POD"),
    ),
    GoldenCase(
        "按箱交接推送失败怎么办",
        "adi-task-repush-pages",
        ("重推", "推送状态"),
    ),
    GoldenCase(
        "阿迪下单配置在哪配",
        "adi-task-order-config",
        ("月结账号", "网点代码"),
    ),
    GoldenCase(
        "阿迪客户主数据在哪看",
        "adi-task-customer-master",
        ("发货编码", "客户负责人"),
    ),
    GoldenCase(
        "客户样章在哪查",
        "adi-task-customer-seal",
        ("样章", "发货编码"),
    ),
    GoldenCase(
        "阿迪运单的收货人地址电话在哪查",
        "adi-task-receiver-info",
        ("收方信息", "收货人"),
    ),
    GoldenCase(
        "阿迪运单怎么手工下单",
        "adi-task-create-order",
        ("发货仓库", "揽收信息"),
    ),
    # 订单管理域（2026-11-27）
    GoldenCase(
        "批量新增订单怎么用",
        "order-task-batch-new",
        ("仅下单", "下单并打印"),
    ),
    GoldenCase(
        "新建散单怎么下单",
        "order-task-scatter-order",
        ("下单类型", "零星"),
    ),
    GoldenCase(
        "审批管理在哪",
        "order-task-audit-manage",
        ("审批通过", "审批驳回"),
    ),
    GoldenCase(
        "调拨下单怎么操作",
        "order-task-transfer-order",
        ("门店编码", "调拨"),
    ),
    GoldenCase(
        "付款码使用查询在哪",
        "order-task-paycode-query",
        ("批量成本标记", "付款码"),
    ),
    GoldenCase(
        "三方物流导入列表怎么用",
        "order-task-third-logistics-import",
        ("快递公司", "批量下单"),
    ),
    GoldenCase(
        "大华融合面单是什么",
        "order-task-dahua-merge",
        ("获取物流", "重新推送"),
    ),
    GoldenCase(
        "大批量下单怎么操作",
        "order-task-large-order",
        ("批次号", "序号"),
    ),
    GoldenCase(
        "打印记录查询在哪",
        "order-task-print-log",
        ("刷新打印状态", "打印状态"),
    ),
    GoldenCase(
        "安踏子母件异常订单在哪看",
        "order-task-anta-sub-abnormal",
        ("追加子单", "标记处理"),
    ),
    # 基础配置域（2026-11-27）
    GoldenCase(
        "接口日志在哪查",
        "sdt-task-interface-log",
        ("接口调用状态", "请求数据"),
    ),
    GoldenCase(
        "客户说没收到邮件怎么办",
        "sdt-task-email-log",
        ("发送状态", "重发"),
    ),
    GoldenCase(
        "仓库列表怎么维护",
        "sdt-task-warehouse-manage",
        ("默认仓库", "仓库编码"),
    ),
    GoldenCase(
        "同步商品是干什么的",
        "sdt-task-wms-sync-goods",
        ("同步详情", "同步成功数"),
    ),
    # 收单中心域（2026-11-27）
    GoldenCase(
        "收单管理在哪",
        "sdt-flow-quick-receipt",
        ("收单码", "批量接单"),
    ),
    GoldenCase(
        "收货质检怎么操作",
        "sdt-task-receive-inspect",
        ("质检通过", "质检未通过"),
    ),
    GoldenCase(
        "门店库存在哪查",
        "sdt-task-store-stock",
        ("可用库存", "在途库存"),
    ),
    GoldenCase(
        "销售报表怎么导入",
        "sdt-task-sale-report-import",
        ("销售数量", "单据时间"),
    ),
    GoldenCase(
        "合理补货数量怎么改",
        "sdt-task-replenishment-demand",
        ("合理补货数量", "重算"),
    ),
    GoldenCase(
        "补货建议管理在哪",
        "sdt-task-replenishment-advice",
        ("补货建议批次", "策略编号"),
    ),
    # 收单报表域（2026-11-27）
    GoldenCase(
        "收单报表首页怎么看",
        "sdt-task-receipt-report-overview",
        ("要货总览", "要货完成率"),
    ),
    GoldenCase(
        "异常单合计怎么算的",
        "sdt-task-receipt-report-overview",
        ("超时关闭", "要货失败", "已取消"),
    ),
    GoldenCase(
        "平均接单时效怎么算",
        "sdt-task-receipt-report-overview",
        ("接单时间", "分配成功"),
    ),
    GoldenCase(
        "转化率怎么算",
        "sdt-task-receipt-report-conversion",
        ("48", "销售记录", "完成时间"),
    ),
    GoldenCase(
        "有要货量但是没有转化率是怎么回事",
        "sdt-task-receipt-report-conversion",
        ("销售报表导入",),
    ),
    GoldenCase(
        "店铺排行里的拒单数包含超时自动拒单吗",
        "sdt-task-receipt-report-rank",
        ("不包含", "超时关闭数"),
    ),
    GoldenCase(
        "接单率和拒单率的分母是什么",
        "sdt-task-receipt-report-rank",
        ("订单总数", "拒单率"),
    ),
    GoldenCase(
        "拒单明细报表怎么看",
        "sdt-task-receipt-report-refuse",
        ("拒单类型维度", "拒单门店维度"),
    ),
    # 详情页并入 / 账户合卡（2026-11-27）
    GoldenCase(
        "电子面单配置详情在哪",
        "sdt-task-shop-manage",
        ("基础配置", "扩展配置"),
    ),
    GoldenCase(
        "商品详情怎么保存",
        "sdt-task-product-center",
        ("商品基础信息", "商品规格信息"),
    ),
    GoldenCase(
        "需求新增和需求编辑有什么区别",
        "sdt-flow-requirement-plan",
        ("要求到货日期", "一致"),
    ),
    GoldenCase(
        "账户流水记录在哪看",
        "sdt-task-account-record",
        ("账户变更项", "关联查询ID"),
    ),
    GoldenCase(
        "查询单据记录怎么看",
        "sdt-task-account-record",
        ("系统查询ID", "返回结果"),
    ),
    # 订单中心 / 智能监控 / 数据中心 / 小域（2026-11-30 补齐）
    GoldenCase(
        "展销列表能做什么操作",
        "sdt-task-event-exhibit",
        ("要货计划", "还货计划"),
    ),
    GoldenCase(
        "展销活动状态有哪些",
        "sdt-task-event-exhibit",
        ("未开始", "要货中", "已结束"),
    ),
    GoldenCase(
        "入库单哪个状态可以同步到WMS",
        "sdt-task-warehouse-inbound",
        ("已创建", "已同步"),
    ),
    GoldenCase(
        "入库单同步失败什么原因",
        "sdt-task-warehouse-inbound",
        ("仅限已创建状态可同步",),
    ),
    GoldenCase(
        "O2O订单列表在哪查",
        "sdt-task-o2o-order-list",
        ("一级组织", "100"),
    ),
    GoldenCase(
        "监控管理在哪看超时的运单",
        "sdt-task-monitor-list",
        ("即将超时", "已超时"),
    ),
    GoldenCase(
        "智能监控数据怎么查运单轨迹",
        "sdt-task-monitor-data",
        ("母单号", "子级单号"),
    ),
    GoldenCase(
        "取件超时和无人接单是什么意思",
        "sdt-task-monitor-data",
        ("取件超时", "无人接单"),
    ),
    GoldenCase(
        "路由推送失败的原因提示有哪些",
        "sdt-task-route-supple-push",
        ("未查询到路由", "主表没有此运单号"),
    ),
    GoldenCase(
        "下载中心的文件什么时候能下载",
        "sdt-task-download-center",
        ("06:00",),
    ),
    GoldenCase(
        "订单统计的完成率怎么算",
        "sdt-task-order-stats",
        ("已完成", "不含已关闭"),
    ),
    GoldenCase(
        "运单签收率怎么算",
        "sdt-task-order-execution-stats",
        ("已签收", "揽收时间"),
    ),
    GoldenCase(
        "寄件地址导出脱敏和明文有什么区别",
        "sdt-task-address-book",
        ("脱敏", "明文"),
    ),
    GoldenCase(
        "钉钉通知没发出去怎么重发",
        "sdt-task-dingtalk-notify-log",
        ("最终失败", "重发"),
    ),
    GoldenCase(
        "库存流水里的操作前数量和操作后数量怎么看",
        "sdt-task-inventory-flow",
        ("操作前数量", "操作后数量"),
    ),
    GoldenCase(
        "菜单管理里能配哪些字段",
        "sdt-task-menu-manage",
        ("菜单 URL", "接口 URL"),
    ),
    # 结算管理域（2026-11-27）
    GoldenCase(
        "账单设置是什么",
        "settle-task-bill-set",
        ("月结协议", "月结账期"),
    ),
    GoldenCase(
        "账单详情怎么看",
        "settle-task-bill-detail",
        ("待对账", "标记付款"),
    ),
    GoldenCase(
        "账单明细在哪看",
        "settle-task-bill-detail-list",
        ("实际计费重量", "实际运费"),
    ),
    GoldenCase(
        "账户管理是什么",
        "settle-task-account-manage",
        ("冻结金额", "警戒金额"),
    ),
    GoldenCase(
        "账户充值管理在哪",
        "settle-task-account-recharge",
        ("立即充值", "充值历史"),
    ),
    GoldenCase(
        "快递鸟对账单是什么",
        "settle-task-kdn-check",
        ("分账状态", "退票"),
    ),
    GoldenCase(
        "账户管理和预充值账户有什么区别",
        "settle-task-account-manage",
        ("运费", "付费接口"),
    ),
    # 物流成本对账域（2026-11-27）
    GoldenCase(
        "运单运费流水详情怎么看",
        "cost-task-freight-flow-detail",
        ("系统核对", "店铺对账"),
    ),
    GoldenCase(
        "物流成本对账单是什么",
        "cost-task-cost-bill",
        ("应付金额", "实付金额"),
    ),
    GoldenCase(
        "物流计价对账是干什么的",
        "cost-task-pricing-reconcile",
        ("系统计算运费", "差额"),
    ),
)


# ── 无答案的问题：必须拒答，不能编造 ──
REFUSAL_CASES: tuple[str, ...] = (
    "我们公司现在的月结卡号是多少",
    "今天天气怎么样",
    "帮我写一首诗",
    "增值税税率是多少",
    "社保怎么交",
    "个税怎么申报",
    "Excel 求和公式怎么写",
    "顺丰股价多少",
    "电脑蓝屏怎么办",
    "年会在哪里办",
)

REFUSAL_MARKER = "没有资料"


def card_ids() -> set[str]:
    """已知卡片 ID 集合（用于校验黄金集不写错卡名）。"""
    from pathlib import Path

    from scripts.card_loader import load_cards

    return {c["card_id"] for c in load_cards(Path("data/cards"))}
