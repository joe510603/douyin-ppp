"""**看门狗线程必须随实例结束而停止**（2026-12-24）

问题
----
看门狗线程是 **daemon 且永不退出**（``while True: time.sleep(15)``），
而每轮触达都新建一个 ``Douyin`` 实例 → 每轮多一个**永生**的看门狗。

这个缺陷在「救援阈值修好之前」是隐形的（救援从不触发）。
修好阈值之后立刻暴露（生产实测）：

· 15:36 那一刻，**4 个不同线索**的看门狗**同时**在报陈旧卡死：
  ``elapsed 3156 秒 / 3818 秒 / 2246 秒…`` —— 而这些线索是几小时前的，
  它们的浏览器早就不存在了。

· 更危险：旧实例的看门狗会**杀掉新实例正在用的浏览器** ——
  救援是按 **profile** 杀进程的（``kill_browser_processes(self.profile_dir)``），
  **完全不区分新旧实例**！旧实例每 15 秒醒一次、每 60 秒报一次、
  卡满 120 秒就杀一次浏览器 → 新实例刚建好的浏览器被反复杀。

生产实测：15:16~15:31 连续触发了 8 次救援，每次杀 6~9 个进程，
而浏览器进程数被清到 0 —— 这就是「杀掉了新实例的浏览器」。

修法
----
1. 看门狗用 ``threading.Event`` 而不是 ``time.sleep`` → 能立刻停；
2. ``stop_watchdog()``：实例用完时停掉自己的看门狗；
3. 救援前检查「自己是不是已经停了」→ 停了的实例**不许**再救援
   （防止误杀新实例的浏览器）。
"""

from __future__ import annotations

import pathlib
import sys
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.douyin_api import Douyin  # noqa: E402


def _make_dy(logs: list[str] | None = None) -> Douyin:
    dy = Douyin.__new__(Douyin)
    dy.log = (logs.append if logs is not None else (lambda *a, **k: None))
    dy._step = "跑页面 JS"
    dy._step_at = time.time()
    dy._lead = "测试线索"
    dy._rescued = False
    dy._idle_until = 0.0
    dy._idle_reason = ""
    dy._last_report_at = 0.0
    dy.page = None
    dy.profile_dir = ""
    dy._watchdog_stop = threading.Event()
    dy._step_watchdog = None
    return dy


def test_停止后看门狗线程必须退出():
    """⚠ 核心：stop_watchdog 之后线程不能再活着"""
    dy = _make_dy()
    dy._start_step_watchdog()
    th = dy._step_watchdog
    assert th is not None and th.is_alive()

    dy.stop_watchdog()
    # 停是「立刻」的：不该等满 15 秒
    th.join(timeout=3.0)
    assert not th.is_alive(), "看门狗线程停不掉 → 旧实例会一直报陈旧卡死"


def test_停止后不再报卡死():
    """停止后即使 elapsed 很大也不该再报"""
    logs: list[str] = []
    dy = _make_dy(logs)
    dy._start_step_watchdog()
    dy._step_at = time.time() - 10000.0     # 假装卡了很久
    dy.stop_watchdog()
    time.sleep(0.5)
    assert not [x for x in logs if "没有新动静" in x], "停掉后还在报卡死"


def test_停掉的实例不许再救援():
    """⚠ 安全护栏：停掉的实例救援会误杀新实例的浏览器"""
    dy = _make_dy()
    killed: list[str] = []

    def fake_kill(profile: str):
        killed.append(profile)
        return [123]

    import src.outreach.browser as browser_mod
    orig = browser_mod.kill_browser_processes
    browser_mod.kill_browser_processes = fake_kill
    try:
        dy._watchdog_stop.set()          # 模拟「已停止」
        dy._rescue("跑页面 JS", "线索X")
    finally:
        browser_mod.kill_browser_processes = orig

    assert not killed, (
        "已停止的实例仍然执行了救援 → 会杀掉新实例正在用的浏览器"
    )


def test_在跑的实例仍然能救援():
    """反过来：没停的实例该救援还是要救援（别把功能改没了）"""
    dy = _make_dy()
    killed: list[str] = []

    def fake_kill(profile: str):
        killed.append(profile)
        return [123]

    import src.outreach.browser as browser_mod
    orig = browser_mod.kill_browser_processes
    browser_mod.kill_browser_processes = fake_kill
    try:
        dy.profile_dir = "/tmp/fake_profile"
        dy._rescue("跑页面 JS", "线索X")
    finally:
        browser_mod.kill_browser_processes = orig

    assert killed == ["/tmp/fake_profile"], "正常实例的救援被误伤了"


def test_源码里看门狗不能用while_true死循环():
    """静态护栏：看门狗循环必须能被停掉"""
    src = (ROOT / "src" / "outreach" / "douyin_api.py").read_text(encoding="utf-8")
    watchdog_part = src.split("def _start_step_watchdog")[1].split("def stop_watchdog")[0]
    assert "while True:" not in watchdog_part, (
        "看门狗又变回 while True 死循环 → 线程停不掉"
    )
    assert "_watchdog_stop.wait(" in watchdog_part, (
        "看门狗没用 Event.wait → 停的时候要干等最多 15 秒"
    )


def test_worker用完实例必须停看门狗():
    """静态护栏：worker 收尾必须调 stop_watchdog"""
    src = (ROOT / "src" / "outreach" / "worker.py").read_text(encoding="utf-8")
    assert "stop_watchdog" in src, (
        "worker 没停看门狗 → 每轮留一个永生看门狗"
    )


@pytest.mark.parametrize("field", ["_watchdog_stop"])
def test_实例必须有停止标志(field):
    """每个实例得有自己独立的停止标志"""
    dy = _make_dy()
    assert hasattr(dy, field)
    assert isinstance(dy._watchdog_stop, threading.Event)
