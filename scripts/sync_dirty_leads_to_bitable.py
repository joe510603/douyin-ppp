#!/usr/bin/env python3
"""把「抓错房间」那批脏线索的**飞书端**状态也改成「已跳过」（2026-12-01）

为什么需要这个
--------------
`cleanup_wrong_room_leads.py` 只改了**本地**（leads.outreach_status），
但销售看的是**飞书表**——那边还写着「待触达」，
销售按飞书表跟进就会去找一批根本不存在的购车客户。

而且更危险：飞书端状态回拉是**双向**的，
本地 skipped、飞书「待触达」一旦被回拉判定为「本地没更新过」，
这 75 条脏线索就会**重新滚回待触达队列**，被触达程序再发一次广告。

所以清理必须**两边一起改**。

用法
----
    # 干跑（默认）
    .venv/bin/python scripts/sync_dirty_leads_to_bitable.py

    # 真同步
    .venv/bin/python scripts/sync_dirty_leads_to_bitable.py --force
"""

from __future__ import annotations

import argparse
import asyncio
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

DB_PATH = ROOT / "data/db/douyin_ppp.db"
POLLUTED_ROOM = "7713910190495501091"   # 2026-11-30 的王者荣耀直播间


async def main_async(force: bool) -> int:
    from src.notify.bitable import get_bitable_writer

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        rows = conn.execute(
            "SELECT id, display_id, nickname, outreach_status, bitable_record_id "
            "FROM leads WHERE room_id=? ORDER BY id", (POLLUTED_ROOM,)
        ).fetchall()
    finally:
        conn.close()

    if not rows:
        print("没有需要同步的脏线索")
        return 0

    # 只有「未触达 → 已跳过」这批需要改飞书；
    # 已经发出去的（已留言/已私信）保持原样，飞书上本来就是对的。
    need = [r for r in rows if r["outreach_status"] == "skipped"]
    print(f"📤 脏线索 {len(rows)} 条，其中「已跳过」需要同步到飞书：{len(need)} 条")

    writer = get_bitable_writer()
    if not getattr(writer, "is_configured", False):
        print("❌ 飞书写入器没配置好，跳过")
        return 1

    try:
        remote = await writer.fetch_status_map()
    except Exception as e:
        print(f"❌ 拉飞书状态失败: {e}")
        return 1
    print(f"   飞书表里共 {len(remote)} 条记录")

    todo = []
    for r in need:
        if not r["bitable_record_id"]:
            continue
        rid = r["bitable_record_id"]
        cur = (remote.get(r["display_id"] or "") or {}).get("触达状态", "")
        if cur and cur != "已跳过":
            todo.append((rid, r["display_id"], cur))

    print(f"   需要改写：{len(todo)} 条")
    for rid, dy, cur in todo[:10]:
        print(f"      {dy}（飞书现在是「{cur}」）")
    if len(todo) > 10:
        print(f"      …… 还有 {len(todo) - 10} 条")

    if not todo:
        print("✅ 飞书端已经是「已跳过」，不用改")
        return 0

    if not force:
        print("ℹ️ 干跑模式，未改飞书。确认后加 --force 执行。")
        return 0

    ok = 0
    fail = 0
    for rid, dy, _cur in todo:
        try:
            good, err = await writer.patch_fields(rid, {"触达状态": "已跳过"})
        except Exception as e:
            good, err = False, str(e)
        if good:
            ok += 1
        else:
            fail += 1
            print(f"   ❌ {dy}: {err}")
    print(f"✅ 飞书同步完成：成功 {ok} 条，失败 {fail} 条")
    return 0 if fail == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="把脏线索的飞书端状态同步成「已跳过」")
    ap.add_argument("--force", action="store_true", help="真的改飞书（默认干跑）")
    args = ap.parse_args()
    return asyncio.run(main_async(args.force))


if __name__ == "__main__":
    raise SystemExit(main())
