#!/usr/bin/env python3
"""把「本地有电话、飞书表里是空的」补写进飞书（2026-12-13）

为什么需要
----------
电话是最值钱的线索，但销售看的是**飞书表**的「联系方式」列。
写那一列只有触达 worker 顺手做（写失败只记一行日志），
回填脚本（harvest_profile_contacts.py 等）只写本地库 → 飞书端空着。

2026-12-13 实测：22 个电话里有 **2 个**从没进过飞书表（#74 永华 / #403 轮胎小王子），
都是 11-14 回填进去、之后没再被触达碰过的线索 ——
销售从来就看不见这两个电话。

用法
----
    # 干跑（默认）：只看会补哪些
    .venv/bin/python scripts/repair_missing_contacts_to_bitable.py

    # 真补
    .venv/bin/python scripts/repair_missing_contacts_to_bitable.py --force
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def main_async(force: bool) -> int:
    from src.config import get_config
    from src.notify.bitable import get_bitable_writer
    from src.notify.contact_sync import reconcile_contacts
    from src.storage.db_storage import close_database, get_db, init_database

    await init_database()

    cfg = get_config()
    if not cfg.notify.bitable_enabled:
        print("❌ 多维表格没开（notify.bitable_enabled=false），跳过")
        await close_database()
        return 1

    writer = get_bitable_writer(cfg)
    if not getattr(writer, "is_configured", False):
        print("❌ 飞书写入器没配置好，跳过")
        await close_database()
        return 1

    result = await reconcile_contacts(
        db=get_db(), writer=writer, dry_run=not force, log_func=print
    )
    print()
    print(f"本地有电话的线索：{result['checked']} 条")
    print(f"飞书端缺联系方式：{result['missing']} 条")
    if result["items"]:
        print("需要补的：")
        for it in result["items"]:
            mark = "✅ 已补" if it.get("fixed") else ("（干跑）" if not force else "❌ 失败")
            print(f"  #{it['id']} {it['nickname']} → {it['contact_value']}  {mark}"
                  + (f"  {it.get('error','')}" if it.get("error") else ""))
    else:
        print("✅ 飞书端都齐全，不用补")
    if force:
        print(f"✅ 补写完成：成功 {result['fixed']} 条，失败 {result['failed']} 条")
    await close_database()
    return 0 if result["failed"] == 0 else 1


def main() -> int:
    ap = argparse.ArgumentParser(description="补写飞书表缺失的「联系方式」")
    ap.add_argument("--force", action="store_true", help="真的写飞书（默认干跑）")
    args = ap.parse_args()
    return asyncio.run(main_async(args.force))


if __name__ == "__main__":
    raise SystemExit(main())
