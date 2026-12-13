"""两个主动告警（2026-12-13 用户要求）

1. **拿到新电话** → 告警群橙色卡片 + @
   电话是最值钱的线索（能马上打），以前只躺在飞书表的「联系方式」列里，
   没人会主动去看那一列。

2. **今天有弹幕却一条线索都没有** → 告警群红色卡片 + @
   12-08 11:04 起，静默丢了两天半、1703 条聊天弹幕，
   用户是在飞书表里发现「昨天没线索」才知道的。
"""

from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from src.intelligence.lead_service import LeadService
from src.notify.alerts import (
    extract_phone_number,
    notify_new_phone,
    notify_no_leads_today,
    notify_watchdog_blind,
)


# ============================================================
# 工具函数
# ============================================================

def test_从contact_value里取手机号():
    assert extract_phone_number("电话 13800138000") == "13800138000"
    assert extract_phone_number("微信 abc123 电话 13800138000") == "13800138000"
    assert extract_phone_number("电话13800138000") == "13800138000"
    assert extract_phone_number("微信 abc123") == ""
    assert extract_phone_number("") == ""


def test_取手机号不吃短数字():
    """138001380 是 9 位，不是手机号（固定电话分支另算）"""
    assert extract_phone_number("138001380") == ""
    assert extract_phone_number("价格 139999") == ""


# ============================================================
# 卡片构造
# ============================================================

class _FakeNotifier:
    def __init__(self):
        self.cards = []

    async def send_card(self, card):
        self.cards.append(card)
        return True, ""


@pytest.fixture()
def fake_notifier(monkeypatch):
    n = _FakeNotifier()
    monkeypatch.setattr("src.notify.alerts._risk_notifier", lambda config=None: n)
    return n


def test_新电话卡片有电话并且_at人(fake_notifier):
    asyncio.run(notify_new_phone(
        phone="13800138000",
        nickname="张三",
        display_id="zhangsan",
        intent_level="high",
        source="弹幕（小米汽车｜德阳万达店）",
        comment="多少钱",
        at_open_id="ou_xxx",
    ))
    assert len(fake_notifier.cards) == 1
    card = fake_notifier.cards[0]
    body = "\n".join(
        e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"
    )
    assert "13800138000" in body
    assert "张三" in body
    assert "zhangsan" in body
    assert "ou_xxx" in body            # @ 了人 → 手机强提醒
    assert card["header"]["template"] == "orange"   # 好消息不是故障


def test_零线索卡片是红色并说明判据(fake_notifier):
    asyncio.run(notify_no_leads_today(chat_count=120, min_chats=30,
                                       at_open_id="ou_xxx"))
    card = fake_notifier.cards[0]
    body = "\n".join(
        e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"
    )
    assert card["header"]["template"] == "red"
    assert "120" in body
    assert "ou_xxx" in body


def test_没配告警群就安静跳过(monkeypatch):
    monkeypatch.setattr("src.notify.alerts._risk_notifier", lambda config=None: None)
    ok, err = asyncio.run(notify_new_phone(phone="13800138000"))
    assert not ok and "webhook" in err


def test_没电话就不发(monkeypatch):
    """拿不到号码就别发 —— 发个空电话更糟"""
    sent = []

    class _N:
        async def send_card(self, card):
            sent.append(card)
            return True, ""

    monkeypatch.setattr("src.notify.alerts._risk_notifier", lambda config=None: _N())
    ok, _ = asyncio.run(notify_new_phone(phone=""))
    assert not ok
    assert not sent


# ============================================================
# 「新电话」的判定：库里第一次出现才算新
# ============================================================

def _建库(tmp_path):
    db = tmp_path / "t.db"
    conn = sqlite3.connect(str(db))
    conn.execute(
        "CREATE TABLE leads (id INTEGER PRIMARY KEY, contact_value TEXT DEFAULT '')"
    )
    conn.commit()
    conn.close()
    return db


def test_号码以前出现过就不算新(tmp_path, monkeypatch):
    """同一个人重复报电话、老线索后来补号码 → 不能再报一次（会刷屏）"""
    db = _建库(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO leads (id, contact_value) VALUES (1, '电话 13800138000')")
    conn.commit()
    conn.close()

    calls = []

    async def _fake_notify(**kw):
        calls.append(kw)
        return True, ""

    monkeypatch.setattr("src.notify.alerts.notify_new_phone", _fake_notify)

    class _Conn:
        async def execute(self, sql, params):
            c = sqlite3.connect(str(db))
            self._cur = c.execute(sql, params)
            return self

        async def fetchone(self):
            row = self._cur.fetchone()
            self._cur.close()
            return row

    class _DB:
        _db = _Conn()

    class _Contact:
        phone = "13800138000"

    class _Lead:
        id = 2
        nickname = "李四"
        display_id = "lisi"
        intent_level = "medium"
        monitor_name = "某店"

    class _Cfg:
        class notify:
            alert_new_phone = True

    async def _跑():
        svc = LeadService.__new__(LeadService)
        svc.config = _Cfg()
        await svc._maybe_notify_new_phone(_DB(), _Lead(), _Contact(), None)

    asyncio.run(_跑())
    # 号码已经在库里 → 不该发通知
    assert not calls


def test_号码第一次出现要发通知(tmp_path, monkeypatch):
    """库里还没有这个号码 → 立刻通知"""
    db = _建库(tmp_path)
    sent = []

    class _Conn:
        async def execute(self, sql, params):
            c = sqlite3.connect(str(db))
            self._cur = c.execute(sql, params)
            return self

        async def fetchone(self):
            row = self._cur.fetchone()
            self._cur.close()
            return row

    class _DB:
        _db = _Conn()

    async def _fake_notify(**kw):
        sent.append(kw)
        return True, ""

    monkeypatch.setattr("src.notify.alerts.notify_new_phone", _fake_notify)

    class _Contact:
        phone = "13800138000"

    class _Lead:
        id = 1
        nickname = "李四"
        display_id = "lisi"
        intent_level = "medium"
        monitor_name = "某店"

    class _Cfg:
        class notify:
            alert_new_phone = True

    async def _跑():
        svc = LeadService.__new__(LeadService)
        svc.config = _Cfg()
        await svc._maybe_notify_new_phone(_DB(), _Lead(), _Contact(), None)

    asyncio.run(_跑())
    assert len(sent) == 1
    assert sent[0]["phone"] == "13800138000"
    assert sent[0]["nickname"] == "李四"


def test_手机号从contact对象里取():
    """ContactInfo.phone 是纯数字，contact_value 是带标签的"""
    from src.intelligence.contact_extractor import extract_contacts

    c = extract_contacts(["我的电话是 13800138000"])
    assert c.phone == "13800138000"
    assert c.contact_type == "phone"
    assert "13800138000" in c.value


# ============================================================
# 3. 看门狗自己瞎了（查库连续失败）
# ============================================================

def test_看门狗失效卡片是红色并写明连续失败次数(fake_notifier):
    asyncio.run(notify_watchdog_blind(fail_count=4, error="数据库还没初始化",
                                       at_open_id="ou_xxx"))
    card = fake_notifier.cards[0]
    body = "\n".join(
        e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"
    )
    assert card["header"]["template"] == "red"
    assert "4" in body
    assert "ou_xxx" in body


class _FakeSleep:
    """假的 asyncio.sleep：数到第 N 次就抛 CancelledError，让看门狗循环退出"""

    def __init__(self, max_calls: int):
        self.n = 0
        self.max_calls = max_calls

    async def __call__(self, delay):
        self.n += 1
        if self.n >= self.max_calls:
            raise asyncio.CancelledError()


def _跑看门狗(monkeypatch, 轮数: int, 查询行为):
    """跑若干轮看门狗；查询行为是一个 async 函数（返回 (chats, leads) 或抛异常）"""
    import app

    monkeypatch.setattr(app.asyncio, "sleep", _FakeSleep(轮数))
    monkeypatch.setattr(app, "_count_today_chats_and_leads", 查询行为)

    async def _跑():
        with pytest.raises(asyncio.CancelledError):
            await app.zero_lead_watchdog_loop()

    asyncio.run(_跑())


def test_看门狗查库失败一次不报警(monkeypatch):
    """一次失败可能是抖动，连续 3 次才报"""
    sent = []

    async def _fake_blind(**kw):
        sent.append(kw)
        return True, ""

    monkeypatch.setattr("src.notify.alerts.notify_watchdog_blind", _fake_blind)

    async def _boom():
        raise RuntimeError("数据库还没初始化，看门狗查不了")

    _跑看门狗(monkeypatch, 轮数=2, 查询行为=_boom)   # 1 次失败后退出
    assert not sent


def test_看门狗查库连续失败三次会发失效告警(monkeypatch):
    """看门狗自己坏了也得喊人 —— 否则「发现故障的东西」自己也故障了没人知道"""
    sent = []

    async def _fake_blind(**kw):
        sent.append(kw)
        return True, ""

    monkeypatch.setattr("src.notify.alerts.notify_watchdog_blind", _fake_blind)

    async def _boom():
        raise RuntimeError("数据库还没初始化，看门狗查不了")

    _跑看门狗(monkeypatch, 轮数=4, 查询行为=_boom)   # 3 次失败后退出
    assert len(sent) == 1
    assert sent[0]["fail_count"] == 3


def test_看门狗恢复正常后失败计数清零(monkeypatch):
    """查通了 → 计数归零 → 后面再失败几次不会又报一遍（不刷屏）"""
    sent = []

    async def _fake_blind(**kw):
        sent.append(kw)
        return True, ""

    monkeypatch.setattr("src.notify.alerts.notify_watchdog_blind", _fake_blind)

    行为 = ["fail", "fail", "fail", "ok", "fail", "fail"]

    async def _查询():
        r = 行为.pop(0)
        if r == "fail":
            raise RuntimeError("查不到")
        return 100, 5      # 正常：弹幕有、线索也有 → 不命中零线索

    _跑看门狗(monkeypatch, 轮数=len(行为) + 1, 查询行为=_查询)
    # 只在连续 3 次失败时报过一次；恢复后 2 次失败不够再报
    assert len(sent) == 1


def test_查不到数据绝不能当成零条弹幕(monkeypatch):
    """旧版把「查库失败」当成「今天没弹幕」→ 看门狗永远不会报警。
    现在必须抛出来，由上层计数并告警。"""
    import app

    # 数据库没初始化 → 真实的 _count_today_chats_and_leads 必须抛异常
    monkeypatch.setattr("src.storage.db_storage.get_db", lambda: None)

    async def _跑():
        with pytest.raises(RuntimeError):
            await app._count_today_chats_and_leads()

    asyncio.run(_跑())
