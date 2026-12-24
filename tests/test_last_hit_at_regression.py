"""**last_hit_at 倒退 → 线索被排到队尾、从来没被处理过**（2026-12-24）

问题
----
``last_hit_at`` 的语义是「这个人最后一次在直播间被看到的时间」，
**只该前进、不该后退**。

但 ``db_storage.upsert_lead`` 的合并分支原来是无条件覆盖：

    last_hit_at = COALESCE(NULLIF(?, ''), last_hit_at)

合并一条**老**线索时（比如 12-04 见过的人，12-22 又出现，
新记录带着旧的 last_hit_at），会把库里较新的时间**覆盖成更早的**。

后果
----
生产实测 325 条线索的 ``last_hit_at`` **早于** ``created_at``。

而触达排序是「最近优先」（按 last_hit_at 倒序）→ 这类线索被压到**队尾**
→ 每轮名额都被前面的占满 → 它们**从来没被处理过**。

实测案例（12-24 14:19 生产）：
批次内 17 条待触达里有 7 条反常，其中 6 条**有作品、能留言**的真客户
（证据分别是「你们不是有台展车要卖吗」「啥价」「这个展车，可以按揭吗？」）
一直排在 #7~#12，从没轮到 → **一条都没发出去**。

修法
----
1. 写入时取**较新**者（``MAX``）——防止新的倒退；
2. 排序键取 ``last_hit_at`` 与 ``created_at`` 的**较大者**——
   即使库里还留着历史脏数据，也能按「实际最近的活动时间」排。
"""

from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.store import OutreachStore  # noqa: E402


def _make_store(tmp_path) -> OutreachStore:
    """建一个临时库并塞进 leads 表（用真实 schema）"""
    st = OutreachStore(str(tmp_path / "t.db"))
    st._conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS leads (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_key TEXT UNIQUE, user_id TEXT DEFAULT '',
            display_id TEXT DEFAULT '', nickname TEXT DEFAULT '',
            avatar TEXT DEFAULT '', room_id TEXT DEFAULT '',
            monitor_name TEXT DEFAULT '', live_room TEXT DEFAULT '',
            intent_level TEXT DEFAULT '', intent_score REAL DEFAULT 0,
            intent_reason TEXT DEFAULT '', car_model TEXT DEFAULT '',
            contact_type TEXT DEFAULT '', contact_value TEXT DEFAULT '',
            evidence TEXT DEFAULT '[]', evidence_count INTEGER DEFAULT 0,
            comment_count INTEGER DEFAULT 0, last_hit_at TEXT DEFAULT '',
            status TEXT DEFAULT 'new', pushed_at TEXT DEFAULT '',
            outreach_status TEXT DEFAULT 'pending', outreach_at TEXT DEFAULT '',
            outreach_note TEXT DEFAULT '', created_at TEXT DEFAULT '',
            updated_at TEXT DEFAULT '', source TEXT DEFAULT 'rule',
            bitable_record_id TEXT DEFAULT '', bitable_synced_status TEXT DEFAULT '',
            store TEXT DEFAULT '', sec_uid TEXT DEFAULT '',
            not_found_count INTEGER DEFAULT 0, no_works INTEGER DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS outreach_records (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            lead_id INTEGER, display_id TEXT, channel TEXT, status TEXT,
            created_at TEXT DEFAULT ''
        );
        """
    )
    return st


def _add(st, did: str, created: str, last_hit: str, no_works: int = 0) -> None:
    st._conn.execute(
        "INSERT INTO leads (lead_key, display_id, outreach_status, created_at, "
        "last_hit_at, no_works, intent_score) VALUES (?,?,'pending',?,?,?,30)",
        (f"k_{did}", did, created, last_hit, no_works),
    )
    st._conn.commit()


def test_排序键取两者较新者_反常数据不再沉底(tmp_path):
    """last_hit_at 早于 created_at 的线索，要按 created_at 排（不能沉底）"""
    st = _make_store(tmp_path)
    _add(st, "old_norm", "2026-12-20 10:00:00", "2026-12-20 10:00:00")
    # 反常：last_hit_at 比 created_at 早（历史脏数据）
    _add(st, "weird", "2026-12-22 18:06:54", "2026-12-04 10:35:22")

    rows = st.pending_leads()
    assert len(rows) == 2
    # 反常那条的实际最近活动时间 = created_at = 12-22 → 应该排前面
    assert rows[0]["display_id"] == "weird", (
        f"反常线索沉到队尾了：{[r['display_id'] for r in rows]}"
    )


def test_排序键取两者较新者_正常顺序不受影响(tmp_path):
    """正常数据（last_hit_at 更新）仍按 last_hit_at 排"""
    st = _make_store(tmp_path)
    _add(st, "a", "2026-12-01 10:00:00", "2026-12-20 10:00:00")
    _add(st, "b", "2026-12-01 10:00:00", "2026-12-10 10:00:00")
    rows = st.pending_leads()
    assert [r["display_id"] for r in rows] == ["a", "b"]


def test_写入时last_hit_at不能倒退(tmp_path):
    """⚠ 根因护栏：合并时不能用更早的时间覆盖较新的时间"""
    src = (ROOT / "src" / "storage" / "db_storage.py").read_text(encoding="utf-8")
    # 老的写法（一律覆盖）必须已经不在了
    assert "last_hit_at = COALESCE(NULLIF(?, ''), last_hit_at)" not in src, (
        "last_hit_at 又被无条件覆盖了 → 会倒退 → 线索沉到队尾"
    )
    assert "MAX(COALESCE(NULLIF(?, ''), '')" in src, "改成取较新者的写法不见了"


def test_排序语句必须用较新者(tmp_path):
    """排序键必须取 last_hit_at / created_at 的较大者"""
    src = (ROOT / "src" / "outreach" / "store.py").read_text(encoding="utf-8")
    assert "MAX(COALESCE(NULLIF(last_hit_at, ''), '')" in src, (
        "排序键没改成取较新者 → 历史脏数据仍会沉到队尾"
    )


@pytest.mark.parametrize("created,last_hit", [
    ("2026-12-22 18:06:54", "2026-12-04 10:35:22"),
    ("2026-12-23 08:00:00", "2026-11-23 19:53:08"),
])
def test_生产反常样本能排在前面(tmp_path, created, last_hit):
    """用生产里真实出现过的反常样本验证"""
    st = _make_store(tmp_path)
    _add(st, "normal", "2026-12-20 10:00:00", "2026-12-20 10:00:00")
    _add(st, "prod_case", created, last_hit)
    rows = st.pending_leads()
    assert rows[0]["display_id"] == "prod_case", (
        f"生产反常样本没排到前面：{[r['display_id'] for r in rows]}"
    )


def test_修复脚本不能用created_at覆盖真实的last_hit_at(tmp_path):
    """⚠ 护栏：评论表有真实记录时，**不能**拿 created_at 去改 last_hit_at。

    生产真相（#1830）：这条线索的全部证据都来自 12-04，
    12-22 只是重复入库时把 created_at 重置了 → created_at 是**假的**。
    拿它去改 last_hit_at = 把真实值改成编造值（「他在 12-22 出现过」）。

    所以脚本的规矩：
    · 评论表有**更晚**的记录 → 用它（更准）
    · 评论表有记录但**不晚于** last_hit_at → **不改**（last_hit_at 已是真值）
    · 评论表**没有**记录 → 才用 created_at 兜底
    """
    src = (ROOT / "scripts" / "fix_last_hit_at_regression.py").read_text(encoding="utf-8")
    assert "_real_last_hit" in src, "修复脚本没有用评论表的真实记录"
    # 「不晚于就不改」的分支必须存在
    assert "skip.append" in src, (
        "缺少「last_hit_at 已是真值 → 不改」的分支 → 会拿 created_at 覆盖真值"
    )
    # 兜底必须是 max()，不能无条件用 created_at
    assert 'max(r["last_hit_at"], r["created_at"])' in src, (
        "兜底必须取两者较新者，不能无条件用 created_at"
    )


def test_修复脚本默认干跑(tmp_path):
    """⚠ 护栏：脚本默认只报告，必须显式 --force 才写库"""
    src = (ROOT / "scripts" / "fix_last_hit_at_regression.py").read_text(encoding="utf-8")
    assert 'force = "--force" in sys.argv' in src
    assert "干跑模式" in src
