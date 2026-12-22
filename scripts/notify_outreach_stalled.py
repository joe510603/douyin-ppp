#!/usr/bin/env python3
"""发「触达通道卡住了」告警（独立脚本，不依赖主程序）

为什么需要
----------
2026-12-22 实测：12-16 19:55 有一条线索卡在「搜人」那一步（浏览器请求没返回），
而即时触达的消费者是**串行**的 → 这一条挂住，后面 339 条全堵在队列里，
**整整 6 天一条也没发出去**（飞书表里一堆「未触达」）。

而外面完全看不出异常：
  · 服务进程活着、网页能打开
  · 健康检查只看端口 → 端口通着
  · 网页上「即时触达：运行中」→ 看着像好的
  · 队列满了也只是「丢最老的一条」，没人喊

所以独立健康检查（launchd 的另一个 job）要能**自己发现并喊人**：
  · 读 data/.outreach_health（主程序每 5 分钟写一次）
  · 文件太旧 → 主程序里的看门狗自己瞎了
  · 文件里 stalled=true → 触达通道确实卡住了

这个脚本必须能**在主程序没跑的情况下**独立发消息，
所以它不 import 主程序的任何东西，只读 config + 调 webhook。

用法：
    python scripts/notify_outreach_stalled.py                 # 自动读状态文件
    python scripts/notify_outreach_stalled.py 100 3600 "卡在哪"   # 手工指定
"""

from __future__ import annotations

import asyncio
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

HEALTH_FILE = ROOT / "data" / ".outreach_health"


def read_health() -> dict:
    """读主程序写的触达健康状态（读不到就返回空 dict）"""
    try:
        data = json.loads(HEALTH_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def main_async(
    queued: int = 0,
    since_last_seconds: int = 0,
    last_lead: str = "",
    last_error: str = "",
    watchdog_blind: bool = False,
    at_open_id: str = "",
) -> int:
    from src.config import get_config
    from src.notify.feishu import FeishuNotifier

    cfg = get_config()
    n = cfg.notify
    if not (getattr(n, "risk_webhook_enabled", False)
            and (getattr(n, "risk_webhook_url", "") or "").strip()):
        print("❌ 没配告警群 webhook，跳过")
        return 1

    notifier = FeishuNotifier(
        webhook_url=n.risk_webhook_url,
        secret=getattr(n, "risk_webhook_secret", "") or "",
    )
    at = (at_open_id or getattr(n, "risk_at_open_id", "") or "").strip()

    if watchdog_blind:
        lines = [
            "**触达通道的健康状态文件很久没更新了** —— "
            "说明主程序里的看门狗自己不动了。",
            "",
            "这类故障最怕「检查故障的东西自己坏了也不吭声」。",
            "",
            "我正在自动重启服务来恢复，重启后我会再告诉你。",
        ]
        title = "🚨 触达看门狗失联：没人盯着触达通道了"
        note = "看门狗瞎了，请看一下"
    else:
        mins = max(1, int(since_last_seconds // 60))
        lines = [
            f"**触达通道卡住了**：队列里排着 **{queued}** 条线索，"
            f"但**已经 {mins} 分钟一条都没发出去**。",
            "",
            "线索一直在进池子，但**一条留言/私信都没发出去**。",
            "",
            "⚠️ 这类故障是**无声的**：服务活着、网页正常、"
            "「运行中」也照常显示。",
        ]
        if last_lead:
            lines.append("")
            lines.append(f"卡在处理：`{last_lead}`")
        if last_error:
            lines.append("")
            lines.append(f"最后一次错误：`{last_error[:200]}`")
        lines.append("")
        lines.append(
            "我会重启服务来清掉卡住的那条，"
            "并把卡在「搜索中」的线索退回队列（没丢）。"
        )
        title = "🚨 触达通道卡住了：队列有货，一条都没发出去"
        note = "触达停了，请看一下"

    ok, err = await notifier.send_risk_card(
        title=title,
        reason="\n".join(lines),
        steps=(
            "1. 我会自动重启服务（清掉卡住的那条触达）\n"
            "2. 卡在「搜索中/已定位」的线索会自动退回队列，不会丢\n"
            "3. 恢复后我会再告诉你"
        ),
        at_open_id=at,
        at_note=note,
    )
    print(f"{'✅' if ok else '❌'} 触达停滞告警：{err or '已发出'}")
    return 0 if ok else 1


if __name__ == "__main__":
    args = sys.argv[1:]
    queued = 0
    since = 0
    last_lead = ""
    last_error = ""
    blind = False

    if args and args[0] == "--blind":
        blind = True
        args = args[1:]
    elif args:
        h = read_health()
        queued = int(h.get("queued") or 0)
        since = int(h.get("since_last_success_seconds") or 0)
        last_lead = str(h.get("last_lead") or "")
        last_error = str(h.get("last_error") or "")
        if args[0]:
            try:
                queued = int(args[0])
            except ValueError:
                pass
        if len(args) > 1:
            try:
                since = int(args[1])
            except ValueError:
                pass
        if len(args) > 2:
            last_lead = args[2]

    raise SystemExit(
        asyncio.run(main_async(queued, since, last_lead, last_error, blind))
    )
