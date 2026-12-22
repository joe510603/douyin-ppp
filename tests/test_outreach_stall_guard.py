"""触达通道的「防卡死」护栏（2026-12-22 加）

故障
----
12-16 19:55 有一条线索卡在「搜人」那一步（浏览器请求没返回），
而即时触达的消费者是**串行**的（一次一条）→
这一条挂住，后面 339 条全堵在队列里，**整整 6 天一条也没发出去**。

而外面完全看不出异常：
  · 服务进程活着、网页能打开
  · 健康检查只看端口 → 端口通着
  · 网页上「即时触达：运行中」→ 看着像好的

要钉住的
--------
1. **单条卡死不能拖垮整条通道**（硬超时）
2. 「等人工验证」**不算卡死**（那是合法行为，还有人在扫码）
3. 恢复后队列里过期的线索不再即时触达（但**不是丢掉**，还在待触达里）
4. 状态里能看到「距上次**跑完**」—— 只看「距上次开始」看不出卡死
5. 看门狗判据：队列有货 + 很久没跑完 = 卡住；刚启动不算
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import time

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.instant_trigger import InstantTrigger  # noqa: E402


class _FakeScheduler:
    """假调度器：没有任何阻塞条件

    为什么必须换掉全局的：
    ``get_auto_scheduler()`` 是**全局单例**，别的测试会把
    「验证冷却 / 已有任务在跑」这些状态留下来 → 这里的线索就一直被挡着，
    表现为「单独跑通过、全量跑失败」。
    """

    def blockers(self, ignore_auto_mode: bool = False) -> list[str]:
        return []

    def note_round_result(self, result: dict) -> None:
        return None


class _FakeRunner:
    """假 runner：run() 永远不返回（模拟浏览器请求不回来）"""

    def __init__(self, waiting_human: bool = False):
        self.waiting_human = waiting_human
        self.calls: list[str] = []

    async def run(self, limit=None, only=None, dry_run=None):
        self.calls.append(str((only or [""])[0]))
        while True:
            await asyncio.sleep(0.05)


def _trigger(monkeypatch, runner) -> InstantTrigger:
    it = InstantTrigger()
    monkeypatch.setattr(
        "src.outreach.instant_trigger.get_outreach_runner", lambda: runner
    )
    # 换掉全局调度器（它是被别的测试改过的全局单例）
    monkeypatch.setattr(
        "src.outreach.instant_trigger.get_auto_scheduler", lambda: _FakeScheduler()
    )
    # 把超时压到很小，测试才跑得快（生产是 10 分钟起）
    monkeypatch.setattr(it, "_hard_timeout", lambda: 0.6)
    _pin_config(monkeypatch)
    return it


def _pin_config(monkeypatch) -> None:
    """把即时触达的配置**钉死**在这几个测试里

    为什么必须钉：这些是**全局单例配置**，别的测试会改它
    （比如把 auto_instant 关掉、或把「过期时限」设成 0）。
    不钉死就会出现「单独跑通过、全量跑失败」——
    全量跑失败才是真相（测试不能依赖别的测试的副作用）。

    ⚠ 钉的是 **instant_trigger 模块里绑定的那个 get_config**，
      不是 src.config.get_config：
      别的测试 reload 过 src.config 模块 → 两边拿到的是**不同的配置对象**，
      改其中一个另一个根本看不见（实测踩过：单跑通过、全量失败）。
    """
    import src.outreach.instant_trigger as it_mod
    from src.config import get_config

    cfg = get_config().model_copy(deep=True)
    cfg.outreach.auto_instant = True
    cfg.outreach.auto_instant_dry_run = False
    cfg.outreach.auto_instant_max_age_seconds = 3600
    cfg.outreach.auto_instant_gap_seconds = 30
    monkeypatch.setattr(it_mod, "get_config", lambda: cfg)


# ---------------------------------------------------------------- 1. 硬超时

def test_卡死的那条会被放弃(monkeypatch):
    """浏览器请求不返回 → 这条判卡死，不能无限期挂着"""
    runner = _FakeRunner()
    it = _trigger(monkeypatch, runner)

    async def _go():
        with pytest.raises(asyncio.TimeoutError):
            await it._run_guarded("dy_x", False)

    import pytest
    asyncio.run(_go())


def test_卡死一条不会拖垮后面的(monkeypatch):
    """消费者是串行的 —— 一条卡死，后面必须还能接着发

    这是这次故障的核心：一条挂住 → 339 条全堵 → 6 天零触达。
    """
    class _OneHangRunner(_FakeRunner):
        """第一条永远不返回，后面的正常返回"""

        async def run(self, limit=None, only=None, dry_run=None):
            self.calls.append(str((only or [""])[0]))
            if len(self.calls) == 1:
                while True:
                    await asyncio.sleep(0.05)
            return {"ok": True, "sent": 1, "dry": 0, "failed": 0}

    runner = _OneHangRunner()
    it = _trigger(monkeypatch, runner)
    it._hard_timeout = lambda: 0.4
    # 两条之间本来有 30 秒最小间隔（控速），测试里去掉，否则第二条要等 30 秒
    it._gap_left = lambda: 0.0
    it.notify({"display_id": "dy_hang"})
    it.notify({"display_id": "dy_next"})

    async def _go():
        it._task = asyncio.create_task(it.loop())
        await asyncio.sleep(2.0)
        it._task.cancel()
        try:
            await it._task
        except asyncio.CancelledError:
            pass

    asyncio.run(_go())
    assert "dy_next" in runner.calls, f"第一条卡死后，后面的没跟上：{runner.calls}"
    assert it.stats.get("timeout", 0) == 1, f"卡死没被记账：{it.stats}"


def test_等人工验证不算卡死(monkeypatch):
    """撞上抖音的「本人操作验证」时 worker 会等人扫码 —— 那是合法等待

    超时判定必须把它排除掉，否则会把「等人工」误杀，
    用户在扫码、程序却以为卡死了。
    """
    import pytest

    runner = _FakeRunner(waiting_human=True)
    it = _trigger(monkeypatch, runner)
    it._hard_timeout = lambda: 0.4

    async def _go():
        task = asyncio.create_task(it._run_guarded("dy_wait", False))
        await asyncio.sleep(1.2)      # 远超过 0.4 秒的预算
        assert not task.done(), "等人工的时候不该被判成卡死"
        task.cancel()

    asyncio.run(_go())


# ---------------------------------------------------------------- 3. 过期跳过

def test_过期的线索不再即时触达(monkeypatch):
    """恢复后队列里全是几小时前的线索 → 跳过（但不是丢掉）"""
    runner = _FakeRunner()
    it = _trigger(monkeypatch, runner)

    # 伪造一个 3 小时前入队的线索
    it.notify({"display_id": "dy_old"})
    it._enqueued_at["dy_old"] = time.time() - 3 * 3600

    async def _go():
        it._task = asyncio.create_task(it.loop())
        await asyncio.sleep(0.6)
        it._task.cancel()
        try:
            await it._task
        except asyncio.CancelledError:
            pass

    asyncio.run(_go())
    assert it.stats.get("stale", 0) == 1, f"过期线索没被跳过：{it.stats}"
    assert not runner.calls, f"过期线索不该真发：{runner.calls}"


def test_新线索照常发(monkeypatch):
    """新鲜的线索不能被「过期」规则误伤"""

    class _OKRunner(_FakeRunner):
        async def run(self, limit=None, only=None, dry_run=None):
            self.calls.append(str((only or [""])[0]))
            return {"ok": True, "sent": 1, "dry": 0, "failed": 0}

    runner = _OKRunner()
    it = _trigger(monkeypatch, runner)
    it.notify({"display_id": "dy_new"})

    async def _go():
        it._task = asyncio.create_task(it.loop())
        await asyncio.sleep(0.8)
        it._task.cancel()
        try:
            await it._task
        except asyncio.CancelledError:
            pass

    asyncio.run(_go())
    assert "dy_new" in runner.calls, f"新线索没发出去：{runner.calls}"
    assert it.stats.get("stale", 0) == 0


# ---------------------------------------------------------------- 4/5. 状态与判据

def test_状态里有距上次跑完():
    """只显示「距上次开始」看不出卡死 —— 必须能看到「距上次跑完」"""
    it = InstantTrigger()
    st = it.status()
    assert "since_last_success_seconds" in st
    assert "timeout" in st and "stale" in st

    it._last_success_at = time.time() - 3600
    it._last_sent_at = time.time() - 5      # 「开始」很新
    st = it.status()
    assert st["since_last_success_seconds"] >= 3599, st
    assert st["since_last_seconds"] < 30, st


def test_卡住判据():
    """队列有货 + 很久没跑完 = 卡住；刚启动不算；等人工不算"""
    from app import _judge_outreach_stalled

    # 正常情况：很久没跑完 → 卡住
    assert _judge_outreach_stalled(100, 6 * 3600, 0, False, 30) is True
    # 还在正常跑 → 不报
    assert _judge_outreach_stalled(100, 10 * 60, 0, False, 30) is False
    # 队列没货 → 不报
    assert _judge_outreach_stalled(0, 6 * 3600, 0, False, 30) is False
    # 刚启动、从来没跑完过 → 不报
    assert _judge_outreach_stalled(100, 0, 0, False, 30) is False
    # **第一条就卡死**：上次跑完是 0，但「当前这条处理了很久」→ 要报
    assert _judge_outreach_stalled(100, 0, 3600, False, 30) is True
    # 正在等人工扫码 → **不算卡死**（合法等待）
    assert _judge_outreach_stalled(100, 0, 3600, True, 30) is False
    assert _judge_outreach_stalled(100, 6 * 3600, 0, True, 30) is False
