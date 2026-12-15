"""回捞脚本的候选挑选逻辑（2026-12-15）

回捞脚本干的事：把「现在能判成线索、但库里没有」的弹幕捞回线索池。
挑错就是两种事故：
  · 漏挑 → 真客户继续被丢掉（静默丢数据）
  · 误挑 → 门店口播/旧线索被当成新线索塞进池子（污染）

所以这里把筛选的每一条判据都钉住。
"""

from __future__ import annotations

import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "scripts"))

from backfill_dropped_leads import pick_candidates  # noqa: E402

from src.intelligence.lead_service import LeadService  # noqa: E402
from src.intelligence.rule_scorer import RuleScorer  # noqa: E402


def _row(
    content: str,
    *,
    display_id: str = "dy_test_001",
    sec_id: str = "MS4wLjABAAAAtest",
    anchor_id: str = "MS4wLjABAAAAanchor",
    nickname: str = "客户",
    collected_at: str = "2026-12-15T15:01:00.000000",
    user_id: str = "u_test_001",
) -> dict:
    """造一行 live_comments（字段名跟 DB 列名一致）"""
    return {
        "id": 1,
        "message_type": "WebcastChatMessage",
        "content": content,
        "user_id": user_id,
        "user_nickname": nickname,
        "user_display_id": display_id,
        "user_sec_id": sec_id,
        "room_id": "7719407849457060650",
        "anchor_id": anchor_id,
        "monitor_name": "小米汽车｜德阳万达体验店",
        "create_time": collected_at,
        "collected_at": collected_at,
    }


def _service() -> LeadService:
    svc = LeadService()
    # 自家账号集合置空，测试里按需自己塞
    svc._own_sec_ids = set()
    return svc


def _pick(rows, existing=()):
    return pick_candidates(rows, RuleScorer(min_level="low"), _service(), set(existing))


def test_dropped_customer_is_picked_up():
    """12-15 实测被丢掉的那条客户问法，必须能被捞回来"""
    cands = _pick([_row("这个白色车是展车吗")])
    assert len(cands) == 1, f"没捞到：{cands}"
    result = cands[0][1]
    assert result.is_lead
    assert "展车看车" in result.signals, f"信号不对：{result.signals}"


def test_own_account_is_not_picked():
    """自家/主播账号的弹幕不能被当成客户捞回来"""
    # 发送者 secUid == 主播 secUid → 主播自己发的
    cands = _pick([_row("落地多少钱", sec_id="MS4wLjABAAAAanchor", anchor_id="MS4wLjABAAAAanchor")])
    assert not cands, f"自家账号被捞进来了：{cands}"


def test_existing_lead_is_not_picked_again():
    """已经有线索的人不重复建"""
    cands = _pick([_row("这个白色车是展车吗")], existing=["dy_test_001"])
    assert not cands, f"重复建线索了：{cands}"


def test_same_person_only_kept_once():
    """同一个人问好几次 → 只留一条（最新的）"""
    rows = [
        _row("这个白色车是展车吗", collected_at="2026-12-15T16:00:00.000000"),
        _row("这个白色车是展车吗", collected_at="2026-12-15T15:01:00.000000"),
    ]
    cands = _pick(rows)
    assert len(cands) == 1, f"同一个人建了多条：{cands}"
    # rows 是 id DESC 排的，第一条最新 → 保留的应该是最新的那条
    assert cands[0][0]["collected_at"].startswith("2026-12-15T16:00")


def test_non_lead_text_is_not_picked():
    """无关闲聊不进回捞"""
    cands = _pick([_row("主播讲得真好"), _row("哈哈哈")])
    assert not cands, f"无关内容被捞进来了：{cands}"


def test_store_pitch_is_not_picked():
    """门店口播不进回捞（否则就是给同行发广告）"""
    cands = _pick([_row("点击右下角小卡片领取最新报价单分期表、门店补贴、展车现车资源")])
    assert not cands, f"门店口播被捞进来了：{cands}"
