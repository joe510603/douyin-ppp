#!/usr/bin/env python3
"""自测三个主动告警能不能真的发出去（2026-12-13）

为什么需要这个脚本
------------------
告警最怕「以为在发，其实没发」——
飞书 webhook 过期、群机器人被删、签名密钥改了，
代码里都是静默成功，日志也只有一行 INFO。

这个脚本**真的往告警群发一张卡片**，让你在手机上确认：
红点、横幅、@ 提醒是不是都正常。

用法
----
    # 测「新电话」卡片
    .venv/bin/python scripts/test_alerts.py phone

    # 测「零线索」卡片
    .venv/bin/python scripts/test_alerts.py zero-leads

    # 测「看门狗自己瞎了」卡片
    .venv/bin/python scripts/test_alerts.py blind

    # 测「数据库写不进去了」卡片
    .venv/bin/python scripts/test_alerts.py db-locked

    # 测「弹幕在收但没进库」卡片
    .venv/bin/python scripts/test_alerts.py ingest

    # 测「批量触达卡住」卡片
    .venv/bin/python scripts/test_alerts.py batch-stalled

    # 全测
    .venv/bin/python scripts/test_alerts.py all
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def _test_phone() -> bool:
    from src.notify.alerts import notify_new_phone

    ok, err = await notify_new_phone(
        phone="13800138000",
        nickname="【测试】这是格式测试，不是真客户",
        display_id="test_alert",
        intent_level="high",
        source="自测脚本",
        comment="这是一张测试卡片，用来确认格式和 @ 提醒都正常",
    )
    print(f"{'✅' if ok else '❌'} 新电话卡片：{err or '已发出'}")
    return ok


async def _test_zero() -> bool:
    from src.notify.alerts import notify_no_leads_today

    ok, err = await notify_no_leads_today(chat_count=123, min_chats=30)
    print(f"{'✅' if ok else '❌'} 零线索卡片：{err or '已发出'}")
    return ok


async def _test_blind() -> bool:
    from src.notify.alerts import notify_watchdog_blind

    ok, err = await notify_watchdog_blind(
        fail_count=3, error="【测试】这是格式测试，不是真的故障"
    )
    print(f"{'✅' if ok else '❌'} 看门狗失效卡片：{err or '已发出'}")
    return ok


async def _test_db_locked() -> bool:
    from src.notify.alerts import notify_db_locked

    ok, err = await notify_db_locked(
        fail_count=8, error="【测试】database is locked，不是真的故障"
    )
    print(f"{'✅' if ok else '❌'} 数据库写不进去卡片：{err or '已发出'}")
    return ok


async def _test_ingest() -> bool:
    from src.notify.alerts import notify_ingest_stalled

    ok, err = await notify_ingest_stalled(
        received=37, minutes=10
    )
    print(f"{'✅' if ok else '❌'} 入库停滞卡片：{err or '已发出'}")
    return ok


async def _test_batch_stalled() -> bool:
    from src.notify.alerts import notify_outreach_batch_stalled

    ok, err = await notify_outreach_batch_stalled(
        stuck_minutes=95,
        current="【测试】dy_test_batch_stalled，不是真的卡住",
    )
    print(f"{'✅' if ok else '❌'} 批量触达卡住卡片：{err or '已发出'}")
    return ok


async def main() -> int:
    which = (sys.argv[1] if len(sys.argv) > 1 else "all").lower()
    results = []
    if which in ("phone", "all"):
        results.append(await _test_phone())
    if which in ("zero-leads", "zero", "all"):
        results.append(await _test_zero())
    if which in ("blind", "watchdog", "all"):
        results.append(await _test_blind())
    if which in ("db-locked", "dblocked", "locked", "all"):
        results.append(await _test_db_locked())
    if which in ("ingest", "stall", "all"):
        results.append(await _test_ingest())
    if which in ("batch-stalled", "batch", "batchstalled", "all"):
        results.append(await _test_batch_stalled())
    if not results:
        print("用法：phone / zero-leads / blind / db-locked / ingest / "
              "batch-stalled / all")
        return 2
    return 0 if all(results) else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
