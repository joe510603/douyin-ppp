"""**批量触达卡住没人知道**（2026-12-23 ~ 12-24）

现场
----
12-23 22:08 批量触达那一轮停在一条线索上（``ms...gudm5Rxy``），
22:08:32 之后 **3.5 小时一条都没发**（直到 12-24 02:03 重启服务才恢复）。

而**两个已有的判据都看不出来**
------------------------------------------------
1. 「距上次**跑完**一条」—— 那一轮压根没跑完，这个值永远是旧的
2. 即时触达的「距上次跑完」—— 被「已有触达任务在跑」**一直刷新**
   （批量占着浏览器时，即时触达每 30 秒试一次、每次都被挡回来，
   代码却把**失败的轮次也记成「跑完了」**）
   → ``since_last_success_seconds=0`` → 看门狗判「没卡住」→ 不告警不重启

批量侧**根本没有停滞检测** → 3.5 小时零告警。

要钉住的
--------
1. 批量那一轮长时间没进展 → 必须判定「卡住」（``_judge_batch_stalled``）
2. 判「卡住」不能被「批量正在有进展」豁免掉（两个判据不许互相掩盖）
3. 批量在**有进展**时 → 即时通道的「排队」是正常的，不算卡死
4. 等人工扫码 → 两个判据都不算卡死
5. 「已有触达任务在跑」**不算跑完** → 不许刷新「距上次跑完」的时间戳
6. 「已有触达任务在跑」归为**会话级**故障 → 走退避，不当单条失败放弃
7. runner 要能报出「这一轮跑到哪了、距上次有进展多久」
8. ⚠ 看门狗里两个判据**必须一起算**（拆开算 → 顺序错一次 NameError
   → 整个看门狗循环静默死掉）
"""

from __future__ import annotations

import asyncio
import pathlib
import sys
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import app as app_mod  # noqa: E402
from src.outreach.instant_trigger import (  # noqa: E402
    InstantTrigger,
    is_contention,
    is_session_level_error,
)
from src.outreach.runner import OutreachRunner  # noqa: E402


# ============================================================
# 1. 批量停滞判据（纯函数）
# ============================================================

def test_批量没在跑就不算卡住():
    """没在跑 → 没有「卡住」这回事"""
    assert app_mod._judge_batch_stalled(False, 99999) is False


def test_批量在跑且刚有进展不算卡住():
    assert app_mod._judge_batch_stalled(True, 5, stall_minutes=30) is False


def test_批量在跑且很久没进展算卡住():
    """22:08 那种：一条线索的请求不返回，整轮停住"""
    assert app_mod._judge_batch_stalled(True, 3 * 3600, stall_minutes=30) is True


def test_批量卡住判定用阈值边界():
    """阈值 = 30 分钟 → 正好 1800 秒算卡住，1799 秒不算"""
    assert app_mod._judge_batch_stalled(True, 1799, stall_minutes=30) is False
    assert app_mod._judge_batch_stalled(True, 1800, stall_minutes=30) is True


def test_批量阈值必须独立于即时通道的阈值():
    """⚠ 2026-12-24 实测修的 bug：
    批量那一轮**跟着**用了即时通道的阈值，
    而即时通道的阈值会被「等人扫码的时长 +5」顶到 35 分钟
    → 每次卡死都白扔 35 分钟（一晚上卡 3 次 = 1.75 小时）。

    实测依据：单条线索处理耗时最大 21.5s，相邻进度间隔最大约 150s
    → 8 分钟有 3 倍余量。"""
    h = app_mod._compute_outreach_health(
        queued=1, since_success=0, in_progress=0, waiting_human=False,
        stall_minutes=35,          # ← 即时通道：被扫码时长顶上去的
        batch_stall_minutes=8,     # ← 批量：自己的阈值
        batch_running=True,
        batch_since_progress=9 * 60,
    )
    assert h["batch_stalled"] is True, "9 分钟没进展 → 批量应该判卡住（阈值 8 分钟）"

    h2 = app_mod._compute_outreach_health(
        queued=1, since_success=0, in_progress=0, waiting_human=False,
        stall_minutes=35,
        batch_stall_minutes=8,
        batch_running=True,
        batch_since_progress=7 * 60,
    )
    assert h2["batch_stalled"] is False, "7 分钟没进展 → 还没到 8 分钟，不该判卡住"


def test_批量阈值不给时退回用即时通道阈值():
    h = app_mod._compute_outreach_health(
        queued=1, since_success=0, in_progress=0, waiting_human=False,
        stall_minutes=30, batch_running=True, batch_since_progress=1800,
    )
    assert h["batch_stalled"] is True


def test_批量卡住时等人工扫码不算卡死():
    """用户在扫码 → 那不是卡死"""
    assert app_mod._judge_batch_stalled(
        True, 99999, waiting_human=True, stall_minutes=30
    ) is False


def test_批量停滞秒数为零不会误报():
    """刚起就查 → 时间戳可能还没落 → 0 不能当成「停滞 0 秒」判卡住"""
    assert app_mod._judge_batch_stalled(True, 0, stall_minutes=30) is False


# ============================================================
# 2. 批量有进展 → 即时通道的「排队」是正常的
# ============================================================

def test_批量在有进展时豁免即时通道的卡住判定():
    """批量正跑着（浏览器被占）→ 即时触达排队是**正常**的，不算卡死"""
    assert app_mod._judge_outreach_stalled(
        queued=2, since_last_success_seconds=99999,
        stall_minutes=30, batch_progressing=True,
    ) is False


def test_批量已经卡住时不再豁免即时通道判定():
    """⚠ 关键：批量自己卡住了 → **不能**拿「批量在跑」来豁免
    （否则批量一卡，两个判据互相豁免 → 谁都不报警）"""
    assert app_mod._judge_outreach_stalled(
        queued=2, since_last_success_seconds=99999,
        stall_minutes=30, batch_progressing=False,
    ) is True


def test_批量没在跑时即时通道照旧判定():
    assert app_mod._judge_outreach_stalled(
        queued=2, since_last_success_seconds=99999, stall_minutes=30,
    ) is True


# ============================================================
# 3. 两个判据必须**一起**算（NameError 护栏）
# ============================================================

def _health(**kw):
    base = dict(
        queued=2,
        since_success=99999,
        in_progress=0,
        waiting_human=False,
        stall_minutes=30,
        batch_running=True,
        batch_since_progress=3 * 3600,
        batch_current="ms_x",
    )
    base.update(kw)
    return app_mod._compute_outreach_health(**base)


def test_健康状态里两个判据同时算出来():
    """⚠ 这条是 NameError 的护栏：
    之前两个判据分两处算，且 ``stalled`` 用了上面还没算的 ``batch_stalled``
    → 顺序一错 → NameError → 整个看门狗循环死掉。"""
    h = _health()
    assert h["batch_stalled"] is True
    assert h["stalled"] is True


def test_批量有进展时只有批量不卡():
    h = _health(batch_since_progress=10)
    assert h["batch_stalled"] is False
    # 批量在跑且有进展 → 即时通道的排队是正常的 → 不算卡死
    assert h["stalled"] is False


def test_健康状态带上了批量进展字段():
    """独立健康检查 job 靠这几个字段决定要不要重启服务"""
    h = _health()
    assert h["batch_running"] is True
    assert h["batch_since_progress_seconds"] == 3 * 3600
    assert h["batch_current"] == "ms_x"


def test_健康状态保留会话级故障字段():
    h = _health(session_error="浏览器起不来", session_blocked_seconds=120)
    assert h["session_error"] == "浏览器起不来"
    assert h["session_blocked_seconds"] == 120


def test_看门狗循环里不再内联算判据():
    """静态护栏：``outreach_stall_watchdog_loop`` 里必须调
    ``_compute_outreach_health``，不许再自己拆开算
    （拆开算就是 NameError 的来源）。"""
    import inspect

    src = inspect.getsource(app_mod.outreach_stall_watchdog_loop)
    assert "_compute_outreach_health(" in src
    assert "_judge_batch_stalled(" not in src
    assert "_judge_outreach_stalled(" not in src


# ============================================================
# 4. runner 要能报出「这一轮跑到哪了」
# ============================================================

def test_runner_progress_snapshot_初始不在跑():
    r = OutreachRunner()
    snap = r.progress_snapshot()
    assert snap["running"] is False
    assert snap["current"] == ""


def test_runner_事件算作有进展():
    r = OutreachRunner()
    r._last_progress_at = time.time() - 120
    r._on_event({"type": "sent", "lead": {"display_id": "a"}})
    assert r.progress_snapshot()["since_progress_seconds"] <= 1


def test_runner_停住时_since_progress_会涨():
    """卡住时这个值必须一直涨 → 看门狗据此判定"""
    r = OutreachRunner()
    r._running = True
    r._last_progress_at = time.time() - 300
    snap = r.progress_snapshot()
    assert snap["running"] is True
    assert snap["since_progress_seconds"] >= 299


def test_runner_progress_snapshot_报出当前在处理哪条():
    r = OutreachRunner()
    r._running = True
    r._progress = {"current": "dy_abc", "index": 3, "total": 10, "done": 2}
    snap = r.progress_snapshot()
    assert snap["current"] == "dy_abc"
    assert snap["index"] == 3
    assert snap["total"] == 10
    assert snap["done"] == 2


def test_runner_新一轮开始时重置进度时间(monkeypatch):
    """不重置的话，新一轮刚起来就会拿上一轮的旧时间戳 → 立刻被判「已卡很久」

    ⚠ 只测「重置」这一个行为：``run()`` 里的风控冷却查询、worker 线程、
    浏览器全都换掉 —— 真跑一轮会拖到 DB、还会真的开浏览器。
    """
    r = OutreachRunner()
    monkeypatch.setattr(r, "risk_cooldown_left", lambda: 0)
    monkeypatch.setattr(r, "verify_cooldown_left", lambda: 0)

    async def _fake_expire():
        return None

    monkeypatch.setattr(r, "_expire_verify_cooldown", _fake_expire)
    monkeypatch.setattr(
        r, "_run_in_thread",
        lambda *a, **k: {"ok": True, "sent": 0, "dry": 0, "failed": 0, "skipped": 0},
    )

    r._last_progress_at = time.time() - 7200
    asyncio.run(r.run(limit=0, dry_run=True))
    # 「重置」这个动作必须发生过 → 时间戳是新的
    assert r._last_progress_at > time.time() - 60


# ============================================================
# 5. 「已有触达任务在跑」不算跑完
# ============================================================

class _FakeScheduler:
    def blockers(self, ignore_auto_mode: bool = False) -> list[str]:
        return []

    def note_round_result(self, result: dict) -> None:
        return None


class _BusyRunner:
    """假装「批量触达正占着浏览器」"""

    def __init__(self):
        self.sent_today = lambda: 0

    async def run(self, limit=None, only=None, dry_run=None):
        return {"ok": False, "error": "已有触达任务在跑",
                "total": 0, "sent": 0, "failed": 0, "skipped": 0}


def _busy_trigger(monkeypatch) -> InstantTrigger:
    it = InstantTrigger()
    monkeypatch.setattr(
        "src.outreach.instant_trigger.get_outreach_runner", lambda: _BusyRunner()
    )
    monkeypatch.setattr(
        "src.outreach.instant_trigger.get_auto_scheduler", lambda: _FakeScheduler()
    )
    monkeypatch.setattr(it, "_gap_left", lambda: 0.0)
    monkeypatch.setattr(it, "_hour_cap_reached", lambda: False)
    # 把配置钉死（别受别的测试改全局单例影响）
    import src.outreach.instant_trigger as it_mod
    from src.config import get_config

    cfg = get_config().model_copy(deep=True)
    cfg.outreach.auto_instant = True
    cfg.outreach.auto_instant_dry_run = False
    cfg.outreach.daily_limit = 0
    cfg.outreach.auto_instant_max_per_hour = 0
    monkeypatch.setattr(it_mod, "get_config", lambda: cfg)
    return it


def test_已有触达任务在跑是排队_不是会话级故障():
    """⚠ 2026-12-24 修正：一度把它归成会话级 → 会触发
    「全通道退避 + 飞书告警 + 健康检查重启服务」
    → **反而把正在跑的批量那一轮杀掉**（自己打自己）。

    它只是排队：批量占着浏览器，两条通道共用一个浏览器而已。"""
    assert is_contention("已有触达任务在跑") is True
    assert is_session_level_error("已有触达任务在跑") is False


def test_排队不算失败_线索不会被丢出即时队列(monkeypatch):
    """⚠ 当成单条级失败 → 重试 3 次 90 秒就放弃
    → 批量跑一轮的那 40 分钟里进来的新线索全被丢出即时队列。"""
    it = _busy_trigger(monkeypatch)
    it._requeue("dy_busy", reason="已有触达任务在跑")
    # 线索还在队列里
    assert it._queue.qsize() >= 1
    # 没有被记成「失败过一次」（否则 3 次就被放弃）
    assert it._retries.get("dy_busy", 0) == 0
    # 没有把整条通道打成会话级故障（那会触发告警 + 重启服务）
    assert it.status()["session_error"] == ""


def test_排队时不会退避整条通道(monkeypatch):
    """会话级退避会把 session_error 写进健康文件 →
    健康检查看到就重启服务 → 正在跑的批量那一轮被杀。"""
    it = _busy_trigger(monkeypatch)
    it._requeue("dy_busy", reason="已有触达任务在跑")
    assert it._session_blocked_until == 0.0
    assert it._session_blocks == 0


def test_已有触达任务在跑不刷新距上次跑完(monkeypatch):
    """⚠ 这条是 12-23 那次「判不出来」的直接原因：
    失败的轮次也被记成「跑完了」→ 时间戳被一直刷新 → 通道卡住也看不出来。"""
    it = _busy_trigger(monkeypatch)
    it._last_success_at = time.time() - 600
    asyncio.run(it._process("dy_busy"))
    # 跑了这一轮之后，「距上次跑完」不该被刷新成 0
    assert it._last_success_at <= time.time() - 600
    assert it.status()["since_last_success_seconds"] >= 600


def test_正常跑完会刷新距上次跑完(monkeypatch):
    """反向护栏：真的跑完一条 → 必须刷新（不然真卡住也报不出来）"""

    class _OkRunner:
        def sent_today(self):
            return 0

        async def run(self, limit=None, only=None, dry_run=None):
            return {"ok": True, "sent": 1, "dry": 0, "failed": 0}

    it = _busy_trigger(monkeypatch)
    monkeypatch.setattr(
        "src.outreach.instant_trigger.get_outreach_runner", lambda: _OkRunner()
    )
    it._last_success_at = time.time() - 600
    asyncio.run(it._process("dy_ok"))
    assert it.status()["since_last_success_seconds"] <= 5
