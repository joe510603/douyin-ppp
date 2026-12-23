"""批量触达的范围控制 —— 「只发这个日期之后的线索」（2026-12-23）

背景
----
积压 449 条里混着 212 条更老的线索（多为 10 月的），
而用户批的是「**只发近 3 天的**」。没有这个开关，
一开批量就把用户**没批**的那部分也带走了。

口径
----
· 用 ``created_at``（首次抓到的时间），**不用** ``last_hit_at``
  —— last_hit_at 是「最后一次在直播间被看到」，
  一条 10 月的老线索昨天又被提到过 → 用它会把老线索捞回来。
· 指定了抖音号（``only``）时**不生效**
  —— 即时触达走的就是 ``only=[某条]``，
  那条线索可能早于这个日期（昨天被会话故障退回队列、今天才重试），
  被日期卡住就等于「永远发不出去」。
"""

from __future__ import annotations

import pathlib
import sqlite3
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from src.config import get_config  # noqa: E402
from src.outreach.store import OutreachStore  # noqa: E402
from src.outreach.worker import OutreachWorker  # noqa: E402

LEADS_DDL = """
CREATE TABLE leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_key TEXT NOT NULL DEFAULT '',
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
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
)
"""


def _建库(tmp_path) -> str:
    path = tmp_path / "t.db"
    conn = sqlite3.connect(str(path))
    conn.execute(LEADS_DDL)
    conn.commit()
    conn.close()
    return str(path)


def _加线索(db_path: str, display_id: str, created_at: str, last_hit_at: str = "") -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO leads (lead_key, display_id, nickname, intent_level, "
        "intent_score, outreach_status, last_hit_at, created_at, updated_at) "
        "VALUES (?, ?, ?, 'medium', 50, 'pending', ?, ?, ?)",
        [display_id, display_id, f"某人{display_id}", last_hit_at,
         created_at, created_at],
    )
    conn.commit()
    conn.close()


def test_since只取这个日期之后的(tmp_path):
    db = _建库(tmp_path)
    _加线索(db, "old", "2026-10-15 10:00:00", "2026-12-23 09:00:00")
    _加线索(db, "new", "2026-12-22 10:00:00")
    st = OutreachStore(db)
    try:
        got = st.pending_leads(since="2026-12-20")
        ids = [ld["display_id"] for ld in got]
        assert ids == ["new"], f"不该把老线索捞回来：{ids}"
    finally:
        st.close()


def test_since为空时不限(tmp_path):
    db = _建库(tmp_path)
    _加线索(db, "old", "2026-10-15 10:00:00")
    _加线索(db, "new", "2026-12-22 10:00:00")
    st = OutreachStore(db)
    try:
        got = st.pending_leads()
        assert len(got) == 2, got
    finally:
        st.close()


def test_指定抖音号时日期限制不生效(tmp_path):
    """即时触达走的是 only=[某条] → 日期限制不能卡它"""
    cfg = get_config().model_copy(deep=True)
    cfg.outreach.touch_since = "2026-12-20"
    w = OutreachWorker(cfg, _建库(tmp_path), log=lambda m: None)
    try:
        assert w._touch_since() == "2026-12-20", "没指定抖音号时应该用日期限制"
        w._only_set = {"someone"}
        assert w._touch_since() == "", \
            "指定了抖音号时不该套日期限制（否则那条永远发不出去）"
    finally:
        w.st.close()
