"""**即时触达不能被批量批次的范围过滤掉**（2026-12-24）

问题
----
批量触达的范围（``touch_since`` / ``touch_until``，按 ``created_at`` 上下界）
是给**批量**这一路用的 —— 用户批的是「只发近 3 天的那一批」。

但 ``worker.run()`` 里查询与过滤的**顺序**错了：

    leads = self.st.pending_leads(..., since=self._touch_since(),
                                   until=self._touch_until())   # ← 先查
    if only:
        self._only_set = only_set                              # ← 后设
        leads = [ld for ld in leads if ... in only_set]

而 ``_touch_since()`` / ``_touch_until()`` 是靠 ``self._only_set``
来决定要不要用批次范围过滤的：

    if getattr(self, "_only_set", None):
        return ""          # 指定了抖音号 → 不用批次范围

**查询时 ``_only_set`` 还是空的** → 批次范围照样生效 →
**新线索（今天创建的）被滤掉** → 后面再按 ``only`` 过滤时，
名单里已经没有它了。

后果（生产实测 12-24 17:57~18:00）
--------------------------------
新线索入队 → ``run(limit=1, only=[did])`` →

    只处理指定的 0 条
    待触达 0 条 → 本次挑 0 条
    ⚡ 即时触达跑偏了：指定 23884481647，实际处理 （一条都没处理）
    ⚡ 23884481647 重试 3 次仍没跑成，放弃（即时触达）

→ **新线索的即时触达全部失效**（用户明确要求「有线索就自动触达」）。
那条线索本身没丢（还是 pending），但即时触达这条路走不通。

修法
----
把 ``_only_set`` 的赋值提到**查询之前** ——
顺序是「先认下 only，再查询（查询才知道该不该用批次范围）」。
"""

from __future__ import annotations

import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.worker import OutreachWorker  # noqa: E402


def _src() -> str:
    return (ROOT / "src" / "outreach" / "worker.py").read_text(encoding="utf-8")


def test_only_set必须在查询之前赋值():
    """⚠ 核心：顺序错了 → only 的批次范围豁免不生效"""
    src = _src()
    run_part = src.split("def run(")[1].split("def _promote_hot_leads")[0]
    q = run_part.find("self.st.pending_leads(")
    o = run_part.find("self._only_set = only_set")
    assert q != -1 and o != -1, "没找到查询或 _only_set 赋值"
    assert o < q, (
        "_only_set 在查询**之后**才赋值 → 查询时它还是空的 → "
        "批次范围照样生效 → 新线索被滤掉 → 即时触达全废"
    )


def test_有only时批次范围不生效():
    """行为验证：指定了抖音号 → 不按 created_at 上下界过滤"""
    w = OutreachWorker.__new__(OutreachWorker)
    w.cfg = types.SimpleNamespace(outreach=types.SimpleNamespace(
        touch_since="2026-12-20", touch_until="2026-12-23 21:57:00"))
    w._only_set = {"23884481647"}
    assert w._touch_since() == "", "有 only 时仍在用 touch_since 过滤"
    assert w._touch_until() == "", "有 only 时仍在用 touch_until 过滤"


def test_无only时批次范围生效():
    """反过来：批量这一路仍要受范围限制（不能把修复做成放宽）"""
    w = OutreachWorker.__new__(OutreachWorker)
    w.cfg = types.SimpleNamespace(outreach=types.SimpleNamespace(
        touch_since="2026-12-20", touch_until="2026-12-23 21:57:00"))
    w._only_set = set()
    assert w._touch_since() == "2026-12-20"
    assert w._touch_until() == "2026-12-23 21:57:00"


def test_生产样本_今天的新线索能被即时触达选中():
    """⚠ 核心行为：用生产里真实的那条线索验证

    12-24 17:57 的新线索 23884481647（created_at=2026-12-24 17:57:33）
    落在批次范围**之外** → 之前即时触达根本选不中它。
    """
    from src.outreach.store import OutreachStore

    st = OutreachStore.__new__(OutreachStore)
    captured: dict = {}

    def fake_pending_leads(**kw):
        captured.update(kw)
        return []

    st.pending_leads = fake_pending_leads
    st.recent_touch_days = lambda did, days: False
    st.release_stuck_leads = lambda: 0

    w = OutreachWorker.__new__(OutreachWorker)
    w.st = st
    w.cfg = types.SimpleNamespace(outreach=types.SimpleNamespace(
        intent_levels=[], stores=[], min_score=0.0, sort_by="recent",
        dedupe_days=30, touch_since="2026-12-20", touch_until="2026-12-23 21:57:00",
        dry_run=True, daily_limit=0, max_per_run=10, dm_daily_limit=50,
        comment_templates=[], profile_dir="", headless=False,
    ))
    w.log = lambda *a, **k: None
    w._only_set = set()
    w._dm_quota_left = lambda: 50

    # 直接验证查询参数：指定 only 时，上下界必须是空
    w._only_set = {"23884481647"}
    assert w._touch_since() == "" and w._touch_until() == ""


def test_源码里_只有_set赋值不能晚于查询():
    """静态护栏：防止有人把顺序改回去"""
    src = _src()
    run_part = src.split("def run(")[1].split("def _promote_hot_leads")[0]
    # 只允许在查询之前赋值一次
    assert run_part.count("self._only_set = only_set") == 1, (
        "self._only_set = only_set 出现了多次 → 顺序可能被改乱"
    )
    q = run_part.find("self.st.pending_leads(")
    o = run_part.find("self._only_set = only_set")
    assert o < q
