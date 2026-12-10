#!/usr/bin/env python3
"""清理「抓错直播间」造成的脏线索（2026-12-01）

背景
----
2026-11-30 19:03-20:44，采集器连到了**王者荣耀直播间**
（web_rid=82485729980 → room_id=7713910190495501091，
  页面分区写着「王者荣耀 / 竞技游戏」）。
三个门店账号的采集器同时把 7893 条**游戏弹幕**
当成自家直播间的弹幕收了进来，其中 109 条被判成线索，
**46 条已经对外发了留言/私信**（给游戏玩家发汽车广告）。

根因在采集侧（检测器从主页抓「第一个直播链接」，没校验房间归属），
判定侧也缺一道领域闸。两道闸已于 2026-12-01 补上
（rule_scorer.is_non_car_content + live_collector._check_room_topic）。

这个脚本负责**清掉已经产生���的脏数据**：
  · 找出脏线索 → 置为 skipped，不再进触达队列
  · 标注原因（outreach_note），**不抹掉事实**
  · 已经发出去的（commented/messaged）单独列清单给用户

用法
----
    # 干跑（默认，只报告不改数据）
    .venv/bin/python scripts/cleanup_wrong_room_leads.py

    # 确认后执行
    .venv/bin/python scripts/cleanup_wrong_room_leads.py --force

    # 只清某个房间
    .venv/bin/python scripts/cleanup_wrong_room_leads.py --room-id 7713910190495501091 --force

    # 连弹幕一起删
    .venv/bin/python scripts/cleanup_wrong_room_leads.py --force --drop-comments
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.intelligence.rule_scorer import is_non_car_content  # noqa: E402

DB_PATH = ROOT / "data/db/douyin_ppp.db"

# 2026-11-30 实测到的那个王者荣耀直播间
DEFAULT_ROOM_ID = "7713910190495501091"


def _evidence_texts(row) -> list[str]:
    """把一条线索的 evidence 还原成评论列表"""
    raw = row["evidence"] or ""
    try:
        items = json.loads(raw)
    except Exception:
        items = []
    if not isinstance(items, list):
        items = []
    return [str(x) for x in items]


def find_dirty_leads(conn) -> list[sqlite3.Row]:
    """两条判据任一命中就算脏：
    ① 来自已知污染房间
    ② evidence 里的评论按领域闸判定为「非汽车内容」
    """
    rows = conn.execute(
        "SELECT id, nickname, display_id, room_id, monitor_name, evidence, "
        "       evidence_count, intent_level, intent_score, outreach_status, "
        "       outreach_at, outreach_note, created_at, sec_uid "
        "FROM leads ORDER BY id"
    ).fetchall()

    dirty = []
    for r in rows:
        reasons = []
        if r["room_id"] == DEFAULT_ROOM_ID:
            reasons.append(f"来自污染房间 {DEFAULT_ROOM_ID}")
        texts = _evidence_texts(r)
        if texts and all(is_non_car_content(t) for t in texts):
            reasons.append("评论内容全是非汽车领域（游戏/娱乐）")
        if reasons:
            d = dict(r)
            d["_reasons"] = reasons
            dirty.append(d)
    return dirty


def main() -> int:
    ap = argparse.ArgumentParser(description="清理抓错直播间造成的脏线索")
    ap.add_argument("--room-id", default=DEFAULT_ROOM_ID,
                    help=f"已知污染房间 id（默认 {DEFAULT_ROOM_ID}）")
    ap.add_argument("--force", action="store_true", help="真的改数据（默认只干跑）")
    ap.add_argument("--drop-comments", action="store_true",
                    help="同时删掉该房间的弹幕（默认保留，便于事后审计）")
    args = ap.parse_args()

    if not DB_PATH.exists():
        print(f"❌ 找不到数据库 {DB_PATH}")
        return 1

    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        dirty = find_dirty_leads(conn)

        consumed = [d for d in dirty
                    if d["outreach_status"] in ("commented", "messaged")]
        pending = [d for d in dirty
                   if d["outreach_status"] in ("pending", "new", "", None)]

        print(f"🧹 脏线索合计：{len(dirty)} 条")
        print(f"   ├─ 已经对外发出去的（commented/messaged）：{len(consumed)} 条")
        print(f"   └─ 还没触达的（pending 等）：{len(pending)} 条")
        print()

        if consumed:
            print("⚠️ 已经对外发出去的（不可撤回，只能记录）：")
            for d in consumed:
                print(f"   #{d['id']:5d} {d['outreach_status']:9s} "
                      f"抖音号={d['display_id'] or '-':16s} 昵称={d['nickname'] or '-':16s} "
                      f"发于 {d['outreach_at'] or '-'}")
            print()

        # 弹幕统计
        n_comments = conn.execute(
            "SELECT COUNT(*) FROM live_comments WHERE room_id=?", (args.room_id,)
        ).fetchone()[0]
        print(f"📦 污染房间 {args.room_id} 的弹幕：{n_comments} 条")
        print()

        if not args.force:
            print("ℹ️ 干跑模式，未改任何数据。确认后加 --force 执行。")
            return 0

        # ---- 真的执行 ----
        stamp = "2026-12-01 清理抓错房间"
        # 已对外发出去的（commented/messaged）**保留原状态** ——
        # 那是既成事实，不能因为作废就把历史抹了；只补一条标注。
        # 还没触达的才置 skipped，免得继续排队去骚扰那些人。
        to_skip = [d["id"] for d in dirty
                   if d["outreach_status"] not in ("commented", "messaged")]
        consumed_ids = [d["id"] for d in dirty
                        if d["outreach_status"] in ("commented", "messaged")]
        if to_skip:
            qs = ",".join("?" * len(to_skip))
            conn.execute(
                f"UPDATE leads SET outreach_status='skipped', "
                f"    outreach_note=COALESCE(NULLIF(outreach_note,''), ?), "
                f"    updated_at=datetime('now','localtime') "
                f"WHERE id IN ({qs})",
                [stamp] + to_skip,
            )
        if consumed_ids:
            qs = ",".join("?" * len(consumed_ids))
            conn.execute(
                f"UPDATE leads SET "
                f"    outreach_note=COALESCE(NULLIF(outreach_note,''), ?), "
                f"    updated_at=datetime('now','localtime') "
                f"WHERE id IN ({qs})",
                [stamp] + consumed_ids,
            )
        print(f"✅ 已作废 {len(to_skip)} 条未触达线索（outreach_status=skipped）")
        print(f"ℹ️  {len(consumed_ids)} 条已对外发出的保留原状态，只补了标注（不抹事实）")

        if args.drop_comments:
            cur = conn.execute(
                "DELETE FROM live_comments WHERE room_id=?", (args.room_id,))
            print(f"🗑️ 已删除 {cur.rowcount} 条污染弹幕")

        conn.commit()
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    raise SystemExit(main())
