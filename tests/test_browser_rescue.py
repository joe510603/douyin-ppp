"""**卡死救援：杀掉卡住的浏览器进程**（2026-12-24）

为什么需要
----------
页面主线程被卡死时，Playwright 的**任何**调用都回不来 ——
连 ``locator.inner_text(timeout=8000)`` 的超时都**不生效**
（实测：卡了 74 秒以上，超时一次都没触发，grep 计数为 0）。

于是整轮批量触达停在那一条上，实测一晚上 3 次。

唯一能真正打断死锁的办法：**杀掉浏览器进程** ——
进程一死，驱动端报 "Target closed"，那个阻塞的调用就抛异常回来了
→ worker 接住 → 这一轮结束 → 下一轮重建浏览器（约 120 秒后）。

⚠ 安全底线：**只杀属于我们这个 profile 的进程**，
  绝不碰用户自己开的浏览器。
"""

from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.browser import (  # noqa: E402
    find_browser_processes,
    kill_browser_processes,
)


def test_不存在的profile找不到任何进程():
    """绝不误杀：路径不存在 → 一个都不该找到"""
    assert find_browser_processes("/tmp/绝对不存在的触达profile_xyz") == []


def test_不存在的profile不会杀任何东西():
    killed = kill_browser_processes("/tmp/绝对不存在的触达profile_xyz")
    assert killed == []


def test_只认自己的profile():
    """⚠ 安全底线：别的 profile（比如用户自己开的浏览器）一个都不能碰"""
    mine = find_browser_processes("/tmp/绝对不存在的触达profile_xyz")
    assert mine == []

    # 顺便确认：当前机器上跑着 Edge 的话，它的 profile 路径跟我们的不一样
    # （这里只验证「不存在的 profile 查不到东西」，不做真实匹配）
    assert isinstance(mine, list)


@pytest.mark.skipif(
    not (ROOT / "data" / "outreach_profile").exists(),
    reason="这台机器上没有触达浏览器 profile",
)
def test_真实profile能找到进程但测试里不杀():
    """有浏览器在跑时能找得到；**但测试绝不真的杀**"""
    pids = find_browser_processes(ROOT / "data" / "outreach_profile")
    assert isinstance(pids, list)
    for pid in pids:
        assert pid > 0
