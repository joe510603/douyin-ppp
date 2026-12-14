"""联系方式对账：本地有电话、飞书表里却是空的 → 补进去（2026-12-13 加）

为什么需要这个
--------------
电话是**最值钱**的线索：客户主动留了电话，销售能马上打过去。
但电话落在**两个地方**：

  · 本地库 ``leads.contact_value``
  · 飞书表的「联系方式」列 ← **销售只看这里**

飞书那一列空着，销售就**根本不知道这个客户留过电话** ——
线索在库里躺着，电话躺得更深，等于白抓。

以前为什么会漏
--------------
写飞书那一步只有触达 worker 顺手做（fire-and-forget，写失败只记一行日志）；
而**回填脚本**（``scripts/harvest_profile_contacts.py`` 等）
只写本地库，压根不碰飞书。

2026-12-13 实测：22 个电话里有 **2 个**从没进过飞书表（#74 / #403），
都是 11-14 回填进去、之后没再被触达碰过的线索 ——
回填脚本写的电话，销售从来就看不见。

所以这里做**对账**，而不是继续靠「顺手写」：

  · 只补**飞书里是空**的 → 销售手工改过的号码不动（不覆盖人工修正）
  · 幂等 → 飞书里已经有了就不写，重复跑不会刷接口
  · 只读关心的那几条记录 → 不用拉全表（上千条）

判据用 record_id（本地存的飞书记录号），不靠抖音号匹配 ——
抖音号可能为空、也可能被改，record_id 才是同一条记录的可靠标识。
"""

from __future__ import annotations

from typing import Any, Optional

from ..utils.logger import get_logger
from ..storage.db_storage import close_cursor

log = get_logger("contact-sync")

# 一次最多问飞书要多少条记录（lark-cli 的 record-get 一次别给太多）
_BATCH = 50


async def _fetch_local_contacts(db) -> list[dict]:
    """本地所有「有电话、也有飞书记录号」的线索"""
    sql = (
        "SELECT id, nickname, display_id, contact_value, bitable_record_id "
        "FROM leads "
        "WHERE contact_value IS NOT NULL AND TRIM(contact_value) != '' "
        "  AND bitable_record_id IS NOT NULL AND TRIM(bitable_record_id) != '' "
        "ORDER BY id"
    )
    cur = await db._db.execute(sql)
    rows = await cur.fetchall()
    await close_cursor(cur)
    out = []
    for r in rows:
        try:
            out.append({
                "id": r[0],
                "nickname": r[1] or "",
                "display_id": r[2] or "",
                "contact_value": r[3] or "",
                "record_id": r[4] or "",
            })
        except (IndexError, TypeError):
            continue
    return out


async def reconcile_contacts(
    db,
    writer,
    dry_run: bool = False,
    log_func: Optional[Any] = None,
) -> dict:
    """把「本地有电话、飞书表里是空的」补写进去

    Args:
        db: DBStorage（用 ``db._db`` 查）
        writer: 飞书写入器（需要 ``get_records`` / ``patch_fields``）
        dry_run: True = 只查不写

    Returns:
        ``{"checked", "missing", "fixed", "failed", "items"}``
    """
    say = log_func or (lambda m: None)
    result = {"checked": 0, "missing": 0, "fixed": 0, "failed": 0, "items": []}

    local = await _fetch_local_contacts(db)
    result["checked"] = len(local)
    if not local:
        return result

    remote: dict[str, dict] = {}
    ids = [r["record_id"] for r in local]
    for i in range(0, len(ids), _BATCH):
        try:
            got = await writer.get_records(ids[i:i + _BATCH])
        except Exception as e:
            log.error(f"[联系方式对账] 读取飞书记录失败: {e}")
            say(f"[联系方式对账] 读取飞书记录失败: {e}")
            result["failed"] += len(ids[i:i + _BATCH])
            continue
        remote.update(got or {})

    # 飞书里是空的 = 需要补
    todo = []
    for r in local:
        cells = remote.get(r["record_id"]) or {}
        cur_value = str(cells.get("联系方式") or "").strip()
        if cur_value:
            # 飞书里已经有了 → 不动（可能是销售手工改过的，不覆盖）
            continue
        todo.append(r)

    result["missing"] = len(todo)
    if not todo:
        say(f"[联系方式对账] {len(local)} 条电话线索，飞书端都齐全，不用补")
        return result

    for r in todo:
        item = {
            "id": r["id"],
            "nickname": r["nickname"],
            "contact_value": r["contact_value"],
            "record_id": r["record_id"],
        }
        if dry_run:
            result["items"].append(item)
            continue
        try:
            ok, err = await writer.patch_fields(
                r["record_id"], {"联系方式": r["contact_value"]}
            )
        except Exception as e:
            ok, err = False, str(e)
        if ok:
            result["fixed"] += 1
            item["fixed"] = True
        else:
            result["failed"] += 1
            item["fixed"] = False
            item["error"] = err
        result["items"].append(item)

    say(
        f"[联系方式对账] 本地 {len(local)} 条电话线索，飞书端缺 {result['missing']} 条"
        + ("（干跑，没写）" if dry_run else f"，已补 {result['fixed']} 条")
    )
    return result
