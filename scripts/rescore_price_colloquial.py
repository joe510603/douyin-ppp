"""按「口语问价」新词表重打分线索（只动真正被这次改动词表影响的那些）

背景（2026-12-22）
------------------
「价格询问」词表原来没有一句口语问价（啥价 / 价格多少 / 价钱呢 / 几个钱），
于是「su7 现车啥价格」只命中「提车交付」→ 判 medium、话术角度选成「提车周期」，
**客户问价格、我们回提车周期**（答非所问）。已给词表补上口语问法。

为什么不用 ``scripts/rescore_leads.py --recompute``
--------------------------------------------------
那个脚本是「按当前规则全量重算」，会把**其它规则口径差异**也一起带进来
（实测 172 条：包含该被排除的自家门店号线索、把已触达线索降级的…），
那些不是这次改动造成的，混在一起写库风险太大。

这个脚本只做一件事：
**同一个证据、同一套规则，只把价格词表换回旧的那套再比一次** ——
两次判据不同的线索，就是这次改动词表真正影响到的，只动它们。

用法::

    .venv/bin/python scripts/rescore_price_colloquial.py --dry-run   # 只看
    .venv/bin/python scripts/rescore_price_colloquial.py --force     # 真写库 + 推飞书
"""

from __future__ import annotations

import argparse
import asyncio
import json
import re
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.intelligence import rule_scorer as rs  # noqa: E402

DEFAULT_DB = ROOT / "data" / "db" / "douyin_ppp.db"

# 改动前的价格词表（2026-12-22 之前）
OLD_PRICE_RE = re.compile(
    r"多少钱|多少米|什么价|落地|全款|裸车|车价|报价|成交价|优惠价|贵不贵|便宜|几折",
    re.IGNORECASE)


def _evidence_items(raw: str) -> list[str]:
    if not raw:
        return []
    raw = raw.strip()
    if raw.startswith("["):
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                return [str(x) for x in items if x]
        except (ValueError, TypeError):
            pass
        return [raw]
    return [raw]


def _best(texts: list[str]):
    """按「每条弹幕单独打分、取最高」的口径（和建线索时一致）"""
    scorer = rs.RuleScorer()
    best = None
    for t in texts:
        r = scorer.score(t)
        if best is None or r.score > best.score:
            best = r
    return best


def _score_with_old_price(texts: list[str]):
    """把价格词表换回旧的，再打一次分"""
    orig = list(rs._COMPILED_CATEGORIES)
    rs._COMPILED_CATEGORIES[:] = [
        (n, w, OLD_PRICE_RE if n == "价格询问" else p) for n, w, p in orig]
    try:
        return _best(texts)
    finally:
        rs._COMPILED_CATEGORIES[:] = orig


def _load(db_path: str) -> list[sqlite3.Row]:
    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, lead_key, display_id, nickname, intent_level, intent_score, "
        "intent_reason, evidence, outreach_status, bitable_record_id FROM leads"
    ).fetchall()
    conn.close()
    return rows


def _changed(rows: list[sqlite3.Row]) -> list[dict]:
    out: list[dict] = []
    for r in rows:
        texts = _evidence_items(r["evidence"] or "")
        if not texts:
            continue
        old = _score_with_old_price(texts)
        new = _best(texts)
        if old is None or new is None:
            continue
        if old.level == new.level and old.score == new.score:
            continue
        out.append({
            "id": r["id"],
            "lead_key": r["lead_key"],
            "display_id": r["display_id"],
            "nickname": r["nickname"],
            "outreach_status": r["outreach_status"],
            "bitable_record_id": r["bitable_record_id"],
            "old_level": r["intent_level"],
            "old_score": r["intent_score"],
            "new_level": new.level,
            "new_score": new.score,
            "reason": new.reason,
            "signals": list(new.signals),
        })
    return out


def _write_db(db_path: str, changed: list[dict]) -> None:
    conn = sqlite3.connect(db_path, timeout=30)
    try:
        for c in changed:
            conn.execute(
                "UPDATE leads SET intent_level = ?, intent_score = ?, intent_reason = ? "
                "WHERE id = ?",
                (c["new_level"], c["new_score"], c["reason"], c["id"]),
            )
        conn.commit()
    finally:
        conn.close()


async def _push_bitable(changed: list[dict]) -> None:
    """把新的意向等级推到飞书表（只推意向等级，不动销售改过的列）"""
    from src.config import get_config
    from src.notify.bitable import get_bitable_writer

    cfg = get_config()
    if not cfg.notify.bitable_enabled:
        print("飞书表没开，跳过推送。")
        return
    writer = get_bitable_writer(cfg)
    if not writer.is_configured:
        print("飞书表没配置好，跳过推送。")
        return
    for c in changed:
        rid = c.get("bitable_record_id") or ""
        if not rid:
            print(f"  #{c['id']} {c['display_id']} 没有 record_id，跳过推送")
            continue
        ok, err = await writer.patch_fields(
            rid, {"意向等级": _label(c["new_level"])})
        print(f"  #{c['id']} {c['display_id']} {c['nickname']} → "
              f"{c['new_level']}　推送{'成功' if ok else '失败：' + str(err)}")


def _label(level: str) -> str:
    return {"high": "高", "medium": "中", "low": "低"}.get(level, "")


def main() -> int:
    ap = argparse.ArgumentParser(description="按口语问价新词表重打分线索")
    ap.add_argument("--db-path", default=str(DEFAULT_DB))
    ap.add_argument("--dry-run", action="store_true", help="只看会改什么，不写库")
    ap.add_argument("--force", action="store_true", help="真写库并推送飞书")
    args = ap.parse_args()

    rows = _load(args.db_path)
    changed = _changed(rows)
    print(f"口语问价新词表影响到的线索：{len(changed)} 条\n")
    for c in changed:
        print(f"  #{c['id']} {c['display_id']:<20}{c['nickname'][:12]:<14}"
              f"[{c['outreach_status']}] {c['old_level']}/{c['old_score']} → "
              f"{c['new_level']}/{c['new_score']}　{c['reason']}")

    if not changed:
        print("没有受影响的线索。")
        return 0
    if args.dry_run or not args.force:
        print("\n（未写库；加 --force 才真的写）")
        return 0

    _write_db(args.db_path, changed)
    print(f"\n已更新本地库 {len(changed)} 条。")
    asyncio.run(_push_bitable(changed))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
