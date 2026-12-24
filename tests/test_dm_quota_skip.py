"""**私信额度用完时，别再一轮轮重试注定失败的线索**（2026-12-24）

现场
----
老积压 37 条里有 31 条是「没有公开作品」的人 → 只能走私信。
私信额度（当时 20 条/天）用完后，这些线索每轮都被挑进来：

    开主页 → 搜人 → 翻作品 → 发现「私信额度用完」→ 退回队列 → 下一轮再来一遍

实测 6 小时内产生了 **240 条**这样的 ``dm_wait`` 记录 ——
每一轮都在重做这些注定失败的动作，白花时间**还加重风控**。

而真正该做的事（给有作品的人发留言）被排在后面。

修法
----
在**挑线索**这一步就跳过它们：
· 判据用**今天的事实**（今天已经因「私信发不出去」退回过），
  **不是**历史标记（``no_works`` 可能过时 —— 那个人今天可能发了新作品）
· 只在**批量**这一路生效；即时触达走 ``only=[某条]``，
  不能因为额度用完就当没看见（而且那样会被误判成「跑偏」）

要钉住的
--------
1. 额度用完 + 今天已因此退回过 → 这轮不挑它
2. 额度还有 → 照挑不误
3. 即时触达（only）那一路**不跳**（否则会被误判成跑偏）
4. 跳过的线索**不丢**（还在 pending 里）
"""

from __future__ import annotations

import pathlib
import sqlite3
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.worker import OutreachWorker  # noqa: E402


DDL = """
CREATE TABLE leads (
    id INTEGER PRIMARY KEY,
    lead_key TEXT DEFAULT '',
    display_id TEXT DEFAULT '',
    nickname TEXT DEFAULT '',
    intent_level TEXT DEFAULT 'medium',
    intent_score INTEGER DEFAULT 0,
    intent_reason TEXT DEFAULT '',
    evidence TEXT DEFAULT '[]',
    car_model TEXT DEFAULT '',
    store TEXT DEFAULT '',
    monitor_name TEXT DEFAULT '',
    outreach_status TEXT DEFAULT 'pending',
    outreach_note TEXT DEFAULT '',
    outreach_at TEXT DEFAULT '',
    bitable_record_id TEXT DEFAULT '',
    sec_uid TEXT DEFAULT '',
    last_hit_at TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    no_works INTEGER DEFAULT 0,
    not_found_count INTEGER DEFAULT 0,
    status TEXT DEFAULT 'new',
    contact_type TEXT DEFAULT '',
    contact_value TEXT DEFAULT '',
    source TEXT DEFAULT '',
    bitable_synced_status TEXT DEFAULT ''
);
CREATE TABLE outreach_records (
    id TEXT PRIMARY KEY,
    lead_id INTEGER DEFAULT NULL,
    display_id TEXT DEFAULT '',
    nickname TEXT DEFAULT '',
    message TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    error TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    record_id TEXT DEFAULT '',
    sec_uid TEXT DEFAULT '',
    aweme_id TEXT DEFAULT '',
    aweme_desc TEXT DEFAULT '',
    template_id TEXT DEFAULT '',
    channel TEXT DEFAULT 'comment',
    verified INTEGER DEFAULT 0
);
CREATE TABLE outreach_runs (
    id INTEGER PRIMARY KEY, dry_run INTEGER DEFAULT 0, started_at TEXT DEFAULT '',
    finished_at TEXT DEFAULT '', total INTEGER DEFAULT 0, sent INTEGER DEFAULT 0,
    failed INTEGER DEFAULT 0, skipped INTEGER DEFAULT 0, note TEXT DEFAULT '',
    kind TEXT DEFAULT ''
);
CREATE TABLE outreach_speed (
    k TEXT PRIMARY KEY, v TEXT, n INTEGER DEFAULT 0, at REAL DEFAULT 0
);
"""

def _worker(tmp_path, rows, records, dm_limit=0):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(DDL)
    for r in rows:
        conn.execute(
            "INSERT INTO leads (id, display_id, nickname, sec_uid, store,"
            " intent_level, intent_score, outreach_status, created_at,"
            " last_hit_at) VALUES (?,?,?,?,?,?,?,?,?,?)", r)
    for r in records:
        conn.execute(
            "INSERT INTO outreach_records (id, display_id, channel, status,"
            " error, created_at) VALUES (?,?,?,?,?,?)", r)
    conn.commit()
    conn.close()

    from src.config import get_config

    cfg = get_config().model_copy(deep=True)
    cfg.outreach.dm_daily_limit = dm_limit
    cfg.outreach.dedupe_days = 30
    cfg.outreach.intent_levels = []
    cfg.outreach.stores = []
    cfg.outreach.max_per_run = 10
    w = OutreachWorker(cfg, str(db), log=lambda m: None)

    # ⚠ 千万别让测试真的开浏览器：
    #   · 会跟正在跑的服务抢同一个 profile（profile 锁 → TargetClosedError）
    #   · 而且这个测试只关心「挑名单」这一步
    from contextlib import contextmanager

    @contextmanager
    def _fake_page_ctx(profile_dir, headless, session):
        yield object()

    class _FakeDy:
        def __init__(self, *a, **k):
            self.last_works_fetch = {"status": "empty"}

        def set_control_account(self, sec_uid):
            pass

        def cookies_ok(self):
            return True

    w._page_ctx = _fake_page_ctx
    import src.outreach.worker as worker_mod

    worker_mod.Douyin = lambda *a, **k: _FakeDy()
    return w


def _pick(w, limit=10):
    """跑一遍「挑名单」这一步（不真的发消息）"""
    return w.run(limit=limit, dry_run=True)


def test_额度用完时跳过今天已经因此退回过的线索(tmp_path):
    """核心：这些线索这轮根本没法触达 → 别再挑进来白跑"""
    rows = [
        (1, "dy_waited", "等额度的", "s1", "店", "high", 90, "pending",
         "2026-12-21 10:00:00", "2026-12-21 10:00:00"),
        (2, "dy_fresh", "能留言的", "s2", "店", "high", 90, "pending",
         "2026-12-21 10:00:00", "2026-12-21 10:00:00"),
    ]
    records = [
        ("r1", "dy_waited", "dm", "dm_wait", "私信额度已用完",
         "2026-12-24 09:00:00"),
    ]
    w = _worker(tmp_path, rows, records, dm_limit=0)
    res = _pick(w)
    touched = res.get("touched") or []
    assert "dy_waited" not in touched, "额度用完 + 今天已退回过 → 这轮不该挑它"
    assert "dy_fresh" in touched, "别的线索照常处理"


def test_额度还有时照挑不误(tmp_path):
    rows = [
        (1, "dy_waited", "等额度的", "s1", "店", "high", 90, "pending",
         "2026-12-21 10:00:00", "2026-12-21 10:00:00"),
    ]
    records = [
        ("r1", "dy_waited", "dm", "dm_wait", "私信额度已用完",
         "2026-12-24 09:00:00"),
    ]
    w = _worker(tmp_path, rows, records, dm_limit=50)   # 额度还有 50
    res = _pick(w)
    assert "dy_waited" in (res.get("touched") or [])


def test_额度用完但今天没退回过就照挑(tmp_path):
    """只有**今天**因为额度退回过的才跳；昨天的记录不算（额度早重置了）"""
    rows = [
        (1, "dy_old", "昨天退过的", "s1", "店", "high", 90, "pending",
         "2026-12-21 10:00:00", "2026-12-21 10:00:00"),
    ]
    records = [
        ("r1", "dy_old", "dm", "dm_wait", "私信额度已用完",
         "2026-12-20 09:00:00"),
    ]
    w = _worker(tmp_path, rows, records, dm_limit=0)
    res = _pick(w)
    assert "dy_old" in (res.get("touched") or [])


def test_即时触达那一路不跳(tmp_path):
    """⚠ only=[某条] 是「当下要处理的那个人」——
    跳了他会被即时触达误判成「跑偏」（touched 里没有他）。"""
    rows = [
        (1, "dy_waited", "等额度的", "s1", "店", "high", 90, "pending",
         "2026-12-21 10:00:00", "2026-12-21 10:00:00"),
    ]
    records = [
        ("r1", "dy_waited", "dm", "dm_wait", "私信额度已用完",
         "2026-12-24 09:00:00"),
    ]
    w = _worker(tmp_path, rows, records, dm_limit=0)
    res = w.run(limit=1, only=["dy_waited"], dry_run=True)
    # 至少不能因为「额度用完」就把它静默丢掉（touched 里没有 = 被跳了）
    assert res.get("total") == 1, \
        f"only 这一路不该被「额度用完」过滤掉：{res}"
