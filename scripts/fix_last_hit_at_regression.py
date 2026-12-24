#!/usr/bin/env python3
"""修复历史脏数据：``last_hit_at`` 早于 ``created_at`` 的线索

为什么需要（2026-12-24）
------------------------
``last_hit_at`` = 「这个人最后一次在直播间被看到的时间」，
语义上**只该前进、不该后退**。

但 ``db_storage.upsert_lead`` 的合并分支原来是无条件覆盖：

    last_hit_at = COALESCE(NULLIF(?, ''), last_hit_at)

合并一条**老**线索时（12-04 见过的人，12-22 又出现，
新记录带着旧的 last_hit_at），会把库里较新的时间**覆盖成更早的**。

生产实测 **325 条**中招（``last_hit_at`` 早于 ``created_at``）。

后果
----
触达排序是「最近优先」（按 ``last_hit_at`` 倒序）→ 这类线索被压到**队尾**
→ 每轮名额都被前面的占满 → 它们**从来没被处理过**
（实测 6 条有作品、能留言的真客户一直排在 #7~#12，从没轮到）。

修复口径（三级，优先用最准的）
------------------------------
1. **评论表** ``live_comments`` 里这个人的最大 ``create_time``
   —— 这是**最真**的「最后一次出现」（实测 40 条里 12 条能拿到更准的值）；
2. ``last_hit_at`` 与 ``created_at`` 的**较新者**（兜底）；
3. 都不行就跳过。

⚠ 为什么 ``created_at`` 可以当兜底
----------------------------------
``created_at`` 是「这条线索**首次入库**的时间」。
一个人在 12-22 首次被记录，说明他**至少在 12-22 出现过一次**
（不可能在被记录之前就出现了）→ 「最后一次出现的时间」**一定 >= created_at**。
取较新者**只会更接近真相**，不会编造没发生过的事。

⚠ 只改**待触达**的
------------------
已经触达过的（commented/messaged/skipped…）不改 ——
它们已经发出去了，改了也没意义，而且动它会让飞书那边对不上。

用法
----
    .venv/bin/python scripts/fix_last_hit_at_regression.py            # 干跑（只报告）
    .venv/bin/python scripts/fix_last_hit_at_regression.py --force    # 真改
"""

from __future__ import annotations

import pathlib
import sqlite3
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
DB = ROOT / "data" / "db" / "douyin_ppp.db"


def _real_last_hit(conn: sqlite3.Connection, display_id: str) -> str:
    """从评论表算这个人的真实最后出现时间（没有就返回空串）"""
    row = conn.execute(
        "SELECT MAX(create_time) FROM live_comments WHERE user_display_id = ?",
        (display_id,),
    ).fetchone()
    raw = str((row[0] if row else "") or "")
    if not raw:
        return ""
    # '2026-11-26T19:53:18.322050' → '2026-11-26 19:53:18'
    return raw.replace("T", " ")[:19]


def main() -> int:
    force = "--force" in sys.argv
    conn = sqlite3.connect(str(DB), timeout=30)
    conn.row_factory = sqlite3.Row

    total_back = conn.execute(
        "SELECT COUNT(*) FROM leads "
        "WHERE display_id != '' AND created_at != '' AND last_hit_at != '' "
        "AND last_hit_at < created_at"
    ).fetchone()[0]

    rows = conn.execute(
        "SELECT id, display_id, nickname, created_at, last_hit_at, outreach_status "
        "FROM leads "
        "WHERE display_id != '' AND created_at != '' AND last_hit_at != '' "
        "AND last_hit_at < created_at "
        "AND outreach_status = 'pending'"
    ).fetchall()

    print(f"=== last_hit_at 倒退的线索：全库 {total_back} 条，"
          f"其中待触达 {len(rows)} 条 ===")
    if not rows:
        print("✅ 没有需要修的（待触达范围内）")
        return 0

    # 先算好每条该改成什么，再决定要不要写
    plan: list[tuple[int, str, str, str, str]] = []   # id, display_id, old, new, source
    skip: list[tuple[int, str, str, str, str]] = []   # id, display_id, old, why, source
    for r in rows:
        real = _real_last_hit(conn, r["display_id"])
        if real:
            if real > r["last_hit_at"]:
                plan.append((r["id"], r["display_id"], r["last_hit_at"], real, "评论表"))
            else:
                # 评论表的时间**就是**真实值（不比 last_hit_at 晚）→
                # last_hit_at 已经是准的。倒退的是 created_at（那是合并/导入时刻，
                # 不是真实出现时间）→ **不能拿它去改 last_hit_at**，
                # 否则会把真实值改错（比如 #1830 的真值是 12-04，
                # 拿 created_at=12-22 改就成了「他在 12-22 出现过」——编造）。
                skip.append((r["id"], r["display_id"], r["last_hit_at"],
                             f"created_at={r['created_at']}（合并时刻，非真实出现时间）",
                             "评论表"))
            continue
        # 评论表没记录 → 只能兜底
        fallback = max(r["last_hit_at"], r["created_at"])
        plan.append((r["id"], r["display_id"], r["last_hit_at"], fallback, "created_at 兜底"))

    src_count = sum(1 for p in plan if p[4] == "评论表")
    print(f"→ {src_count} 条能从评论表拿到更准的真实时间，"
          f"{len(plan) - src_count} 条用 created_at 兜底，"
          f"{len(skip)} 条**不改**（last_hit_at 已是真值，倒退的是 created_at）\n")

    for pid, did, old, new, src in plan[:20]:
        print(f"  #{pid:<6} {did:<16} {old} → {new}   [{src}]")
    if len(plan) > 20:
        print(f"  ... 还有 {len(plan) - 20} 条")

    if skip:
        print("\n  以下**不改**（last_hit_at 已是真实值，倒退的是 created_at）：")
        for pid, did, old, why, src in skip[:10]:
            print(f"  #{pid:<6} {did:<16} last_hit={old}   {why}")
        if len(skip) > 10:
            print(f"  ... 还有 {len(skip) - 10} 条")

    if not force:
        print("\n（干跑模式，没改任何东西。加 --force 真改）")
        return 0

    conn.executemany(
        "UPDATE leads SET last_hit_at = ? WHERE id = ?",
        [(new, pid) for pid, _did, _old, new, _src in plan],
    )
    conn.commit()

    left = conn.execute(
        "SELECT COUNT(*) FROM leads "
        "WHERE display_id != '' AND created_at != '' AND last_hit_at != '' "
        "AND last_hit_at < created_at AND outreach_status = 'pending'"
    ).fetchone()[0]
    print(f"\n✅ 已修复 {len(plan)} 条，剩余待触达脏数据：{left} 条")
    print("（已触达过的线索保持原样 —— 它们已经发出去了，改了也没意义）")
    print()
    print("📌 剩下这几条**不改**是有意的：")
    print("   它们的 last_hit_at 已经是**真实**的最后出现时间，")
    print("   倒退的是 created_at（那是合并/导入时刻，不是真实出现时间）。")
    print("   拿 created_at 去改 last_hit_at = 把真实值改错 = 编造事实。")
    print()
    print("   排序不受影响：排序键取 MAX(last_hit_at, created_at) ——")
    print("   最坏情况是把线索排得稍靠前（多花一次尝试），")
    print("   而不是沉到队尾（永远不被处理）。这个方向是安全的。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
