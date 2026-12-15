#!/usr/bin/env python3
"""发「服务没在跑」告警（独立脚本，不依赖主程序）

为什么需要
----------
2026-12-14 23:06 主程序优雅关闭 → 守护脚本也没了 →
**12-15 整整一天服务都没跑**，弹幕一条没采，用户是「今天怎么没数据」
才发现的 —— 全程没有任何提示。

守护链路（launchd → 守护脚本 → 主程序）能防「主程序挂了」，
但防不住「守护脚本自己被干掉」—— 它 trap 里收到 TERM 会 exit 0，
而 launchd 的 KeepAlive 只在**非零退出**时才重启。

所以再加一层**独立的健康检查**（launchd 的另一个 job，每 10 分钟一次）：
  · 9527 端口没在监听 → 把主 job kickstart 拉起来
  · 同时发一张飞书红卡告诉用户「服务停了、我正在拉起来」

这个脚本必须能**在主程序没跑的情况下**独立发消息，
所以它不 import 主程序的任何东西，只读 config + 调 webhook。
"""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def main_async(duration_minutes: int = 0, at_open_id: str = "") -> int:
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

    lines = [
        "**服务没在跑** —— 弹幕采集已经停了。",
        "",
        "网页打不开、弹幕一条都收不到、也不会有线索。",
    ]
    if duration_minutes:
        lines.append("")
        lines.append(f"（已经停了大约 **{duration_minutes} 分钟**）")
    lines.append("")
    lines.append("我正在尝试自动拉起来，拉起来后会再告诉你。")

    ok, err = await notifier.send_risk_card(
        title="🚨 服务没在跑：弹幕采集已停",
        reason="\n".join(lines),
        steps=(
            "1. 我会自动重启服务（守护链路）\n"
            "2. 如果重启后还是不行，我会在日志里查原因\n"
            "3. 恢复后我会发绿色卡片告诉你"
        ),
        at_open_id=at,
        at_note="服务停了，请看一下",
    )
    print(f"{'✅' if ok else '❌'} 服务停止告警：{err or '已发出'}")
    return 0 if ok else 1


if __name__ == "__main__":
    mins = 0
    if len(sys.argv) > 1:
        try:
            mins = int(sys.argv[1])
        except ValueError:
            mins = 0
    raise SystemExit(asyncio.run(main_async(mins)))
