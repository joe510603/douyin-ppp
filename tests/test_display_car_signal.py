"""**「展车」盲区** —— 客户问展车被判 0 分、直接丢掉（2026-12-15）

现象
----
2026-12-15 15:01 客户「消防工程安装老张」在德阳万达体验店问：

    这个白色车是展车吗

打分器判 ``level=none, score=0, reason=无购车相关信号`` → **不建线索**
→ 当天库里 0 条线索。对照组：「有现车吗」→ 35 分 medium（提车交付）。

这不是偶发：全库含「展车」的聊天弹幕 901 条（10-11 ~ 12-15），
其中客户问法有 96 条（去重 58 人）全部被静默丢掉。

要钉住的
--------
1. 客户问「展车」→ 必须成线索（不能静默丢真客户）
2. **门店口播里的「展车」绝不能变成线索**（这条最要紧 —— 误伤就是给同行发广告）
3. 店员 @ 客户 说的「展车试驾车都有哦」不是客户
4. 不许抬级：「展车是不是要便宜一点95折」已经是 medium，别叠成 high
5. 「几折」是客户问价（「展车打几折」12-14 实测漏判）；
   但「折服」「折叠屏」不能误伤
6. 新信号必须在话术侧有映射，否则会掉到关键词兜底回错话术
"""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from src.intelligence.rule_scorer import RuleScorer


def _scorer() -> RuleScorer:
    return RuleScorer(min_level="low")


# ---------------------------------------------------------------- 客户问法

def test_customer_display_car_question_is_not_dropped():
    """客户问「展车」必须成线索 —— 这是真客户，不是广告"""
    sc = _scorer()
    phrases = [
        "这个白色车是展车吗",
        "有没有展车吗",
        "展车资源怎么看呢",
        "粉色有展车吗",
        "这个是展车吗",
        "还有没有展车吗？20万左右，小米全新苏七",
        "长沙，长沙有没有展车看？",
        "探索版有展车可以看吗",
    ]
    missed = []
    for t in phrases:
        r = sc.score(t, "客户", set())
        if not r.is_lead:
            missed.append((t, r.level, r.score, r.reason))
    assert not missed, f"客户问展车被判 0 分（被丢掉）：{missed}"


def test_display_car_signal_is_named_for_audit():
    """判定依据要能看出是「展车看车」，不能混成别的信号"""
    r = _scorer().score("这个白色车是展车吗", "客户", set())
    assert "展车看车" in r.signals, f"信号名不对：{r.signals}"
    assert r.level == "medium", f"等级不对：{r.level}"
    assert r.score == 35, f"分数不对（应与「提车交付」同口径）：{r.score}"


def test_named_car_yields_to_model_focus():
    """点名车型时让位给「车型关注」—— 既有口径，不许被这次改动带偏

    「展车有pro吗」是点名那台车，不是问「能不能看车」；
    2026-11-17 特意改成走「车型关注」（话术走车型角度，具体但不撒谎）。
    """
    r = _scorer().score("展车有pro吗", "客户", set())
    assert "展车看车" not in r.signals, f"抢了「车型关注」的口径：{r.signals}"
    assert "车型关注" in r.signals, f"应走车型关注：{r.signals}"


# ---------------------------------------------------------------- 门店口播

def test_store_pitch_with_display_car_stays_excluded():
    """门店口播里的「展车」绝不能变成线索

    这条广告一天能刷几十条（全库 468 条含「展车」的自家门店口播）。
    它变成线索 = 给同行/自己人发汽车广告（2026-11-17 踩过）。
    """
    sc = _scorer()
    ads = [
        "点击右下角小卡片领取最新报价单分期表、门店补贴、展车现车资源",
        "扣1，发送澎程系列、YU7、SU7报价单或现车、特价展车资源表",
        "@多财多亿 万象城展车试驾车都有哦",
        "@随风飞扬 大满配的max展车确实性价比高",
        "@Yjwxy 老板，私信，门店刚下线两台70的展车，香的很",
    ]
    bad = []
    for t in ads:
        r = sc.score(t, "小米汽车｜德阳万达体验店", set())
        if r.is_lead:
            bad.append((t, r.level, r.score, r.signals))
    assert not bad, f"门店口播被当成了线索：{bad}"


def test_store_ad_without_pitch_pattern_still_not_a_lead():
    """门店口播即使没命中广告结构词，也不能因为含「展车」就成了线索

    「万象城展车试驾车都有哦」这种 @ 回复，
    靠的是「是问句」这道门控 + 店员回复排除，两道都要在。
    """
    r = _scorer().score("@多财多亿 万象城展车试驾车都有哦", "小米汽车｜成都万象城店", set())
    assert not r.is_lead, f"店员 @ 回复被当成了线索：{r.signals}"


def test_resource_sheet_ad_is_excluded():
    """「特价展车资源表」这类门店词必须挡住

    实测：全库 32 条含「资源表」的弹幕**全是自家门店口播**，没有一条是客户。
    这条广告原本被判成 high 75（价格询问+提车交付）→ 会变成线索去发广告。
    """
    sc = _scorer()
    r = sc.score("扣1，发送澎程系列、YU7、SU7报价单或现车、特价展车资源表", "小米汽车｜宜宾万达店", set())
    assert not r.is_lead, f"门店广告被判成了线索：{r.level}/{r.score}/{r.signals}"
    assert r.excluded, f"应走排除而不是打分：{r.reason}"


# ---------------------------------------------------------------- 不许抬级

def test_display_car_does_not_inflate_existing_signal():
    """已经有别的信号时，「展车」不再叠加 —— 不能把 medium 抬成 high

    「展车是不是要便宜一点95折」问的是价格（40 分 = medium），
    叠上 35 分会变成 75 分 = high，白白抬级。
    """
    r = _scorer().score("展车是不是要便宜一点95折", "客户", set())
    assert r.score == 40, f"分数被抬高了：{r.score}（{r.signals}）"
    assert r.level == "medium", f"等级被抬高了：{r.level}"


def test_display_car_with_price_keeps_price_signal():
    """「展车多少钱」→ 走价格角度（信号是价格询问，不是展车看车）"""
    r = _scorer().score("展车多少钱", "客户", set())
    assert "价格询问" in r.signals, f"信号不对：{r.signals}"
    assert "展车看车" not in r.signals, f"不该再叠展车信号：{r.signals}"


# ---------------------------------------------------------------- 折扣问法

def test_几折_is_a_price_question():
    """「展车打几折」是客户问价（12-14 实测漏判）"""
    r = _scorer().score("展车打几折", "客户", set())
    assert r.is_lead, f"折扣问法被判 0 分：{r.reason}"
    assert "价格询问" in r.signals, f"信号不对：{r.signals}"


def test_折_lookalikes_are_not_price_questions():
    """「折服」「折叠屏」不是问价 —— 不能因为加了「几折」把无关闲聊捞进来"""
    sc = _scorer()
    for t in ["我们男性都被折服", "苹果折叠屏", "给我打个骨折"]:
        r = sc.score(t, "客户", set())
        assert "价格询问" not in r.signals, f"误判成问价：{t} -> {r.signals}"


# ---------------------------------------------------------------- 话术映射

def test_display_car_signal_has_copywriter_mapping():
    """新信号必须在话术侧有映射

    规则层判了「展车看车」，话术层却没映射 → 掉到关键词兜底 →
    可能选错角度回话术（答非所问）。这里钉住映射存在。
    """
    from src.outreach.copywriter import _SIGNAL_TEMPLATE_MAP

    assert "展车看车" in _SIGNAL_TEMPLATE_MAP, "展车看车 没有话术角度映射"
    assert _SIGNAL_TEMPLATE_MAP["展车看车"] == "display", "展车看车 应走展车/看车角度"


def test_display_car_template_exists_and_is_honest():
    """「展车」角度的话术模板必须存在，且不能瞎承诺

    客户问「这个白色车是展车吗」，回的必须是「帮你查有没有现车、可以到店看」，
    不能回成「提车周期和价格」（答非所问），也不能张口就说「有现车」（不一定是）。
    """
    from src.outreach.copywriter import Copywriter, templates_path
    import yaml

    data = yaml.safe_load(templates_path({}).read_text(encoding="utf-8")) or {}
    tpls = {t.get("id"): t for t in (data.get("templates") or [])}
    assert "display" in tpls, "话术库里没有 display（展车）模板"
    text = " ".join([str(tpls["display"].get("text") or "")] + [
        str(v) for v in (tpls["display"].get("variants") or [])
    ])
    assert "展车" in text or "现车" in text, f"模板没接住「展车」这个词：{text}"

    cw = Copywriter({"comment": {"max_chars": 60, "salutation": "老板",
                                  "salutation_pool": ["老板"], "templates_file": "",
                                  "allow_contact_words": False},
                     "dm": {"max_chars": 120}})
    out = cw.generate({"danmaku": "这个白色车是展车吗", "evidence": "这个白色车是展车吗",
                       "car_model": "", "douyin_id": "dy_x", "nickname": "客户",
                       "store": "德阳万达店", "live_room": "小米汽车｜德阳万达店"})
    assert out.get("template_id", "").startswith("display"), \
        f"话术角度不对：{out.get('template_id')} / {out.get('text')}"
