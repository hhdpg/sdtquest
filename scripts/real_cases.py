"""真实用户问答集（从线上 question_records 抽取并人工标注 gold 卡）。

与另外两个集合的区别:
    · eval_cards.CASES（178 条）：维护者围绕检索词表构造的同域集，
      存在循环验证问题——改了词表它自然就准，不能代表真实问法。
    · golden_cases（145 条）：生成层要点覆盖评测集。
    · **本文件**：只收真实钉钉用户的原话，用来检验「真实问法能否召回正确卡」。

重要背景（2026-12-01 核查，2026-12-04 补充）:
    question_records 共 187 条，其中 **160 条是假数据**
    （`seed_classifier` 120 条模板问法 + `api_debug` 40 条），
    真实用户提问只有 26 条、去重约 20 条。2026-12-04 再次从
    `question_records` 去重抽取真实提问（含反馈标记样本），逐条人工
    判定 gold 后补充到本集；至此真实问法约 28 条。规模仍小，
    但它是唯一没有循环验证污染的样本，每新增一条都很珍贵。

维护约定:
    · 只收真实用户原话，**不做任何改写**（口语、错别字、省略都保留）。
    · gold 卡由人工判定「业务上真正该用哪张卡回答」，不取当年 sources——
      历史 sources 有错答（如「这是什么报错」命中了批量下单卡）。
    · `answerable=False` 表示库里确实无卡可答，或缺少必要条件（如无截图就
      问「图片里报什么」），正确行为是澄清或拒答，不是硬答。
"""

from dataclasses import dataclass


@dataclass(frozen=True)
class RealCase:
    """一条真实问答样本。"""

    question: str
    # 业务上应命中的卡片；answerable=False 时为空
    gold_card: str = ""
    # 库里是否真有卡能答（False = 应当澄清或拒答）
    answerable: bool = True
    # 缺什么才能回答，用于收起时的提示语（如「需要截图或报错原文」）
    missing_context: str = ""
    # 主题相关但答不了细节：库里有同主题卡，却不覆盖用户问的具体字段/参数。
    # 正确行为是给相关卡并说明不覆盖、或先澄清，而不是拿相关卡硬答。
    # 这类单列统计，不与「完全无卡」的澄清样本混算。
    partial: bool = False


REAL_CASES: tuple[RealCase, ...] = (
    # ── 下单类 ──
    RealCase("怎么下单", "order-task-create"),
    RealCase("订单怎么创建", "order-task-create"),
    RealCase("新建运单需要配置些什么", "order-task-create"),
    # 「下单规则怎么配」的 title 原话就在 sdt-rule-order-option-limit，
    # 不是审批规则卡（初次标注错，2026-12-01 核对修正）
    RealCase("下单规则怎么配？", "sdt-rule-order-option-limit"),
    # ── 报表 / 字段 ──
    RealCase(
        "请问下，新增报表里没有看到体积，顺店通的报表不支持添加体积字段吗？",
        "sdt-task-custom-report",
    ),
    RealCase(
        "顺店通 拉取账单，需要增加一个实际重量的字段，但是客户搜不到这个字段是为什么",
        "settle-task-bill-export-fields",
    ),
    # ── 月结 / 接口 ──
    RealCase("接口下单报月结卡号未校验通过什么原因", "sdt-task-verify-monthly-account"),
    RealCase("安踏接口下单的月结配置在哪里配置", "sdt-task-anta-monthly-added-service"),
    # appid 定位不到具体接口，但「接口下单报错原因」应命中失败原因总览卡，
    # 不是「订单确认接口」（初次标注错，2026-12-01 核对修正）
    RealCase("下单接口报错， appid为3425，是什么原因", "sdt-api-create-order-fail-reasons"),
    RealCase("全渠道路由查询 的付费接口， 额度在哪里充值", "sdt-task-prepay-account"),
    RealCase("预充值账户服务在哪里", "sdt-task-prepay-account"),
    # GAP-001：真实提问问的是「IN59 接口参数怎么传」。认证方式 1/2/3 是
    # 丰桥《增值服务产品表》口径，顺店通接口只透传；gold 为专补的 IN59 卡。
    RealCase(
        "顺店通 接口下单，下增值服务 密钥认证 IN59，接口请求参数格式业务数据怎么传，"
        "我看密钥认证支持 1.口令 2.身份证 3.口令/身份证",
        "sdt-api-value-added-in59",
    ),
    # ── 异常 / 排障（这批是新补的 trouble 卡，验证补卡是否生效）──
    RealCase(
        "客户反馈从昨天开始就一直登不上小程序，一直在加载中，辛苦帮忙看下什么问题",
        "sdt-trouble-miniapp-loading",
    ),
    RealCase(
        "客户在微信点击这个链接显示：请求IP已拉入黑名单，什么原因",
        "sdt-trouble-wechat-ip-blacklist",
    ),
    # ── 账号 / 追溯 ──
    RealCase(
        "有个客户那边是多个人使用同一个 顺店通 账号下单，"
        "现在对账想区分是谁下单的，根据运单号，研发那边能查询到对应单号是哪个手机号下的单吗",
        "sdt-rule-order-creator-trace",
    ),
    RealCase("顺店通 的这个标签是怎么用的呀", "sdt-task-order-tag"),
    # ── 下单配置 / 三方物流（2026-12-04 从 question_records 去重补充）──
    # 「批量下单能否发非顺丰」的答案是三方物流导入，而非普通批量导入；
    # 配置入口在 sdt-task-third-logistics，答案卡取导入流程那张。
    RealCase("批量下单能下非顺丰单吗", "order-task-third-logistics-import"),
    RealCase("三方物流配置怎么配置的", "sdt-task-third-logistics"),
    # 「月结卡号未验证」与既有样本同义，gold 一并归到月结验证卡
    RealCase("接口下单报月结卡号未验证，怎么处理", "sdt-task-verify-monthly-account"),
    # ── 主题相关但答不了细节（2026-12-04 从 question_records 去重补充）──
    # 库里有同主题卡（参数/字段/配置表），但都不覆盖用户问的具体项；
    # 正确行为是说明不覆盖或澄清，拿相关卡硬答属于「部分相关误确认」。
    RealCase("接口下单需要哪些参数", answerable=False, partial=True,
             missing_context="具体接口名或对接文档"),
    RealCase("运单列表也能返回保价信息吗", answerable=False, partial=True,
             missing_context="具体查询接口或字段名"),
    RealCase("安踏月结配置表导入哪些字段", answerable=False, partial=True,
             missing_context="配置表模板或字段清单"),
    RealCase("安踏月季配置表导入有哪些字段", answerable=False, partial=True,
             missing_context="配置表模板或字段清单"),
    # ── 无法作答：缺必要条件 ──
    RealCase("图片中报的什么问题", answerable=False,
             missing_context="截图或报错原文"),
    RealCase("图片中的提示什么", answerable=False,
             missing_context="截图或报错原文"),
    RealCase("这是什么报错", answerable=False,
             missing_context="报错原文或截图"),
    RealCase("帮忙看下这是什么情况？导不进去数据", answerable=False,
             missing_context="导入报错原文或截图"),
    # ── 非业务输入 ──
    RealCase("你确定？", answerable=False, missing_context="完整的业务问题"),
)


def answerable_cases() -> tuple[RealCase, ...]:
    """只取「库里确实有卡可答」的样本，用于召回率统计。"""
    return tuple(c for c in REAL_CASES if c.answerable)


def unanswerable_cases() -> tuple[RealCase, ...]:
    """取「应当澄清或拒答」的样本（不含主题相关但答不了细节的 partial）。"""
    return tuple(c for c in REAL_CASES if not c.answerable and not c.partial)


def partial_cases() -> tuple[RealCase, ...]:
    """取「主题有卡但不覆盖细节」的样本，单列统计误确认率。"""
    return tuple(c for c in REAL_CASES if not c.answerable and c.partial)
