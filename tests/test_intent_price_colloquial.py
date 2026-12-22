"""**口语问价漏判** —— 客户问「啥价格」，我们回的是「提车周期」（2026-12-22）

现场
----
#1815「肥仔快乐水」在直播间问「su7 现车啥价格」，
打出来的判据是「命中信号：提车交付」35 分 medium → 话术角度选成 **delivery**，
话术变成「老板，想知道SU7什么时候能提车吗？」—— 客户问的是**价格**，答非所问。

根因
----
「价格询问」词表里有「多少钱|多少米|什么价|…|几折」，
但**没有一句口语问价**：啥价 / 啥价格 / 价格多少 / 价钱 / 价钱呢 / 几个钱。
于是「su7 现车啥价格」只命中「现车」→ 提车交付。

要钉住的
--------
1. 口语问价必须命中「价格询问」
2. 命中后话术角度必须是 **price**（不是 delivery）
3. 门店口播不能因为新词表被翻成线索（回归护栏）
4. 原来判成 high 的不能被降级（别把真客户弄丢）
"""

from __future__ import annotations

import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from src.intelligence.rule_scorer import RuleScorer


def _scorer() -> RuleScorer:
    return RuleScorer()


# ---------------------------------------------------------------- 口语问价

def test_口语问价要命中价格询问():
    """这几句以前一个都判不出来（0 分 → 直接丢掉）"""
    cases = [
        "su7 现车啥价格",
        "啥价格",
        "啥价钱",
        "价格多少",
        "价钱呢",
        "小米gt价格多少",
        "N90啥价",
        "i8比i6贵多少",
    ]
    for text in cases:
        res = _scorer().score(text)
        assert "价格询问" in res.signals, \
            f"{text!r} 没命中「价格询问」（判成 {res.signals} {res.score} 分）"


def test_问价的等级不能低于medium():
    """以前「su7 现车啥价格」只有 35 分 medium；问价至少该跟「多少钱」一样"""
    a = _scorer().score("su7 现车啥价格")
    b = _scorer().score("su7 现车多少钱")
    assert a.score >= b.score, \
        f"口语问价判得比「多少钱」还低：{a.score} < {b.score}"
    assert a.level == "high", f"「su7 现车啥价格」应是 high，实际 {a.level}"


# ---------------------------------------------------------------- 话术角度

def test_话术角度要用价格不是提车周期():
    """打分对了，话术角度也得跟上 —— 否则照样答非所问"""
    from src.outreach.copywriter import Copywriter
    from src.config import get_config

    cfg = get_config()
    cw = Copywriter(cfg.model_dump(), log=lambda m: None)
    lead = {
        "douyin_id": "dyntdof4paiv",
        "danmaku": "su7 现车啥价格",
        "evidence": "su7 现车啥价格",
        "car_model": "SU7",
        "store": "测试门店",
    }
    out = cw.generate(lead, channel="comment")
    assert out.get("ok"), out
    assert out.get("template_id", "").startswith("price"), \
        f"话术角度错了：{out.get('template_id')} → {out.get('text')!r}"


# ---------------------------------------------------------------- 护栏

def test_门店口播不能被翻成线索():
    """新词表不能把门店广告捞成客户 —— 这是最容易犯的错"""
    pitches = [
        "SU7&YU7&小米澎程方案，首付，分期，全款，补贴，点击小风车领取",
        "12月现车资源及购车补贴+权益后台私信领取扣1：SU7系列、扣2：YU7系列",
        "点击右下角小卡片领取最新报价单分期表、门店补贴、展车现车资源",
    ]
    for text in pitches:
        res = _scorer().score(text)
        assert res.score == 0, \
            f"门店口播被判成 {res.score} 分（{res.signals}）：{text!r}"


def test_门店口播的判分不能被这次改动词表动到():
    """改词表只能影响「问价」，不能动门店口播的判分（哪怕原来就没判住）

    ⚠ 下面这几句里，「小米汽车｜…现车资源，价格到店详谈」**本来就**是 65 分 high
    （命中「提车交付」+「门店到店」）—— 那是广告防线的另一个话题，
    不是这次改动词表造成的。这里钉的是「改动词表前后判分一样」。
    """
    import re

    from src.intelligence import rule_scorer as rs

    old_price = re.compile(
        r"多少钱|多少米|什么价|落地|全款|裸车|车价|报价|成交价|优惠价|贵不贵|便宜|几折",
        re.IGNORECASE)
    orig = list(rs._COMPILED_CATEGORIES)
    rs._COMPILED_CATEGORIES[:] = [
        (n, w, old_price if n == "价格询问" else p) for n, w, p in orig]
    try:
        pitches = [
            "SU7&YU7&小米澎程方案，首付，分期，全款，补贴，点击小风车领取",
            "12月现车资源及购车补贴+权益后台私信领取扣1：SU7系列、扣2：YU7系列",
            "点击右下角小卡片领取最新报价单分期表、门店补贴、展车现车资源",
            "小米汽车｜成都龙湖滨江体验店 今日现车资源，价格到店详谈",
        ]
        before = [rs.RuleScorer().score(t).score for t in pitches]
    finally:
        rs._COMPILED_CATEGORIES[:] = orig
    after = [_scorer().score(t).score for t in pitches]
    assert before == after, \
        f"改动词表把门店口播的判分动了：{before} → {after}"


def test_老的价格问法不能降级():
    """加词表只会多认信号，不会少认 —— 老口径认出来的不能掉分"""
    cases = [
        ("su7 多少钱", "价格询问"),
        ("落地价多少", "价格询问"),
        ("全款多少钱提回家", "价格询问"),
        ("置换补贴能抵多少", "金融补贴"),
    ]
    for text, signal in cases:
        res = _scorer().score(text)
        assert signal in res.signals, \
            f"{text!r} 少了「{signal}」（现在 {res.signals} {res.score} 分）"
