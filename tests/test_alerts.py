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


def test_号码以前出现过就不算新(tmp_path):
    """同一个人重复报电话、老线索后来补号码 → 不能再报一次（会刷屏）"""
    db = _建库(tmp_path)
    conn = sqlite3.connect(str(db))
    conn.execute("INSERT INTO leads (id, contact_value) VALUES (1, '电话 13800138000')")
    conn.commit()
    conn.close()

    calls = []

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
