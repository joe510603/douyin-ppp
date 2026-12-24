"""**看门狗计时与救援阈值**（2026-12-24）

为什么需要
----------
看门狗原本这么写（``douyin_api.py``）::

    elapsed = time.time() - self._step_at
    if elapsed >= 60:
        self.log(f"...已经 {int(elapsed)} 秒没有新动静了")
        self._step_at = time.time() - 45      # ← 这一行是致命的
        if elapsed >= 120 and not self._rescued:
            self._rescue(step, lead)

那个「重置计时」的本意是「别刷屏」，但它把 ``_step_at`` 改成了
「45 秒前」→ **每一轮 elapsed 都被钉回 60 秒** → ``elapsed >= 120``
这个救援阈值**在数学上永远到不了**。

后果：卡死救援机制形同虚设。实测复刻（300 秒真卡死）→ 20 轮
看门狗醒来，一次都没触发救援。

同一处还有第二个缺陷：看门狗分不清
「这一步卡住了」和「主线程在主动等待」（两条之间的间隔 27~150 秒、
等人工验证最多 30 分钟）。等待期间页面本来就没动静 →
被误报成卡死 → 日志刷屏，还差点把正常等待当成卡死去杀浏览器。

修法（两条必须**配对**改，单独改任何一条都会出事）：
1. **不再重置** ``_step_at``（它就是「这一步真正卡住的时间」），
   刷屏频率改用独立的 ``_last_report_at`` 控制；
2. 主动等待期用 ``enter_idle()`` / ``exit_idle()`` 显式豁免。

⚠ 配对的原因：只修 1 不修 2 → 每次私信后等 90~150 秒
（``dm_delay_min``/``dm_delay_max``）都会被当成卡死 →
120 秒就杀掉浏览器 → 批量触达每发一条私信就自杀一次。
"""

from __future__ import annotations

import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.douyin_api import Douyin  # noqa: E402


# ================================================================
# 纯逻辑复刻：把看门狗的计时规则抽出来单测
# ================================================================
def _simulate_watchdog(stuck_for: float, idle_for: float = 0.0,
                       tick: float = 15.0, rescue_at: float = 120.0) -> dict:
    """按看门狗的规则跑一遍，返回 {报告次数, 触发的救援次数, 报告的秒数}

    这段逻辑必须和 ``douyin_api._start_step_watchdog`` 保持一致。
    """
    step_at = 0.0
    last_report_at = -1e9
    idle_until = idle_for if idle_for > 0 else 0.0
    now = 0.0
    reports: list[int] = []
    rescues = 0

    while now < stuck_for:
        now += tick
        if idle_for > 0 and idle_until > now:
            step_at = now
            continue
        elapsed = now - step_at
        if elapsed >= 60:
            if now - last_report_at < 60:
                if elapsed >= rescue_at:
                    rescues += 1
                continue
            reports.append(int(elapsed))
            last_report_at = now
            if elapsed >= rescue_at:
                rescues += 1
    return {"reports": reports, "rescues": rescues}


def test_真卡死120秒后救援必须触发():
    """⚠ 核心回归：卡死 300 秒 → 救援必须触发（旧代码一次都不触发）"""
    r = _simulate_watchdog(stuck_for=300.0)
    assert r["rescues"] >= 1, (
        f"300 秒真卡死都没触发救援 → 救援阈值不可达（旧代码把 elapsed 钉在 60）"
    )


def test_旧实现永远不触发救援_证明这是个真缺陷():
    """把旧代码的「重置计时」照抄一遍，证明它确实触发不了。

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


def test_卡死期间报告会刷屏但有限流():
    """300 秒卡死 → 报 4~5 次（限流生效），不是 20 次"""
    r = _simulate_watchdog(stuck_for=300.0)
    assert 1 <= len(r["reports"]) <= 6, f"报告次数异常：{r['reports']}"
    # 秒数必须**递增**（旧代码会一路显示 60、60、60…）
    assert r["reports"] == sorted(r["reports"])


def test_主动等待期不误报():
    """等待 150 秒（私信后的间隔）→ 一条都不该报"""
    r = _simulate_watchdog(stuck_for=150.0, idle_for=200.0)
    assert r["reports"] == [], f"主动等待期误报了：{r['reports']}"
    assert r["rescues"] == 0, "主动等待期触发了救援 → 会误杀浏览器"


# ================================================================
# 真对象上的行为
# ================================================================
def _make_dy() -> Douyin:
    """造一个不带浏览器的 Douyin（只测计时逻辑，不碰 Playwright）"""
    dy = Douyin.__new__(Douyin)
    dy.log = lambda *a, **k: None
    dy._step = ""
    dy._step_at = time.time()
    dy._lead = ""
    dy._rescued = False
    dy._idle_until = 0.0
    dy._idle_reason = ""
    dy._last_report_at = 0.0
    return dy


def test_enter_idle让看门狗豁免():
    dy = _make_dy()
    dy.enter_idle(150, "私信后等一会儿")
    assert dy._idle_until > time.time()
    dy.exit_idle()
    assert dy._idle_until == 0.0


def test_exit_idle重置计时基准():
    """等完之后不能把等待前残留的时间算成卡死"""
    dy = _make_dy()
    dy._step_at = time.time() - 300.0     # 假装已经卡了很久
    dy.enter_idle(10, "等")
    dy.exit_idle()
    assert dy._step_at > time.time() - 1.0


def test_源码里不能再有把step_at重置成45秒前的写法():
    """静态护栏：防止有人把那个致命的重置改回来。

    判据：看门狗所在的那段代码里，**不允许**出现
    ``_step_at = time.time() - 45`` 这种把计时基准往前挪的写法。
    """
    src = (ROOT / "src" / "outreach" / "douyin_api.py").read_text(encoding="utf-8")
    assert "_step_at = time.time() - 45" not in src, (
        "看门狗的计时基准又被往前挪了 → elapsed 会被钉在 60 → 救援阈值不可达"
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

    所以：上限必须超过阈值（这条守住这个事实），
    而「等待豁免」必须存在（上一条静态护栏守住）。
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
