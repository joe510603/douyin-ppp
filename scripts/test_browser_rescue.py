#!/usr/bin/env python3
"""**实测卡死救援到底能不能打断死锁**（2026-12-24）

为什么必须实测
--------------
救援机制（卡死 N 秒 → 杀掉浏览器进程 → 让阻塞的调用抛异常回来）
是整套修复的**最后一环**，但线上那些卡死都在 90 秒内自愈了，
救援阈值没到 → 这条链**从没真跑过**。

这里**人工造一个真卡死**来验证，并且**完全照搬生产的架构**：
· **worker 线程**（这里 = 主线程）被 Playwright 调用卡住
· **救援线程**（另一个线程）只做 ``os.kill`` —— **绝不碰 Playwright**

⚠ 为什么救援线程不能碰 Playwright（这次实测才发现）：
  Playwright **同步 API 不能跨线程调用** —— 换个线程调 ``inner_text``
  直接报 "Cannot switch to a different thread"。
  还好救援机制本来就不需要调 Playwright：它只杀 OS 进程，
  浏览器一死，驱动端会主动把那个阻塞的调用报错掉。

⚠ 用**临时 profile**，绝不碰正在跑的服务那个浏览器。
"""

from __future__ import annotations

import pathlib
import sys
import threading
import time

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from playwright.sync_api import sync_playwright  # noqa: E402

from src.outreach.browser import (  # noqa: E402
    find_browser_processes,
    kill_browser_processes,
)


def main() -> int:
    profile = ROOT / "data" / "outreach_profile_rescue_test"
    profile.mkdir(parents=True, exist_ok=True)

    print("=== 1. 打开一个主线程死循环的页面 ===")
    pw = sync_playwright().start()
    ctx = pw.chromium.launch_persistent_context(
        str(profile), headless=True, args=["--no-sandbox"])
    page = ctx.pages[0] if ctx.pages else ctx.new_page()

    # 用 file:// 造一个「主线程死循环」的页面
    # （set_content 会等 load → 直接自己超时了，测不到我们要的阻塞）
    html = ROOT / "data" / "_rescue_test_hang.html"
    # ⚠ 关键：页面**先渲染出来**，500ms 之后主线程才死循环
    #   （生产就是这个顺序：主页渲染好了 → 之后渲染进程被卡住）
    #   如果一开始就死循环，locator 根本解析不出来 → 超时会立刻兜底，
    #   测不到「元素已就绪、evaluate 卡住」这个真实场景。
    html.write_text(
        "<html><body><h1 id='x'>hello</h1>"
        "<script>setTimeout(function(){while(true){}},500)</script>"
        "</body></html>", encoding="utf-8")
    page.goto(html.resolve().as_uri(), wait_until="commit", timeout=15000)
    time.sleep(1.5)

    pids = find_browser_processes(profile)
    print(f"   浏览器进程: {pids}")
    if not pids:
        print("   ❌ 找不到浏览器进程（救援无从下手）")
        return 1

    # ---- 救援线程：只 os.kill，绝不碰 Playwright ----
    def _rescuer() -> None:
        time.sleep(20)                      # 模拟「卡了 20 秒」
        t0 = time.time()
        killed = kill_browser_processes(profile)
        print(f"   🚑 救援线程：已杀 {len(killed)} 个进程"
              f"（耗时 {time.time() - t0:.1f}s）")

    threading.Thread(target=_rescuer, daemon=True).start()

    print("=== 2. 主线程调 page.evaluate() —— 它没有超时参数 ===")
    # ⚠ 这里**故意**用 evaluate 而不是 locator：
    #   · locator 的超时是真生效的（实测 8.0s 准点抛）→ 测不到救援
    #   · evaluate 没有超时 → 才会真卡死 → 这才是生产的场景
    #     （生产里卡住的就是这一类调用）
    t0 = time.time()
    rc = 0
    try:
        txt = page.evaluate("1+1")
        print(f"   ℹ️ 自己回来了（{time.time() - t0:.1f}s）：{txt!r}")
        print("   → 本次没造出真卡死，跳过救援验证")
    except Exception as e:
        elapsed = time.time() - t0
        name = type(e).__name__
        print(f"   调用在 {elapsed:.1f}s 后抛异常：{name}: {str(e)[:100]}")
        if name == "TargetClosedError":
            print("   ✅ **救援成功**：浏览器被杀 → 那个阻塞的调用抛异常回来了")
            print(f"   （卡了 {elapsed:.1f} 秒；evaluate 没有超时，**只有救援能救它**）")
        elif name == "TimeoutError":
            print("   → 超时兜底了（这次没走到救援）")
        else:
            print(f"   → 意外结果：{name}")
            rc = 1

    try:
        pw.stop()
    except Exception:
        pass
    try:
        html.unlink()
    except Exception:
        pass
    return rc


if __name__ == "__main__":
    raise SystemExit(main())
