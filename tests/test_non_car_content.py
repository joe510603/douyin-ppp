"""非汽车领域（游戏/娱乐）内容不能进线索池（2026-12-01）

实测经过
--------
2026-11-30 19:03-20:44，采集器连到了**王者荣耀直播间**
（web_rid=82485729980 → room_id=7713910190495501091，
页面分区写着「王者荣耀 / 竞技游戏」），
三个门店账号的采集器同时收进了 7893 条游戏弹幕，
其中 109 条被判成线索、**46 条已经对外发了留言/私信**。

两道闸：
1. 判定侧（rule_scorer）—— 游戏黑话直接排除，不建线索
2. 采集侧（live_collector）—— 整个房间都不对时，当场停下来 + 告警
"""

from __future__ import annotations

from src.intelligence.rule_scorer import RuleScorer, is_non_car_content

# 用户 2026-12-01 贴出来的真实污染样本（原样）
GAME_SAMPLES = [
    "和孙膑对比一下[笑哭]",
    "什么时候新赛季",
    "上官婉儿什么时候加强",
    "什么时候新赛季",
    "王者什么时候更新",
    "靠下个版本打法球吗",
    "共鸣之战什么时候反场",
    "共鸣之战什么时候返场",
    "共鸣什么时候返场",
    "多久返场共鸣之战",
    "现在版本射手太弱了",
    "什么时候加强周瑜",
    "天使之翼什么时候优化[捂脸]",
    "什么时候加强娜可露露[捂脸]",
    "杀生丸到底还要留多久啊？我这个逗啊",
    "司马懿新皮肤什么时候上",
    "你自己看看加强前和加强后的伤害对比呗，加强前的伤害高一些[捂脸][捂脸][捂脸]",
    "共鸣之战什么时候上",
    "杨玉环什么时候出新皮肤",
    "公孙离珍传什么时候上。",
]

# 真客户样本：一个都不能被误杀
CAR_SAMPLES = [
    "这个是什么版本",
    "su7和yu7哪个好",
    "落地多少钱",
    "现在有置换补贴不",
    "首付5万月供多少",
    "什么时候能提车",
    "YU7长续航版本置换全款多少能提走",
    "试驾要预约吗",
    "门店在哪里",
    "这个是什么配置啊",
    "能跑多少公里",
    "现在什么颜色有现车吗",
    "这个车和那个车对比下",
    "YU7什么时候上新款",
    "加强版和普通版区别",
    "su7pro满电真实续航多少",
    "配置和参数能介绍下吗",
    "什么时候能到店",
]


# ============================================================
# 判定侧：领域闸
# ============================================================

def test_游戏黑话全部排除():
    sc = RuleScorer()
    漏网 = [t for t in GAME_SAMPLES if not sc.score(t).excluded]
    assert not 漏网, f"漏网 {len(漏网)} 条：{漏网}"


def test_真客户一个都不误杀():
    sc = RuleScorer()
    误杀 = []
    for t in CAR_SAMPLES:
        r = sc.score(t)
        # 只关心「是不是被**新加的领域闸**排除的」——
        # 原有规则（已是车主/营销模板）排除是历史行为，不算这次的误伤
        if r.excluded and "非汽车领域" in (r.exclude_reason or ""):
            误杀.append((t, r.exclude_reason))
    assert not 误杀, f"误杀 {len(误杀)} 条：{误杀}"


def test_领域闸判据():
    assert is_non_car_content("共鸣之战什么时候返场")
    assert is_non_car_content("现在版本射手太弱了")
    # 有汽车核心词 → 豁免（客户聊车时提一嘴游戏）
    assert not is_non_car_content("su7pro 什么时候加强")
    assert not is_non_car_content("这个版本和上个版本对比")
    # 弱游戏词要 ≥2 个才判
    assert not is_non_car_content("加强")
    assert is_non_car_content("加强 优化 伤害对比")


# ============================================================
# 采集侧：房间主题体检
# ============================================================

def _collector():
    from src.collector.live_collector import LiveCollector
    return LiveCollector(monitor_name="测试门店", anchor_name="测试门店",
                         anchor_id="MS4wLjABAAAAtest")


def test_整房都是游戏内容要判出来():
    c = _collector()
    game = ["共鸣之战什么时候返场", "什么时候新赛季", "上官婉儿什么时候加强",
            "王者什么时候更新", "现在版本射手太弱了", "什么时候加强周瑜",
            "公孙离珍传什么时候上", "杀生丸到底还要留多久啊",
            "司马懿新皮肤什么时候上", "杨玉环什么时候出新皮肤"]
    hit = False
    for t in game:
        if c._check_room_topic(t):
            hit = True
            break
    assert hit, "全是游戏弹幕的房间没被判出来"
    assert c._topic_mismatch is False  # 只判出来，还没触发处置


def test_正常卖车直播间不能被误停():
    c = _collector()
    texts = ["主播好", "哈哈", "来了来了", "这个落地多少钱", "什么时候能提车",
             "SU7续航怎么样", "门店在哪里", "首付多少", "现车有吗",
             "试驾要预约吗", "配置介绍一下", "什么颜色", "优惠多少"]
    for t in texts:
        assert not c._check_room_topic(t), f"被误判成非卖车房间：{t}"
    assert not c._topic_mismatch


def test_一堆无意义寒暄不能被误停():
    """开局全是「哈哈」「主播好」→ 一条汽车词没有，但也没有游戏词 → 不能停"""
    c = _collector()
    for t in ["哈哈", "主播好", "666", "来了", "沙发", "早", "晚安", "牛", "好家伙"]:
        assert not c._check_room_topic(t)
    assert c._topic_car == 0 and c._topic_game == 0
