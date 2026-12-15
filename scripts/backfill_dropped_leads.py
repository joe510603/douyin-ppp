#!/usr/bin/env python3
"""回捞「被判 0 分丢掉」的真客户（2026-12-15 加）

背景
----
打分器有盲区时，真客户的弹幕被判 0 分 → **根本不会进线索池**，
库里查不到，只能翻原始弹幕才能发现。

2026-12-15 的实例：客户「消防工程安装老张」问「这个白色车是展车吗」，
打分器判 ``无购车相关信号`` → 直接丢掉，当天库里 0 条线索。
补上「展车看车」口径后回放全库，发现**97 条**客户问法被漏掉
（去重 59 人），其中 12-14、12-15 各有一条是当天的。

漏掉 = 静默丢数据，这个脚本就是把漏掉的捞回来。

它做什么
--------
1. 扫 ``live_comments`` 里某个时间窗口的**聊天弹幕**；
2. 用**当前**打分器重新判一遍；
3. 命中、但库里**没有**对应线索的 → 列出来（干跑）或补进线索池（``--force``）。

安全约束（别改）
----------------
- 默认干跑，必须 ``--force`` 才写库
- 自家/主播账号一律跳过（secUid 比对，与实时链路同一套判据）
- **不触发触达**：补进池子等销售判断，不排队即时触达、不发私信、不发留言
- 已经有线索的人跳过（不重复建、不覆盖）
- 补进池子后同步飞书多维表格（销售在飞书里能看到）；同步失败只记日志

用法
----
    # 干跑（默认）：看今天会捞回什么
    .venv/bin/python scripts/backfill_dropped_leads.py --since today

    # 干跑最近 7 天
    .venv/bin/python scripts/backfill_dropped_leads.py --days 7

    # 确认后执行
    .venv/bin/python scripts/backfill_dropped_leads.py --since today --force
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from src.intelligence.lead_service import LeadService  # noqa: E402
from src.intelligence.rule_scorer import RuleScorer  # noqa: E402
from src.models.comment import LiveComment  # noqa: E402

DB_PATH = ROOT / "data/db/douyin_ppp.db"

# 平台占位用户 id（与 lead_service 保持一致）
PLACEHOLDER_USER_IDS = {"111111", "0"}


def _since_expr(since: str, days: int) -> str:
    """算出 SQL 里的起始日期（YYYY-MM-DD）"""
    if since and since != "today":
        return since
    if days and days > 0:
        return (date.today() - timedelta(days=days - 1)).isoformat()
    return date.today().isoformat()


def _row_to_comment(row: sqlite3.Row) -> LiveComment:
    """把 live_comments 一行还原成 LiveComment

    只填打分和建线索用得到的字段；raw_data 之类用不到的不带。
    ⚠ create_time 在库里是 **ISO 字符串**（"2026-12-15T15:48:52.577697"），
      但模型里是 datetime —— 要自己解析，不然 last_hit_at 会变成 1970 年。
    """
    raw_ct = str(row["create_time"] or "").strip()
    try:
        create_time = datetime.fromisoformat(raw_ct)
    except Exception:
        create_time = datetime.now()

    return LiveComment(
        message_type=row["message_type"] or "WebcastChatMessage",
        content=row["content"] or "",
        user_id=row["user_id"] or "",
        user_nickname=row["user_nickname"] or "",
        room_id=row["room_id"] or "",
        anchor_id=row["anchor_id"] or "",
        monitor_name=row["monitor_name"] or "",
        user_display_id=row["user_display_id"] or "",
        user_sec_id=row["user_sec_id"] or "",
        create_time=create_time,
    )


def pick_candidates(
    rows: list[sqlite3.Row],
    scorer: RuleScorer,
    service: LeadService,
    existing_keys: set[str],
) -> list[tuple[sqlite3.Row, object]]:
    """挑出「现在能判成线索、但库里还没有」的弹幕

    拆成纯函数是为了能单测（见 tests/test_backfill_dropped_leads.py）。
    """
    out = []
    seen: set[str] = set()
    for row in rows:
        # 平台占位账号不是真人
        if str(row["user_id"] or "") in PLACEHOLDER_USER_IDS:
            continue
        comment = _row_to_comment(row)
        # 自家/主播账号（secUid 比对，与实时链路同一套判据）
        if service._is_own_account(comment):
            continue
        try:
            result = scorer.score(comment.content, comment.user_nickname, service._self_names)
        except Exception:
            continue
        if not result.is_lead:
            continue
        lead_key = (
            comment.user_display_id
            or comment.user_id
            or f"{comment.room_id}:{comment.user_nickname}"
        )
        if not lead_key or lead_key in existing_keys:
            continue
        # 同一个人在窗口里可能问好几次 —— 只留**最新**那条，
        # 否则会建出重复线索（rows 是按 id DESC 排的，第一条就是最新）。
        if lead_key in seen:
            continue
        seen.add(lead_key)
        out.append((row, result))
    return out


async def _write(candidates, service: LeadService, sync_bitable: bool) -> int:
    """把候选补进线索池（不触发触达）"""
    from src.storage.db_storage import get_db

    db = get_db()
    await db.init_db()
    n = 0
    try:
        for row, result in candidates:
            comment = _row_to_comment(row)
            lead = service.build_lead(comment, result)
            if lead is None:
                continue
            try:
                lead_id = await db.upsert_lead(lead)
            except Exception as e:
                print(f"  ⚠️ 落库失败 {lead.lead_key}: {e}")
                continue
            if not lead_id:
                continue
            # ⚠ 必须回填 lead.id：
            #   sync_leads_to_bitable 回写 record_id 时要求 lead.id 有值，
            #   不回填的话本地 bitable_record_id 永远是空的
            #   → 状态回拉拉不到销售在飞书表里改的字段。
            lead.id = lead_id
            n += 1
            if sync_bitable:
                try:
                    await service._maybe_sync_bitable(db, lead, lead.intent_level)
                except Exception as e:
                    print(f"  ⚠️ 飞书同步失败（不影响落库）: {e}")
    finally:
        try:
            await db.close()
        except Exception:
            pass
    return n


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--since", default="today", help="起始日期 YYYY-MM-DD（today = 今天）")
    ap.add_argument("--days", type=int, default=0, help="回看最近 N 天（--since 之外用）")
    ap.add_argument("--force", action="store_true", help="真的写库（默认只干跑）")
    ap.add_argument("--limit", type=int, default=0, help="最多补多少条（0=不限）")
    ap.add_argument("--no-bitable", action="store_true", help="不同步飞书多维表格")
    args = ap.parse_args()

    if not DB_PATH.exists():
        print(f"❌ 找不到数据库：{DB_PATH}")
        return 1

    since = _since_expr(args.since, args.days)
    print(f"回捞窗口：{since} 起（{'写库' if args.force else '干跑'}）")

    conn = sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row

    # 已有线索的 key（display_id / user_id / room:nickname）
    existing_keys = set()
    for r in conn.execute("SELECT lead_key FROM leads"):
        existing_keys.add(r["lead_key"])
    print(f"线索池现有 {len(existing_keys)} 条")

    rows = conn.execute(
        """
        SELECT id, message_type, content, user_id, user_nickname, user_display_id,
               user_sec_id, room_id, anchor_id, monitor_name, create_time, collected_at
        FROM live_comments
        WHERE message_type = 'WebcastChatMessage'
          AND substr(replace(collected_at, 'T', ' '), 1, 10) >= ?
        ORDER BY id DESC
        """,
        (since,),
    ).fetchall()
    conn.close()
    print(f"窗口内聊天弹幕 {len(rows)} 条")

    scorer = RuleScorer(min_level="low")
    service = LeadService()
    candidates = pick_candidates(rows, scorer, service, existing_keys)
    if args.limit:
        candidates = candidates[: args.limit]

    print(f"\n可回捞 {len(candidates)} 条：")
    for row, result in candidates:
        print(
            f"  [{str(row['collected_at'])[:16]}] {str(row['user_nickname'])[:16]:<18} "
            f"{result.level}/{result.score} {str(result.reason)[:18]:<20} :: "
            f"{str(row['content'])[:44]}"
        )

    if not candidates:
        print("✅ 没有可回捞的")
        return 0

    if not args.force:
        print("\n（干跑，未写库；加 --force 才真的补进线索池）")
        return 0

    n = asyncio.run(_write(candidates, service, sync_bitable=not args.no_bitable))
    print(f"\n✅ 已补进线索池 {n} 条（未触发触达；销售在飞书表里能看到）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
