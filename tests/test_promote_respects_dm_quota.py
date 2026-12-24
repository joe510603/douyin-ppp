"""**插队不能把「注定失败」的线索顶到队首**（2026-12-24）

问题
----
「挑名单」这一步已经会跳过「私信额度用完、注定发不出去」的线索
（``dm_wait_display_ids_today()`` 判据）。

但**插队**这一步（``_promote_hot_leads``）只比较「谁更新」
（``last_hit_at``），**没有同样的判据**。

后果（生产实测 16:52）：

- 队列里 #1835（有作品、能留言，真客户）一直排不上；
- 因为每轮都有 last_hit_at 更晚、但「私信额度已满 → 注定失败」的 Chills
  被插队顶到队首 → 每轮第一个就去开主页搜人 → 又退回队列 →
  **白花 30 秒，还把真正能发的人挤掉了**；
- 日志长相：``⏫ 新进来的线索插到前面：94569315887 Chills``
  每轮都插它，每轮都失败。

⚠ 关键：**两处标准必须一致**
  挑名单时放过它、插队时又顶它上来 → 它白占名额，真能发的人被挤掉。

修法
----
插队时也用同一套判据（今天的 ``dm_wait`` 事实 + 当前额度）。
"""

from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def _worker_src() -> str:
    return (ROOT / "src" / "outreach" / "worker.py").read_text(encoding="utf-8")


def test_插队必须排除私信额度用完的线索():
    """静态护栏：插队里要有「私信额度用完 → 不插队」的判断"""
    src = _worker_src()
    promote = src.split("def _promote_hot_leads")[1].split("def _post_with_human_help")[0]
    assert "dm_wait_today" in promote, (
        "插队没有用 dm_wait 判据 → 注定失败的线索会被顶到队首"
    )
    assert "dm_left <= 0" in promote, (
        "插队没有判断私信额度 → 额度用完时仍会插队"
    )


def test_插队与挑名单用同一套判据():
    """⚠ 两处标准必须一致（挑名单的代码就在同一个文件里）"""
    src = _worker_src()
    promote = src.split("def _promote_hot_leads")[1].split("def _post_with_human_help")[0]
    # 挑名单用的是 dm_wait_display_ids_today()，插队也必须用同一个方法
    assert "dm_wait_display_ids_today" in promote, (
        "插队没用和挑名单同一个数据源 → 两处标准会打架"
    )
    assert "_dm_quota_left" in promote, (
        "插队没用和挑名单同一个额度来源 → 两处标准会打架"
    )


def test_插队跳过的线索必须可见():
    """不能静默跳过 → 要有日志"""
    src = _worker_src()
    promote = src.split("def _promote_hot_leads")[1].split("def _post_with_human_help")[0]
    assert "skipped_no_dm_promote" in promote
    assert "没插队" in promote or "这轮发不出去" in promote, (
        "插队跳过了却不记日志 → 用户看不到为什么这条一直没被处理"
    )


def test_生产样本_能留言的线索不能被注定失败的挤掉(tmp_path):
    """⚠ 核心回归：用生产里真实出现的两个样本验证插队结果"""
    import types

    from src.outreach.worker import OutreachWorker

    st = types.SimpleNamespace()
    # 生产实况（12-24 16:52）：
    #   #1835 867096204 有作品、能留言（last_hit 11-23）
    #   Chills 94569315887 没作品 + 私信额度用完（last_hit 更晚）
    picked = [{
        "display_id": "867096204", "nickname": "索索都给我笨断了",
        "outreach_status": "pending", "last_hit_at": "2026-11-23 19:53:08",
    }]
    fresh = [{
        "display_id": "94569315887", "nickname": "Chills",
        "outreach_status": "pending", "last_hit_at": "2026-12-24 12:00:00",
    }]

    class _FakeStore:
        def pending_leads(self, **kw):
            return fresh

        def dm_wait_display_ids_today(self):
            return {"94569315887"}          # ← 它今天因私信发不出去退回过

        def recent_touch_days(self, did, days):
            return False

    w = OutreachWorker.__new__(OutreachWorker)
    w.st = _FakeStore()
    w.cfg = types.SimpleNamespace(outreach=types.SimpleNamespace(
        intent_levels=[], stores=[], min_score=0.0, sort_by="recent",
        dedupe_days=30, touch_since="2026-12-20", touch_until="2026-12-23 21:57:00",
    ))
    w.log = lambda *a, **k: None
    w._only_set = set()
    w._dm_quota_left = lambda: 0            # ← 私信额度用完

    n = w._promote_hot_leads(picked, 0)
    assert n == 0, "注定失败的线索被插队顶到队首了"
    assert picked[0]["display_id"] == "867096204", (
        f"真正能发的人被挤掉了：现在是 {picked[0]['display_id']}"
    )


def test_额度充足时插队照常工作():
    """反过来：额度够的时候，插队功能不能被改没了"""
    import types

    from src.outreach.worker import OutreachWorker

    picked = [{
        "display_id": "OLD", "nickname": "旧线索",
        "outreach_status": "pending", "last_hit_at": "2026-11-23 19:53:08",
    }]
    fresh = [{
        "display_id": "NEW", "nickname": "新线索",
        "outreach_status": "pending", "last_hit_at": "2026-12-24 12:00:00",
    }]

    class _FakeStore:
        def pending_leads(self, **kw):
            return fresh

        def dm_wait_display_ids_today(self):
            return set()

        def recent_touch_days(self, did, days):
            return False

    w = OutreachWorker.__new__(OutreachWorker)
    w.st = _FakeStore()
    w.cfg = types.SimpleNamespace(outreach=types.SimpleNamespace(
        intent_levels=[], stores=[], min_score=0.0, sort_by="recent",
        dedupe_days=30, touch_since="2026-12-20", touch_until="2026-12-23 21:57:00",
    ))
    w.log = lambda *a, **k: None
    w._only_set = set()
    w._dm_quota_left = lambda: 30           # ← 额度充足

    n = w._promote_hot_leads(picked, 0)
    assert n == 1, "额度充足时插队失效了"
    assert picked[0]["display_id"] == "NEW", "新线索没被插到前面"
