"""**批量触达的范围要有上下界**（2026-12-24）

问题
----
用户批的是「**只发近 3 天的那 136 条**」，我们用 ``touch_since`` 卡了下界
（12-20 之后），但**没有上界** → 结果：

· 排序是「最近优先」（``last_hit_at DESC``）
· 新线索持续不断进来
· 每轮挑 30 条，**全是新线索** → **老积压永远排不上**（饥饿）

实测：老积压 37 条，**一小时一条没动**。

修法
----
加 ``touch_until``（只处理这个时间点**之前**创建的线索）→ 批量这一轮
只清「批次开始前就积压的那批」，新线索交给即时触达。

要钉住的
--------
1. ``until`` 能把范围卡死（老积压能被挑到）
2. ``until`` 之外的新线索**不会被**批量挑走
3. 下界和上界可以同时用
4. 指定了抖音号（only）时**两个界都不生效**（即时触达不受影响）
"""

from __future__ import annotations

import pathlib
import sqlite3
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.store import OutreachStore  # noqa: E402


DDL = """
CREATE TABLE leads (
    id INTEGER PRIMARY KEY, lead_key TEXT DEFAULT '', display_id TEXT DEFAULT '', nickname TEXT DEFAULT '',
    sec_uid TEXT DEFAULT '', store TEXT DEFAULT '',
    intent_level TEXT DEFAULT 'medium', intent_score INTEGER DEFAULT 0,
    intent_reason TEXT DEFAULT '', evidence TEXT DEFAULT '[]',
    car_model TEXT DEFAULT '', monitor_name TEXT DEFAULT '',
    outreach_status TEXT DEFAULT 'pending', outreach_note TEXT DEFAULT '',
    outreach_at TEXT DEFAULT '', bitable_record_id TEXT DEFAULT '',
    last_hit_at TEXT DEFAULT '', created_at TEXT DEFAULT '',
    updated_at TEXT DEFAULT '', no_works INTEGER DEFAULT 0,
    not_found_count INTEGER DEFAULT 0, status TEXT DEFAULT 'new',
    contact_type TEXT DEFAULT '', contact_value TEXT DEFAULT '',
    source TEXT DEFAULT '', bitable_synced_status TEXT DEFAULT ''
);
"""


@pytest.fixture()
def store(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.executescript(DDL)
    for i, (did, created) in enumerate((
        ("dy_old", "2026-12-21 10:00:00"),      # 老积压
        ("dy_mid", "2026-12-23 10:00:00"),      # 批次开始前
        ("dy_new", "2026-12-24 10:00:00"),      # 批次开始后（新线索）
    ), start=1):
        conn.execute(
            "INSERT INTO leads (id, display_id, nickname, sec_uid, store,"
            " created_at, last_hit_at) VALUES (?,?,?,?,?,?,?)",
            (i, did, did, "s", "店", created, created))
    conn.commit()
    conn.close()
    st = OutreachStore(str(db))
    yield st
    st.close()


def _ids(rows):
    return {r["display_id"] for r in rows}


def test_上界能卡死范围(store):
    rows = store.pending_leads(
        since="2026-12-20", until="2026-12-23 21:57:00")
    ids = _ids(rows)
    assert "dy_old" in ids and "dy_mid" in ids, "老积压要被能挑到"
    assert "dy_new" not in ids, "上界之外的新线索不该被批量挑走"


def test_只有上界也可以(store):
    rows = store.pending_leads(until="2026-12-23 21:57:00")
    assert "dy_new" not in _ids(rows)


def test_只有下界也可以(store):
    rows = store.pending_leads(since="2026-12-24")
    ids = _ids(rows)
    assert "dy_new" in ids
    assert "dy_old" not in ids and "dy_mid" not in ids


def test_没有界就是全部(store):
    rows = store.pending_leads()
    assert len(rows) == 3


def test_上下界同时用(store):
    rows = store.pending_leads(since="2026-12-22", until="2026-12-23 21:57:00")
    ids = _ids(rows)
    assert ids == {"dy_mid"}


def test_空字符串等于不限(store):
    """⚠ 0/空串是合法取值，别写成 ``or 默认值``"""
    rows = store.pending_leads(since="", until="")
    assert len(rows) == 3


def test_worker_指定抖音号时两个界都不生效():
    """即时触达走 ``only=[某条]`` → 那条可能早于下界
    （昨天退回队列、今天才重试）→ 被日期卡住就等于永远发不出去。"""
    from src.config import get_config
    from src.outreach.worker import OutreachWorker

    cfg = get_config().model_copy(deep=True)
    cfg.outreach.touch_since = "2026-12-20"
    cfg.outreach.touch_until = "2026-12-23 21:57:00"
    w = OutreachWorker(cfg, "data/db/douyin_ppp.db", log=lambda m: None)
    try:
        assert w._touch_since() == "2026-12-20"
        assert w._touch_until() == "2026-12-23 21:57:00"
        # 指定了抖音号 → 两个界都不生效
        w._only_set = {"dy_x"}
        assert w._touch_since() == ""
        assert w._touch_until() == ""
    finally:
        try:
            w.st.close()
        except Exception:
            pass
