"""**用真实源码验证救援真能触发**（2026-12-24）

为什么需要
----------
单测里的模拟逻辑只能证明「我理解的规则是对的」，
证明不了**源码里的看门狗**真的按这个规则跑。

⚠ 这个区别很要紧：本轮发现的缺陷就是
「源码把 ``_step_at`` 重置成 45 秒前」→ elapsed 被钉在 60 →
``elapsed >= 120`` 永远到不了。如果只写模拟逻辑的单测，
这个缺陷照样能溜过去（模拟逻辑是我照着**我以为的**规则写的）。

所以这里**直接调用源码里的 ``Douyin._check_stall``**（真方法、真代码路径），
只把「现在几点」当成参数传进去 —— 不起线程、不 patch 全局 time，
所以不会污染同进程里的其他测试。
"""

from __future__ import annotations

import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.douyin_api import Douyin  # noqa: E402


def _make_dy(logs: list[str], now: float) -> Douyin:
    """造一个不带浏览器的 Douyin（只测判定逻辑，不碰 Playwright）"""
    dy = Douyin.__new__(Douyin)
    dy.log = logs.append
    dy._step = "跑页面 JS"
    dy._step_at = now
    dy._lead = "测试线索"
    dy._rescued = False
    dy._idle_until = 0.0
    dy._idle_reason = ""
    dy._last_report_at = 0.0
    dy.page = None
    dy.profile_dir = ""
    dy.rescued_calls = []
    # 用真方法替换 _rescue（只记录，不杀进程）。
    # ⚠ 必须像真 _rescue 一样把 ``_rescued`` 置 True ——
    #   真实现里 ``_rescued = True`` 是在 ``_rescue`` 内部做的，
    #   替身不还原的话，「救援只触发一次」这条就测不到真实行为。
    def _fake_rescue(step: str, lead: str) -> None:
        dy._rescued = True
        dy.rescued_calls.append((step, lead))

    dy._rescue = _fake_rescue
    return dy


def _run_watchdog(dy: Douyin, start: float, seconds: float, tick: float = 15.0) -> None:
    """按看门狗的节奏调真方法 ``_check_stall``"""
    now = start
    while now < start + seconds:
        now += tick
        dy._check_stall(now)


def test_真卡死300秒_源码必须触发救援():
    """⚠ 核心回归：卡死 300 秒 → 救援必须触发（旧代码一次都不触发）"""
    logs: list[str] = []
    dy = _make_dy(logs, 1000.0)
    _run_watchdog(dy, 1000.0, 300.0)

    assert dy.rescued_calls, (
        "300 秒真卡死都没触发救援 → 救援阈值不可达"
        "（源码把 elapsed 钉在 60 的老写法又回来了？）"
    )
    assert dy.rescued_calls[0][0] == "跑页面 JS"


def test_老写法永远触发不了_证明这是真缺陷():
    """把旧代码的「重置计时」照抄一遍 → 确实一次都触发不了。

    留着这条是为了让后人明白：**为什么不能**再把 ``_step_at``
    重置成「45 秒前」。
    """
    step_at = 0.0
    now = 0.0
    rescues = 0
    while now < 300.0:
        now += 15.0
        elapsed = now - step_at
        if elapsed >= 60:
            step_at = now - 45.0          # ← 旧代码
            if elapsed >= 120:
                rescues += 1
    assert rescues == 0, "旧实现居然触发了救援？那这个测试的前提就变了"


def test_卡死期间日志有刷屏限流():
    """300 秒卡死 → 报 4~5 次，不是 20 次；且秒数递增"""
    logs: list[str] = []
    dy = _make_dy(logs, 1000.0)
    _run_watchdog(dy, 1000.0, 300.0)

    reports = [x for x in logs if "没有新动静" in x]
    assert 1 <= len(reports) <= 6, f"报告次数异常（限流失效？）：{len(reports)}"
    # 秒数必须**递增**（旧代码会一路显示 60、60、60…）
    secs = [int(x.split("已经")[1].split("秒")[0].strip()) for x in reports]
    assert secs == sorted(secs), f"报告的秒数不是递增的：{secs}"
    assert secs[-1] > 60, f"报告的秒数一直停在 60 → 又被钉住了：{secs}"


def test_主动等待期_源码不误报也不救援():
    """等待 150 秒（私信后的间隔）→ 一条都不该报、一次都不该救援"""
    logs: list[str] = []
    dy = _make_dy(logs, 1000.0)
    dy.enter_idle(150, "私信后等一会儿")
    _run_watchdog(dy, 1000.0, 150.0)

    reports = [x for x in logs if "没有新动静" in x]
    assert not reports, f"主动等待期误报了：{reports}"
    assert not dy.rescued_calls, "主动等待期触发了救援 → 会误杀浏览器"


def test_等待结束后重新计时():
    """等完之后，计时重新开始算（不能一出来就报「已经卡了很久」）"""
    logs: list[str] = []
    dy = _make_dy(logs, 1000.0)
    dy.enter_idle(150, "私信后等一会儿")
    _run_watchdog(dy, 1000.0, 150.0)
    dy.exit_idle()

    logs.clear()
    _run_watchdog(dy, 1150.0, 45.0)   # 等完后再跑 45 秒
    reports = [x for x in logs if "没有新动静" in x]
    assert not reports, f"等待结束后立刻误报（残留时间没清干净）：{reports}"


def test_救援只触发一次():
    """救援一次就够，别反复杀"""
    logs: list[str] = []
    dy = _make_dy(logs, 1000.0)
    _run_watchdog(dy, 1000.0, 600.0)
    assert len(dy.rescued_calls) == 1, f"救援触发了 {len(dy.rescued_calls)} 次"


def test_源码里不能再有把step_at重置成45秒前的写法():
    """静态护栏：防止有人把那个致命的重置改回来。"""
    src = (ROOT / "src" / "outreach" / "douyin_api.py").read_text(encoding="utf-8")
    for bad in ("self._step_at = time.time() - 45",
                "self._step_at = now - 45",
                "self._step_at = time.time() - 45.0"):
        assert bad not in src, (
            f"看门狗的计时基准又被往前挪了（{bad}）→ "
            "elapsed 会被钉在 60 → 救援阈值不可达"
        )


def test_源码里必须保留idle豁免机制():
    """静态护栏：主动等待豁免不能被删掉。

    只修「elapsed 钉死」而不修这个 → 每次私信后等 90~150 秒
    都会被当成卡死 → 120 秒就杀浏览器 → 批量触达每发一条私信自杀一次。
    """
    src = (ROOT / "src" / "outreach" / "douyin_api.py").read_text(encoding="utf-8")
    assert "_idle_until" in src, "主动等待豁免机制被删了 → 正常等待会被当成卡死"
    wsrc = (ROOT / "src" / "outreach" / "worker.py").read_text(encoding="utf-8")
    assert "enter_idle" in wsrc, "worker 等待期没接上豁免 → 正常等待会被当成卡死"


@pytest.mark.parametrize("cfg_key", ["dm_delay_min", "dm_delay_max"])
def test_私信等待时长与救援阈值的关系(cfg_key):
    """私信后的等待（90~150 秒随机）与救援阈值 120 秒的关系。

    ⚠ 这是「两处必须配对修」的根本原因：
      ``dm_delay_max=150 > 120`` → 一次运气不好的私信后等待
      就会跨过救援阈值 → 如果只修「elapsed 钉死」而不修「等待豁免」，
      看门狗会在**正常等待中**判定卡死 → **杀掉浏览器** →
      批量触达每发一条私信就自杀一次。
    """
    import yaml

    cfg = yaml.safe_load((ROOT / "config.yaml").read_text(encoding="utf-8"))
    delay = float(cfg["outreach"][cfg_key])
    assert delay >= 60.0, f"{cfg_key}={delay} 变了 → 配对关系要重新评估"
    if cfg_key == "dm_delay_max":
        assert delay > 120.0, (
            f"dm_delay_max={delay} 已不超过救援阈值 120 秒 → "
            "配对关系变了，但「等待豁免」仍要保留（等人工验证是 30 分钟）"
        )
    else:
        assert delay <= 120.0, (
            f"dm_delay_min={delay} 已超过救援阈值 → "
            "即使只修 elapsed 不修豁免，也会有部分等待被误杀"
        )
