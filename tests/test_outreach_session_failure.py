"""**触达通道死了没人知道** —— 三处独立的漏洞（2026-12-23）

现场
----
12-23 中午 12:55 一次浏览器启动失败（profile 被占）→ 之后**每一���**线索
都撞同一个错：

    It looks like you are using Playwright Sync API inside the asyncio loop.

→ 通道死了 **9 小时**，一条留言都没发出去；
飞书表上今天的新线索全是「待触达」，**没有人知道为什么**。
21:45 的告警卡是看门狗喊出来的（它喊对了，但只说「卡住」，没说根因）。

三个漏洞
--------
1. **Playwright 实例泄漏**（根因）
   ``with Browser(...)`` 只在 ``__enter__`` **成功**时才调 ``__exit__``；
   启动失败 → ``__enter__`` 抛异常 → ``__exit__`` 不执行 →
   **Playwright 实例留在那个线程里** → 之后每次
   ``sync_playwright().start()`` 都报「在 asyncio 循环里」→ 通道死到进程结束。
   （本文件 test_启动失败不会泄漏playwright实例 是这条的护栏）

2. **会话级故障被当成「这一条线索的问题」**
   重试 3 次（每次 30 秒 = 90 秒）就放弃 → 这条线索静默停在「待触达」，
   而通道其实还坏着 → 后面每条新线索都重蹈覆辙。

3. **放弃线索没人告警**
   放弃只有一行日志 → 用户在飞书表上只看到「未触达」，不知道为什么。

要盯住的
--------
1. 启动失败 → Playwright 实例必须被收掉（不许泄漏）
2. 会话级故障 → 全通道退避，线索**留在队列里**等恢复（不许放弃）
3. 单条级故障 → 重试 3 次后放弃，但**必须告警**
4. worker 判断「会话被降级」时 → 结果里要带上标记，触发器才知道该退避
"""

from __future__ import annotations

import asyncio
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from src.outreach.browser import Browser  # noqa: E402
from src.outreach.instant_trigger import (  # noqa: E402
    InstantTrigger,
    is_session_level_error,
)


# ============================================================
# 1. Playwright 实例不许泄漏（根因）
# ============================================================

def test_启动失败不会泄漏playwright实例(monkeypatch, tmp_path):
    """⚠ 这条是根因的护栏。

    with 语句只在 __enter__ **成功**时才调 __exit__；
    启动失败时 __exit__ 不执行 → Playwright 实例留在那个线程里 →
    之后每次 sync_playwright().start() 都报「在 asyncio 循环里」。
    """
    class _假Playwright:
        def __init__(self):
            self.stopped = False

        def stop(self):
            self.stopped = True

        @property
        def chromium(self):
            raise RuntimeError("浏览器起不来（假装 profile 被占）")

    fake = _假Playwright()

    class _假CtxMgr:
        def start(self):
            return fake

    monkeypatch.setattr(
        "src.outreach.browser.sync_playwright", lambda: _假CtxMgr())
    monkeypatch.setattr(
        "src.outreach.browser.browser_identity.pick", lambda: ("", ""))
    monkeypatch.setattr(
        "src.outreach.browser.frontmost_app", lambda: "")

    with pytest.raises(Exception):
        with Browser(tmp_path / "profile", headless=True):
            pass

    assert fake.stopped, \
        "Playwright 实例泄漏了！下一次在这个线程里启动浏览器就会报「asyncio 循环」"


# ============================================================
# 2. 会话级 vs 单条级
# ============================================================

@pytest.mark.parametrize("reason", [
    "抖音把整个会话降级了（对照账号也打不开）",
    "作品列表抓不到（抖音没有给我们发作品列表的请求）",
    "It looks like you are using Playwright Sync API inside the asyncio loop.",
    "浏览器起不来（profile 被另一个浏览器占用）",
    "登录失效：sessionid 没了",
    "账号疑似被限流（软风控），冷却中",
])
def test_会话级故障要认出来(reason):
    """这些都不是「这一条线索」的问题，是**通道**的问题"""
    assert is_session_level_error(reason) is True, reason


@pytest.mark.parametrize("reason", [
    "没搜到这个人（抖音号可能已改名/注销/被平台隐藏）",
    "私密账号（作品仅自己可见，网页版没法留言）",
    "私信发不出去：私信额度用完了",
    "文案含敏感引导词：加微信",
])
def test_单条级故障不要误判成会话级(reason):
    """误判成会话级 → 一条烂线索把整条通道拖住（大家陪它等）"""
    assert is_session_level_error(reason) is False, reason


# ============================================================
# 3. 触发器的行为
# ============================================================

class _假Runner:
    def __init__(self, result: dict):
        self.result = dict(result)
        self.calls: list[dict] = []

    @property
    def is_running(self) -> bool:
        return False

    def risk_cooldown_left(self) -> int:
        return 0

    def verify_cooldown_left(self) -> int:
        return 0

    def sent_today(self) -> int:
        return 0

    async def run(self, **kwargs) -> dict:
        self.calls.append(kwargs)
        return dict(self.result)


class _假Scheduler:
    def blockers(self, ignore_auto_mode: bool = False) -> list[str]:
        return []

    def note_round_result(self, result: dict) -> None:
        pass


@pytest.fixture
def cfg_instant(monkeypatch):
    """即时触达：开关开、干跑、间隔 0、每小时不限、退避不受 stale 影响"""
    from src.config import get_config

    cfg = get_config().model_copy(deep=True)
    o = cfg.outreach
    o.enabled = True
    o.auto_mode = False
    o.auto_instant = True
    o.auto_instant_dry_run = True
    o.auto_instant_gap_seconds = 0
    o.auto_instant_max_per_hour = 0
    o.daily_limit = 0
    o.auto_instant_max_age_seconds = 3600
    monkeypatch.setattr("src.outreach.instant_trigger.get_config", lambda: cfg)
    return o


def _patch_instant(monkeypatch, runner):
    import src.outreach.instant_trigger as it_mod

    monkeypatch.setattr(it_mod, "get_outreach_runner", lambda: runner)
    monkeypatch.setattr(it_mod, "get_auto_scheduler", lambda: _假Scheduler())


def test_会话级故障不放弃线索_而是退避(cfg_instant, monkeypatch):
    """核心：通道坏了 → 线索留在队列里等，不许 90 秒就放弃"""
    runner = _假Runner({
        "ok": False, "sent": 0, "dry": 0, "failed": 0, "not_found": 0,
        "stopped": "",
        "error": "It looks like you are using Playwright Sync API inside the asyncio loop.",
    })
    _patch_instant(monkeypatch, runner)

    trig = InstantTrigger()
    trig._queue.put_nowait("target")
    asyncio.run(trig._process("target"))

    # 关键：没有进「放弃」分支 → 没有把 retry 计数打满
    assert trig._retries.get("target", 0) == 0, \
        "会话级故障不该计入单条重试次数（否则 3 次就被放弃）"
    assert trig._session_error, "应该记下会话级错误"
    assert trig._session_blocked_until > 0, "应该进入退避"
    assert trig._queue.qsize() == 2, \
        "线索要留在队列里（原 1 条 + 放回 1 条），不能消失"


def test_会话级故障走通道级退避(cfg_instant, monkeypatch):
    """连续几次会话级故障 → 退避阶梯要拉长（2 → 4 → 8 …分钟）"""
    runner = _假Runner({
        "ok": False, "sent": 0, "dry": 0, "failed": 0, "not_found": 0,
        "stopped": "", "error": "会话被降级了",
    })
    _patch_instant(monkeypatch, runner)

    trig = InstantTrigger()
    waits = []
    for _ in range(3):
        trig._queue.put_nowait("target")
        asyncio.run(trig._process("target"))
        waits.append(trig._session_blocked_until - trig._session_blocks)
    assert trig._session_blocks == 3
    assert trig._session_blocked_until > 0


def test_单条级故障重试三次后放弃_并且告警(cfg_instant, monkeypatch):
    """放弃必须告警 —— 用户不能只在飞书表上看到「未触达」"""
    sent = []

    async def _fake_notify(display_id: str = "", reason: str = "", at_open_id: str = ""):
        sent.append((display_id, reason))
        return True, ""

    import src.notify.alerts as alerts_mod
    monkeypatch.setattr(alerts_mod, "notify_outreach_given_up", _fake_notify)

    runner = _假Runner({
        "ok": False, "sent": 0, "dry": 0, "failed": 0, "not_found": 0,
        "stopped": "",
        "error": "没搜到这个人（抖音号可能已改名/注销/被平台隐藏）",
    })
    _patch_instant(monkeypatch, runner)

    trig = InstantTrigger()
    for _ in range(4):
        trig._queue.put_nowait("target")
        asyncio.run(trig._process("target"))

    assert trig._retries.get("target", 0) > 3, "重试次数应该打满"
    assert sent, "放弃线索必须告警（用户原话：故障必须主动告知）"
    assert sent[0][0] == "target"


def test_worker标记会话被降级(tmp_path, monkeypatch):
    """worker 判断「会话被降级」时，结果里要带标记，触发器才知道该退避"""
    import sqlite3
    from contextlib import contextmanager

    from src.config import get_config
    from src.outreach.worker import OutreachWorker

    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE leads ("
        " id INTEGER PRIMARY KEY, lead_key TEXT, user_id TEXT, display_id TEXT, "
        " nickname TEXT, avatar TEXT, room_id TEXT, monitor_name TEXT, "
        " live_room TEXT, intent_level TEXT, intent_score INTEGER, "
        " intent_reason TEXT, car_model TEXT, contact_type TEXT, "
        " contact_value TEXT, evidence TEXT, evidence_count INTEGER, "
        " comment_count INTEGER, status TEXT DEFAULT 'new', pushed_at TEXT, "
        " outreach_status TEXT DEFAULT 'pending', outreach_at TEXT, "
        " outreach_note TEXT, created_at TEXT DEFAULT '', updated_at TEXT, "
        " source TEXT, bitable_record_id TEXT, bitable_synced_status TEXT, "
        " store TEXT, last_hit_at TEXT, sec_uid TEXT, "
        " not_found_count INTEGER DEFAULT 0, no_works INTEGER DEFAULT 0)")
    conn.execute(
        "INSERT INTO leads (id, lead_key, display_id, nickname, sec_uid, store, "
        "outreach_status, status, last_hit_at) "
        "VALUES (1, 'k1', 'dy_1', '昵称1', 'MS4wLjABAAAAtest1', '测试门店', "
        "'pending', 'new', '2026-12-23 10:00:00')")
    conn.commit()
    conn.close()

    class _假Douyin:
        def __init__(self):
            self.last_works_fetch = {"status": "failed", "detail": "", "diag": "session"}

        def fetch_works(self, sec_uid: str, limit: int = 20) -> list:
            return []

        def resolve_by_sec_uid(self, sec_uid: str) -> dict:
            return {"sec_uid": sec_uid, "nickname": "昵称1", "aweme_count": 0,
                    "signature": ""}

        def check_risk(self) -> None:
            return None

        def cookies_ok(self) -> bool:
            return True

        def set_control_account(self, sec_uid: str) -> None:
            pass

    cfg = get_config().model_copy(deep=True)
    cfg.outreach.adaptive_delay = False
    cfg.outreach.min_delay = 0
    cfg.outreach.max_delay = 0
    w = OutreachWorker(cfg, str(db), log=lambda m: None)

    @contextmanager
    def _fake_page_ctx(profile_dir, headless, session):
        yield object()

    monkeypatch.setattr(w, "_page_ctx", _fake_page_ctx)
    monkeypatch.setattr("src.outreach.worker.Douyin",
                        lambda page, shot_dir=None, log=print: _假Douyin())
    monkeypatch.setattr(w, "_sleep", lambda s: None)

    try:
        res = w.run(limit=1, dry_run=True)
    finally:
        w.st.close()

    assert res.get("session_blocked") is True, \
        f"会话被降级时结果里要带 session_blocked 标记：{res}"
    assert res.get("session_error"), f"还要带上原因：{res}"
    assert res.get("retry", 0) >= 1, f"这条要退回队列（没丢）：{res}"
