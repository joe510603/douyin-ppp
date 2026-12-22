"""规则购车意向打分引擎 — 纯本地规则，零成本零延迟

为什么先做规则而不是 LLM：
1. 直播间的购车信号非常规整（"落地多少" / "全款多少" / "N90多久可以提车" / "店在哪里"），
   关键词 + 权重就能覆盖绝大多数真客户
2. 规则是**实时**的：弹幕一来就判定，不存在批量扫描的时间窗延迟，短命直播间也不漏
3. 零成本、零延迟、不受 API 配额和网络影响
4. 判定依据可追溯（命中了哪些词），比 LLM 的一句话更可审计

LLM 作为可选的第二层：只对规则筛出的少量候选做精排（语义细分、车型归一、话术生成），
一天几十条的量，4B 本地模型完全够用。

打分模型：按「信号类别」计分，同一类别内命中多个词也只加一次分，
避免"多少钱多少钱"把分数刷高。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Optional

from ..models.lead import IntentLevel

# ============================================================
# 信号类别表
# 格式：(类别名, 权重, 正则)
# 权重越高代表离「掏钱买车」越近
# ============================================================

# 「版本选择」的权重
_VERSION_WEIGHT = 16

# 裸的 max/pro/ultra 有两种完全不同的含义，必须分开：
#   「展车有pro吗」        → 点名**那台车**（车型关注），不是问选哪个版本
#   「su7 max和pro哪个好」 → 拿两个版本**比较**，这才是版本询问
# 所以裸后缀不放进词表，另起一条规则：
# 既点名了后缀，又在做比较，才算版本选择。
_VERSION_TRIM_RE = re.compile(r"(?<![a-z0-9])(max|pro|ultra)(?![a-z0-9])", re.IGNORECASE)
_VERSION_CMP_RE = re.compile(
    r"哪个好|哪个贵|哪个强|哪个划算|差多少|差在哪|还是", re.IGNORECASE
)

# v2.0.15 之前的「版本选择」词表：裸 max|pro|ultra 直接算版本询问。
# 留着它是为了能对比新旧口径，把受影响的线索找出来重打分。
_VERSION_OLD_RE = re.compile(
    r"什么版本|有哪些版本|哪个版本|标准版|max|pro|ultra|有什么区别|区别|对比|相比|哪个好",
    re.IGNORECASE,
)

SIGNAL_CATEGORIES: list[tuple[str, int, str]] = [
    # ---- 强购买动作 ----
    ("联系方式", 45,
     r"电话|微信|加\s*[vV]|加\s*[微威薇]|v\s*信|微信号|联系我|留个|私我|私信我|扣\s*[qQ]|QQ"),
    ("价格询问", 40,
     # 「几折」是客户问价的说法（「展车打几折」12-14 实测漏判）。
     # 只收「几折」，不收「打折/折」——「折服」「折叠屏」会误伤，
     # 「9折」是门店报价的说法，不是客户问价。
     #
     # ↓ 2026-12-22 补：口语化的问价说法（「啥价格」「价格多少」「价钱呢」）
     #   原词表一个都没有 → 「su7 现车啥价格」只命中「提车交付」，
     #   判成 medium、话术角度选成「提车周期」——
     #   客户问的是价格，我们回的是提车周期，**答非所问**（实测 #1815 肥仔快乐水）。
     #
     #   全量语料回放（40.1 万条弹幕）：新增 52 条线索，**全是真实问价**
     #   （「小米gt价格多少」「啥价格」「价格呢」「啥价钱」「i8比i6贵多少」…），
     #   门店口播 **0 条**、误判 **0 条**。
     r"多少钱|多少米|什么价|落地|全款|裸车|车价|报价|成交价|优惠价|贵不贵|便宜|几折|"
     # 口语问价：「啥价」「价格多少」「价钱呢」「几个钱」
     r"啥价|价格\s*多少|价格呢|价钱|几个钱|贵多少|便宜多少|价格如何"),
    ("提车交付", 35,
     r"提车|交付|订车|下单|现车|有货|有现车|库存|排产|定金|订了|什么时候能|多久能提|现不现"),
    ("金融补贴", 32,
     r"免息|分期|贷款|首付|置换|补贴|置换补|置换政策|权益|优惠|折扣|降价|以旧换新|"
     # ↓ 2026-11-17 补：买车的人最关心的就是「利息」，但原词表一个都没有
     #   实测 29 句真实购车问法里，9 句被判 0 分直接丢掉，其中 8 句在问利息/手续费/月供。
     #   「0息」用负向断言：允许「享0息」「0利息」，但不吃掉「10息」这种。
     r"(?<![0-9])0\s*息|零息|利息|月供|手续费|"
     # 置换话术：「旧车能抵多少」「能抵扣多少钱」——原词表只有「置换」「以旧换新」
     r"旧车抵|抵多少|抵扣多少|能抵"),
    ("门店到店", 30,
     r"试驾|到店|来店|店在哪|地址|具体位置|门店在哪|哪里提车|展厅|体验店|你们在哪|在哪儿"),
    ("购买流程", 24,
     r"怎么买|在哪买|上牌|保险|购置税|开票|合同|订金|怎么订|怎么购买"),

    # ---- 中等信号 ----
    ("产品参数", 18,
     r"配置|参数|续航|电池|充电|能跑多少|马力|功率|油耗|空间|座椅|后备箱|悬架|刹车|"
     r"智驾|辅助驾驶|空调|音响|后备|天窗|轮毂|尺寸|轴距"),
    # 「版本选择」只认**明确在问版本**的词。
    # 早先用裸 max|pro|ultra 匹配，把「su7max」「N70 Max能讲解一下吗」
    # 「展车有pro吗」这类**点名车型**的弹幕全判成了版本询问——
    # 客户问的根本不是版本，白拿 16 分，话术也套成「几个版本怎么选」，答非所问。
    # 单独提车型（max/pro/ultra）现在走「车型关注」——具体但不撒谎。
    # 两个版本放一起比较（「max和pro哪个好」）由 _VERSION_TRIM_RE + _VERSION_CMP_RE 单独判。
    ("版本选择", _VERSION_WEIGHT,
     r"什么版本|哪个版本|有哪些版本|标准版|版本|有什么区别|区别|对比|相比"),
    ("库存颜色", 14,
     r"有粉色|有紫色|有白色|有黑色|有红色|生产吗|还生产|现不现货|颜色|配色"),
    ("时间节点", 12,
     r"多久|什么时候|什么时候能|几天|下周|当天|能提车吗|能到店吗"),

    # ---- 弱信号 ----
    ("外观内饰", 8,
     r"好看|漂亮|颜值|内饰|外观|颜色|设计|酷|帅"),
    ("泛车提及", 6,
     r"这个车|这车|这款|这型号|车子|你们这个"),
]

# 编译成一个大正则，按类别分组捕获，避免逐词扫描
_COMPILED_CATEGORIES: list[tuple[str, int, re.Pattern]] = [
    (name, weight, re.compile(pattern, re.IGNORECASE))
    for name, weight, pattern in SIGNAL_CATEGORIES
]

# ============================================================
# 排除规则
# ============================================================

# 同行/引流
_SPAM_RE = re.compile(
    r"加\s*微\s*信\s*了\s*解|私域|引流|代运营|起号|涨粉|培训|加群|私我拿|招代理|加盟|课程|代理招募",
    re.IGNORECASE,
)

# 门店营销/引流话术模板（不管哪家门店的，自动回复都会混进弹幕池）
# 例："需要精准报价和补贴情况的朋友们点击小风车"、"后台私信您…报价单"
_CTA_RE = re.compile(
    r"点击\s*小风车|小风车|点击下方|点击下方|后台私信您|点击预约|私信获取|加\s*[vV]\s*领|"
    r"扫码|欢迎咨询|产品顾问线上|专属权益报价单|限时专属权益|"
    r"私信小助理|一对一对接|找小助理|进私信|咨询小助理|找产品顾问",
    re.IGNORECASE,
)

# 店员在直播间回复客户：通常以 @昵称 开头 + 报价/引导话术
# 例："@纷乱人生 不同车型全款与贷款优惠不一样，进私信小助理一对一对接"
_AT_REPLY_RE = re.compile(r"^@\S+\s")

# 营销模板特征词：一条消息里同时出现 ≥2 个，几乎必然是自动回复而非真人提问
_MARKETING_TERMS = (
    "最新", "优惠", "福利", "报价", "补贴", "省利息", "省保险", "权益",
    "欢迎咨询", "产品顾问", "小风车", "新车", "上市", "限时", "专属",
)
_MARKETING_RE = re.compile("|".join(_MARKETING_TERMS), re.IGNORECASE)

# 门店官方号/店员的**广告口播**（2026-11-17 加）
#
# 为什么内容层面也要挡（不能只靠账号身份）：
# 排除自家账号靠的是 secUid 比对（自家账号集合 + 当前主播），
# 那是**单点防线** —— 只要有一个门店账号不在监控名单里、
# 或者那条弹幕的 secUid 读不到，它在别人直播间发的口播就会变成
# 「高意向客户线索」，程序对着同行/自己人的号发留言广告
# （2026-11-17 实测踩过：给金牛凯德官方号真发了一条）。
#
# 所以补一道内容防线：这些是**广告结构**，真人客户不会这么说。
#
# ⚠ 只认「动作 + 位置 + 领取」的组合，**不认单个词**：
#   「私信」单独出现是真客户（「私信我」是联系方式信号，45 分），
#   「报价单发我」也是真客户 —— 这两个绝不能排除。
_STORE_PITCH_RE = re.compile(
    r"点击\s*右下角|"
    r"右下角.{0,4}(小卡片|卡片|小风车|按钮|图标|入口)|"
    r"领取\s*(免费|专属)?\s*报价单|免费报价单|"
    r"私信\s*主播\s*(领取|了解|预约|咨询)|"
    r"点击\s*小卡片|"
    # 「领6000」「领3000补贴」—— **送具体金额** 是广告话术，
    # 真人客户不会这么写（客户说的是「能抵多少」「能领多少」）。
    r"领\s*\d{3,}|"
    # 「特价展车资源表」—— **「资源表」是纯门店词**，客户不会说这个词。
    # 实测全库 32 条含「资源表」的弹幕全是自家门店口播，
    # 其中「扣1，发送澎程系列、YU7、SU7报价单或现车、特价展车资源表」
    # 原本被判成 high 75 分（价格询问+提车交付）→ 会变成线索去发广告。
    r"资源表",
    re.IGNORECASE,
)

# 「罗列式广告」：真人客户是**提问**，不会**罗列**金融方案。
#   「首付、分期、全款、补贴」  → 门店在念方案（各店通用脚本）→ 是广告
#   「首付、分期哪个划算」      → 客户在问 → **不是**广告
#   「首付10万，够吗」          → 只有一个方案词 → 不是广告
#   「落地价，裸车价多少」      → 价格词不在表里 → 不是广告
# 所以：罗列 + **没有提问标志** 才算广告。
_STORE_AD_PLAN_TERMS = (
    r"首付|分期|全款|补贴|免息|0\s*息|零息|置换|权益|优惠|折扣|降价|现车|提车|订车|下单"
)
_STORE_AD_LIST_RE = re.compile(
    rf"(?:{_STORE_AD_PLAN_TERMS}).{{0,8}}[、,，/].{{0,8}}(?:{_STORE_AD_PLAN_TERMS})",
    re.IGNORECASE,
)

# 提问标志：出现这些就是在**问**，不是在念方案
# 「是不是」「能不能」「行不行」也是问句 —— 客户很常用（"置换是不是能抵3万"），
# 不能因为「置换」和「提车」都在方案词表里就把人家当广告排掉。
_CUSTOMER_QUESTION_RE = re.compile(
    r"哪个|哪种|怎么|怎样|还是|划算|合适|区别|对比|多少|是不是|能不能|行不行|"
    r"吗|呢|\?|？"
)

# ============================================================
# 「展车」类看车问询（2026-12-15 补）
# ============================================================
#
# 背景：客户问「这个白色车是展车吗」被判 0 分**直接丢掉**
# （2026-12-15 实测：15:01 客户「消防工程安装老张」，
#   当天库里 0 条线索 —— 真客户就这么被漏掉了）。
# 「展车」跟「现车」是同一类需求（能不能看到这台车），
# 所以跟「提车交付」同口径（35 分 → medium）。
#
# ⚠ 必须带**提问标志**才认（双保险）：
#   门店口播里「展车」遍地都是 ——
#     「点击右下角小卡片领取最新报价单分期表、门店补贴、展车现车资源」
#   一天能刷几十条。前面已有广告规则挡着，
#   但这里再要求「是问句」，才不会因广告规则漏一条就把门店口播当成客户。
#   全库回放（35.9 万条弹幕）：这条规则单独回放新增 96 条线索，
#   **门店口播 0 条**；
#   不加门控则会把「@客户 展车试驾车都有哦」这类**店员回复**翻成线索。
#
# ⚠ 不与其它信号叠加（只在「没别的信号」时计分）：
#   「展车是不是要便宜一点95折」已经命中「价格询问」（40 分 → medium），
#   再叠 35 分会把它抬成 high（75 分）—— 客户问价不该被抬级。
#   跟「车型关注」一个套路（只在没有别的信号时动态产生）。
_DISPLAY_CAR_RE = re.compile(r"展车|展台|样品车", re.IGNORECASE)
_DISPLAY_CAR_WEIGHT = 35  # 与「提车交付」同口径

# 售后/维权（不是买车意向）
_COMPLAINT_RE = re.compile(
    r"投诉|维权|退款|骗人|欺骗|差评|售后(不|太差|很差)|质量(问题|太差)|欺骗消费者",
    re.IGNORECASE,
)

# ============================================================
# 非汽车领域（游戏/娱乐）内容（2026-12-01 加）
# ============================================================
#
# 背景：采集器有时会**连到别人的直播间**。
# 2026-11-30 实测：三个门店的采集器同时连到了同一个**王者荣耀直播间**
# （web_rid=82485729980 → room_id=7713910190495501091，
#  页面分区写着「王者荣耀 / 竞技游戏」），7893 条游戏弹幕被当成自家
# 直播间的弹幕收了进来，其中 109 条被判成线索，
# **46 条已经对外发了留言/私信**（给游戏玩家发汽车广告）。
#
# 根因在采集侧（从主页抓「第一个直播链接」，没校验房间归属），
# 但**判定侧必须自己也有一道闸**：采集侧不可能 100% 拦得住，
# 而一条游戏弹幕落进汽车线索池，代价是**给真人发错广告**（对外事故、不可逆）。
#
# 判据（分层，避免误伤）：
#   ① 命中「汽车核心词」→ 一定是在聊车，**豁免**（哪怕同时提了游戏）
#   ② 命中「强游戏词」→ 判非汽车内容
#   ③ 命中 ≥2 个「弱游戏词」→ 判非汽车内容
#
# ⚠ 「版本」「对比」这类歧义词**不能**直接当强游戏词：
#   「这个是什么版本」「su7 和 yu7 对比一下」都是**真客户**。
#   所以「版本」「对比」根本不进强词表；「射手」进强词表是因为
#   卖车直播间里几乎不会出现「射手」这两个字。
_GAME_STRONG_RE = re.compile(
    r"王者荣耀|王者|和平精英|原神|英雄联盟|吃鸡|蛋仔派对|三角洲行动|第五人格|"
    r"阴阳师|梦幻西游|召唤师峡谷|打野|上单|中单|下路|野区|蓝buff|红buff|"
    r"推塔|补刀|发育|射手|辅助|段位|铭文|出装|连跪|上分|连胜|开黑|五排|"
    r"公孙离|上官婉儿|娜可露露|司马懿|杨玉环|杀生丸|孙膑|周瑜|橘右京|"
    r"百里守约|兰陵王|孙悟空|诸葛亮|貂蝉|安琪拉|王昭君|嫦娥|西施|甄姬|"
    r"不知火舞|沈梦溪|鬼谷子|钟馗|牛魔|张飞|黄忠|马可波罗|鲁班七号|"
    r"姜子牙|哪吒|刘邦|白起|墨子|庄周|妲己|伽罗|艾琳|李白|铠|虞姬|后羿|"
    r"共鸣之战|共鸣|新赛季|赛季末|下个版本|新版本|版本更新|版本平衡|"
    r"天使之翼|珍传|联动|返场",
    re.IGNORECASE,
)

# 弱游戏词：单独出现不足以定罪（「加强」「优化」偶尔也出现在车语境），
# 要 **≥2 个**同时出现才判非汽车内容。
_GAME_WEAK_RE = re.compile(
    r"加强|削弱|优化|伤害|对比|英雄|皮肤|队友|对面|平衡|重做|调整",
    re.IGNORECASE,
)

# 汽车核心词：命中就**豁免**游戏排除。
# 覆盖客户真正会说的车词 —— 客户在直播间顺口提一嘴游戏时不该被误杀。
_CAR_CORE_RE = re.compile(
    r"su\s*7|yu\s*7|n\s*70|n\s*90|mi\s*max|小米|汽车|车型|落地|裸车|全款|"
    r"首付|月供|利息|免息|零息|提车|订车|现车|有货|库存|排产|试驾|到店|"
    r"门店|体验店|展厅|地址|配置|续航|充电|电池|马力|功率|油耗|空间|座椅|"
    r"后备箱|悬架|刹车|智驾|辅助驾驶|轮胎|轮毂|颜色|配色|内饰|外观|"
    r"售价|多少钱|什么价|优惠|补贴|置换|上牌|保险|购置税|订金|车",
    re.IGNORECASE,
)


def is_non_car_content(text: str) -> bool:
    """这条内容是不是**根本不是聊车**的（游戏/娱乐黑话）

    2026-11-30 实测：抓到王者荣耀直播间，「共鸣之战什么时候返场」
    被「时间节点」判成 12 分 → 变成线索 → 还真给游戏玩家发了汽车广告。
    这里给内容层加一道领域闸。

    「有汽车核心词」优先豁免 —— 客户聊车时顺口提一嘴游戏不该被误杀。
    """
    if not text:
        return False
    if _CAR_CORE_RE.search(text):
        return False
    if _GAME_STRONG_RE.search(text):
        return True
    return len(_GAME_WEAK_RE.findall(text)) >= 2

# 已经是车主（老客户，价值另算）
_OWNER_RE = re.compile(
    r"我的\s*(su7|yu7|n70|n90|车)|我(提|买|开)(了|的)|已提车|已经买了|我的新车|提了车",
    re.IGNORECASE,
)

# 车评/媒体/同行车主（专业内容，不是潜在买家）
_REVIEWER_RE = re.compile(
    r"测评|评测|车评|试驾感受|实拍|参数对比表|科普|做功课|对比一下各",
    re.IGNORECASE,
)

# 售后语境：问的是「修车/事故/理赔」的钱，不是「买车」的钱
# 例："我把别人的小米su7max挂蹭了3个小地方 修的花大概是要多少钱"
#     —— 命中了「多少钱」，但这是问剐蹭修复费，不是问购车落地价。
#     不排除的话话术会回「看到你问SU7多少钱，这个可以给你报个落地价」，
#     答非所问，还可能被当成骚扰。
# 只收明确的损伤/维修词，「质保几年」「保养多少钱」这类仍属购车问题，不能排除。
_AFTERSALE_CONTEXT_RE = re.compile(
    r"刮蹭|剐蹭|蹭(了|到)?|修车|维修|修理|钣金|钣喷|喷漆|定损|理赔|"
    r"事故|碰撞|追尾|换(了)?(配件|零件|轮胎|电池|后视镜|保险)|掉漆|凹了|变形",
    re.IGNORECASE,
)


def is_aftersale_context(text: str) -> bool:
    """这句话问的是「修车/事故/理赔」的钱，不是「买车」的钱

    话术层（copywriter）也要用这个判断——
    否则规则层不把「修车多少钱」算成购车问价了，话术模板却照样匹配上
    「多少钱」然后回「可以给你报个落地价」，照样答非所问。
    """
    return bool(text) and bool(_AFTERSALE_CONTEXT_RE.search(text))


# 某些信号在特定语境下要作废：类别名 → 语境正则
_SIGNAL_CONTEXT_EXCLUDE: dict[str, re.Pattern] = {
    "价格询问": _AFTERSALE_CONTEXT_RE,
}

# ============================================================
# 车型识别
# ============================================================

CAR_MODEL_PATTERNS: list[tuple[str, str]] = [
    (r"su\s*7\s*ultra", "SU7 Ultra"),
    (r"su\s*7", "SU7"),
    (r"yu\s*7", "YU7"),
    # 注意：不能用 \b —— 汉字属于 \w，"N90多久"里的 \b 不成立
    # 改用 ASCII 字符的负向断言，中英文混排都能命中
    (r"(?<![a-z0-9])n\s*70(?![a-z0-9])", "N70"),
    (r"(?<![a-z0-9])n\s*90(?![a-z0-9])", "N90"),
    (r"(?<![a-z0-9])mi\s*x(?![a-z0-9])", "MIX"),
    (r"标准版", "标准版"),
    (r"(?<![a-z0-9])max(?![a-z0-9])", "MAX"),
    (r"(?<![a-z0-9])pro(?![a-z0-9])", "PRO"),
    (r"(?<![a-z0-9])ultra(?![a-z0-9])", "Ultra"),
]

_COMPILED_MODELS: list[tuple[str, re.Pattern]] = [
    (name, re.compile(pattern, re.IGNORECASE)) for pattern, name in CAR_MODEL_PATTERNS
]

# ============================================================
# 阈值
# ============================================================

HIGH_THRESHOLD = 55
MEDIUM_THRESHOLD = 30
LOW_THRESHOLD = 12
# 只提到车型、没有任何购买行为的分数（低于 LOW_THRESHOLD 也仍算命中线索）
MODEL_ONLY_SCORE = 8


@dataclass
class ScoreResult:
    """一条弹幕的打分结果"""

    score: int = 0
    level: str = IntentLevel.NONE.value
    signals: list[str] = field(default_factory=list)
    car_model: str = ""
    excluded: bool = False
    exclude_reason: str = ""

    @property
    def is_lead(self) -> bool:
        """是否值得作为线索"""
        return not self.excluded and self.level != IntentLevel.NONE.value

    @property
    def reason(self) -> str:
        """人类可读的判定依据"""
        if self.excluded:
            return f"已排除：{self.exclude_reason}"
        if not self.signals:
            return "无购车相关信号"
        return "命中信号：" + "、".join(self.signals)


class RuleScorer:
    """规则购车意向打分器"""

    def __init__(self, min_level: str = "low", exclude_aftersale: bool = True,
                 trim_as_version: bool = False):
        self.min_level = min_level
        # 售后语境排除开关。
        # 关掉它就等于回到 v2.0.14 之前的口径——
        # 给「重打分」脚本用：只有开关前后结果不同的线索才是规则变更影响的，
        # 不会把「判定口径不同」误当成「规则变更」。
        self.exclude_aftersale = exclude_aftersale
        # 裸 max/pro/ultra 算不算版本询问。
        # True = v2.0.15 之前的口径（裸后缀直接算版本选择），
        # 也是给「重打分」脚本对比新旧口径用的开关。
        self.trim_as_version = trim_as_version
        # 版本选择这一类要按口径换词表，所以每个实例编译一份
        self._categories = list(_COMPILED_CATEGORIES)
        if trim_as_version:
            self._categories = [
                (name, weight, _VERSION_OLD_RE if name == "版本选择" else pattern)
                for name, weight, pattern in _COMPILED_CATEGORIES
            ]

    def score(self, text: str, nickname: str = "", self_names: Optional[set] = None) -> ScoreResult:
        """
        给一条弹幕打分。

        Args:
            text: 弹幕原文
            nickname: 用户昵称（用于排除自家账号）
            self_names: 自家账号昵称集合（归一化后）

        Returns:
            ScoreResult
        """
        if not text:
            return ScoreResult()

        content = text.strip()

        # ---- 排除 ----
        if self_names and nickname:
            from .intent_analyzer import _normalize_name
            if _normalize_name(nickname) in self_names:
                return ScoreResult(excluded=True, exclude_reason="自家账号")

        if _SPAM_RE.search(content):
            return ScoreResult(excluded=True, exclude_reason="同行/引流")
        if _CTA_RE.search(content):
            return ScoreResult(excluded=True, exclude_reason="门店营销话术")
        if _STORE_PITCH_RE.search(content):
            return ScoreResult(excluded=True, exclude_reason="门店广告口播")
        # 罗列式广告：**没有提问标志**才算广告
        # （「首付、分期哪个划算」是客户提问，不能排除）
        if (
            _STORE_AD_LIST_RE.search(content)
            and not _CUSTOMER_QUESTION_RE.search(content)
        ):
            return ScoreResult(excluded=True, exclude_reason="门店广告口播")
        # 一条消息里出现 ≥2 个营销特征词 → 判定为自动回复模板
        if len(_MARKETING_RE.findall(content)) >= 2:
            return ScoreResult(excluded=True, exclude_reason="营销模板")
        if _COMPLAINT_RE.search(content):
            return ScoreResult(excluded=True, exclude_reason="售后/维权")
        if _OWNER_RE.search(content):
            return ScoreResult(excluded=True, exclude_reason="已是车主")
        if _REVIEWER_RE.search(content):
            return ScoreResult(excluded=True, exclude_reason="车评/专业内容")
        # 非汽车领域（游戏/娱乐黑话）—— 2026-11-30 抓到王者荣耀直播间后加的。
        # 这条闸的作用是「宁可漏一条真客户，也不能给游戏玩家发汽车广告」。
        if is_non_car_content(content):
            return ScoreResult(excluded=True, exclude_reason="非汽车领域内容（游戏/娱乐）")

        # ---- 打分 ----
        model = self.extract_model(content)
        score = 0
        signals: list[str] = []
        for name, weight, pattern in self._categories:
            if not pattern.search(content):
                continue
            # 语境排除：信号命中了，但整句落在不该算这个信号的语境里
            # （例：问「修车多少钱」不算购车「价格询问」）
            ctx_re = _SIGNAL_CONTEXT_EXCLUDE.get(name)
            if (
                ctx_re is not None
                and self.exclude_aftersale
                and ctx_re.search(content)
            ):
                continue
            score += weight
            signals.append(name)

        # 「展车」类看车问询（2026-12-15 补）：
        # 只在**提问**语境、且**没有别的信号**时计分。
        # 「展车」跟「现车」同属「能不能看到这台车」的需求，
        # 但门店口播里「展车」遍地都是，所以必须带提问标志；
        # 已经有别的信号时不再叠加，避免把 medium 抬成 high。
        #
        # ⚠ 点名车型时**让位**给「车型关注」（既有口径，不改）：
        #   「展车有pro吗」是点名那台车，不是问「能不能看车」——
        #   走「车型关注」→ 话术走车型角度（具体但不撒谎）。
        #   这条口径 2026-11-17 特意定过，护栏在
        #   tests/test_outreach_copywriter.py 里，别改回去。
        if (
            not signals
            and not model
            and _DISPLAY_CAR_RE.search(content)
            and _CUSTOMER_QUESTION_RE.search(content)
        ):
            score += _DISPLAY_CAR_WEIGHT
            signals.append("展车看车")

        # 版本比较：点名了 max/pro/ultra，又在做比较（「su7 max和pro哪个好」）
        # → 算版本选择。只点名不比较（「展车有pro吗」）不算，那是点名那台车。
        if (
            not self.trim_as_version
            and "版本选择" not in signals
            and _VERSION_TRIM_RE.search(content)
            and _VERSION_CMP_RE.search(content)
        ):
            score += _VERSION_WEIGHT
            signals.append("版本选择")

        # 只提车型、没有任何购买行为（如"看一下YU7"）→ 记为弱信号
        # 这种情况在直播间很常见，是典型的"对某款车感兴趣但还没问价"
        model_only = False
        if not signals and model:
            score = MODEL_ONLY_SCORE
            signals.append("车型关注")
            model_only = True

        if not signals:
            return ScoreResult(score=0, level=IntentLevel.NONE.value)

        level = IntentLevel.LOW.value if model_only else self._to_level(score)

        # 提到具体车型但没有任何购买行为 → 降到 low（只是好奇）
        if model and score < MEDIUM_THRESHOLD and level != IntentLevel.NONE.value:
            level = IntentLevel.LOW.value

        # @某人 + 购买信号 → 是店员在回复客户，不是客户本人
        if _AT_REPLY_RE.match(content):
            return ScoreResult(excluded=True, exclude_reason="店员回复")

        return ScoreResult(
            score=score,
            level=level,
            signals=signals,
            car_model=model,
        )

    @staticmethod
    def _to_level(score: int) -> str:
        if score >= HIGH_THRESHOLD:
            return IntentLevel.HIGH.value
        if score >= MEDIUM_THRESHOLD:
            return IntentLevel.MEDIUM.value
        if score >= LOW_THRESHOLD:
            return IntentLevel.LOW.value
        return IntentLevel.NONE.value

    @staticmethod
    def extract_model(content: str) -> str:
        """从文本里提取车型"""
        for name, pattern in _COMPILED_MODELS:
            if pattern.search(content):
                return name
        return ""

    def meets_min_level(self, result: ScoreResult) -> bool:
        """是否达到配置的最低等级"""
        order = {
            IntentLevel.NONE.value: 0,
            IntentLevel.LOW.value: 1,
            IntentLevel.MEDIUM.value: 2,
            IntentLevel.HIGH.value: 3,
        }
        return order.get(result.level, 0) >= order.get(self.min_level, 1)


_scorer: Optional[RuleScorer] = None


def get_scorer(min_level: str = "low") -> RuleScorer:
    """获取全局打分器"""
    global _scorer
    if _scorer is None:
        _scorer = RuleScorer(min_level=min_level)
    return _scorer
