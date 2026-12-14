"""写库被锁的自愈 + 「弹幕在收但没入库」的告警（2026-12-14）

背景（实测的重大故障）
----------------------
12-14 从 11:27 起连续 6 小时刷写全报 "database is locked"，
弹幕**一条都进不了库**；而服务活着、网页正常、弹幕还在收 ——
外面完全看不出异常，只有「今天一条线索都没有」能发现。

两个教训，各对应一个测试：
  1. 写库失败要**自己喊出来 + 自己恢复**（不能只记一行日志）
  2. 「零线索告警」管不到「一条弹幕都没进来」的情况 → 要有专门的看门狗
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from src.notify.alerts import notify_db_locked, notify_ingest_stalled


# ============================================================
# 工具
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


class _FakeSleep:
    """假的 asyncio.sleep：数到第 N 次就抛 CancelledError，让循环退出"""

    def __init__(self, max_calls: int):
        self.n = 0
        self.max_calls = max_calls

    async def __call__(self, delay):
        self.n += 1
        if self.n >= self.max_calls:
            raise asyncio.CancelledError()


# ============================================================
# 卡片构造
# ============================================================

def test_写库失败卡片是红色并说明后果(fake_notifier):
    asyncio.run(notify_db_locked(fail_count=8, error="database is locked",
                                 at_open_id="ou_xxx"))
    card = fake_notifier.cards[0]
    body = "\n".join(
        e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"
    )
    assert card["header"]["template"] == "red"
    assert "8" in body
    assert "database is locked" in body
    assert "ou_xxx" in body
    assert "存不下来" in body      # 要说清楚「数据在丢」


def test_入库停滞卡片是红色并说清楚不是没人问(fake_notifier):
    asyncio.run(notify_ingest_stalled(received=37, minutes=10, at_open_id="ou_xxx"))
    card = fake_notifier.cards[0]
    body = "\n".join(
        e["text"]["content"] for e in card["elements"] if e.get("tag") == "div"
    )
    assert card["header"]["template"] == "red"
    assert "37" in body
    assert "ou_xxx" in body
    assert "没人问" in body        # 要跟「没人问车」区分开


# ============================================================
# 刷写自愈
# ============================================================

class _LockedDB:
    """flush_buffer 一直报 database is locked 的假 DB"""

    def __init__(self):
        self.reopened = 0
        self.calls = 0

    async def flush_buffer(self):
        self.calls += 1
        raise RuntimeError("database is locked")

    async def reopen_connection(self):
        self.reopened += 1
        return True


def test_连续写库失败会重建连接并告警(monkeypatch):
    import app

    db = _LockedDB()
    sent = []

    async def _fake_notify(*args, **kw):
        sent.append(kw or {"args": args})
        return True, ""

    monkeypatch.setattr("src.notify.alerts.notify_db_locked", _fake_notify)
    monkeypatch.setattr(app.asyncio, "sleep", _FakeSleep(6))
    monkeypatch.setattr(app.state, "db", db, raising=False)

    async def _跑():
        with pytest.raises(asyncio.CancelledError):
            await app.flush_loop()

    asyncio.run(_跑())

    # 连续失败 3 次 → 应该重建过连接
    assert db.reopened >= 1
    # 并且喊过人（一次）
    assert len(sent) == 1
    assert sent[0]["fail_count"] >= 3


def test_写库失败不重建连接_先攒够次数(monkeypatch):
    """一次失败可能是抖动，别急着重建连接"""
    import app

    db = _LockedDB()
    async def _fake_notify(*args, **kw):
        return True, ""

    monkeypatch.setattr("src.notify.alerts.notify_db_locked", _fake_notify)
    monkeypatch.setattr(app.asyncio, "sleep", _FakeSleep(2))
    monkeypatch.setattr(app.state, "db", db, raising=False)

    async def _跑():
        with pytest.raises(asyncio.CancelledError):
            await app.flush_loop()

    asyncio.run(_跑())

    # 失败次数还没攒到 3 → 不重建
    assert db.calls == 2
    assert db.reopened == 0


# ============================================================
# 入库停滞看门狗
# ============================================================

class _GrowingStats(dict):
    """每次被读就增长 —— 模拟「弹幕一直在进」"""

    def __init__(self, v: int, step: int):
        super().__init__(chat_count=v)
        self.step = step

    def get(self, key, default=None):
        v = super().get(key, default)
        if key == "chat_count":
            self["chat_count"] = v + self.step
        return v


class _FakeCollector:
    def __init__(self, chat_count: int, step: int = 10):
        self._stats = _GrowingStats(chat_count, step)


class _CountDB:
    """假库：MAX(id) 查当前最大 id，COUNT(id > ?) 查新增行数"""

    def __init__(self, inserted: int, max_id: int = 1000):
        self.inserted = inserted
        self.max_id = max_id

    class _Cur:
        def __init__(self, v):
            self.v = v

        async def fetchone(self):
            return (self.v,)

        async def close(self):
            return None

    class _Conn:
        def __init__(self, db):
            self.db = db

        async def execute(self, sql, params=None):
            if "MAX(id)" in sql:
                return _CountDB._Cur(self.db.max_id)
            return _CountDB._Cur(self.db.inserted)

    @property
    def _db(self):
        return _CountDB._Conn(self)


def _跑入库看门狗(monkeypatch, 轮数, chat_total, inserted, step=10):
    import app

    sent = []

    async def _fake_notify(*args, **kw):
        sent.append(kw or {"args": args})
        return True, ""

    monkeypatch.setattr("src.notify.alerts.notify_ingest_stalled", _fake_notify)
    monkeypatch.setattr(app.asyncio, "sleep", _FakeSleep(轮数))
    monkeypatch.setattr(app.state, "collectors",
                        {"r1": _FakeCollector(chat_total, step)}, raising=False)
    monkeypatch.setattr(app.state, "db", _CountDB(inserted), raising=False)

    async def _跑():
        with pytest.raises(asyncio.CancelledError):
            await app.ingest_stall_watchdog_loop()

    asyncio.run(_跑())
    return sent


def test_弹幕在收但一条没进库要报警(monkeypatch):
    """收到很多、入库 0 条 → 连续 2 轮命中就报"""
    sent = _跑入库看门狗(monkeypatch, 轮数=4, chat_total=100, inserted=0)
    assert len(sent) == 1
    # 告警内容里要带上「收到了多少条」
    got = sent[0].get("received") or sent[0].get("args", [0])[0]
    assert got > 0


def test_正常入库不报警(monkeypatch):
    """收到了也入库了 → 一切正常，不许喊人"""
    sent = _跑入库看门狗(monkeypatch, 轮数=3, chat_total=100, inserted=50)
    assert not sent


def test_没人说话不报警(monkeypatch):
    """没开播 → 收不到消息 → 不该报（不能把「没人问」当成故障）"""
    sent = _跑入库看门狗(monkeypatch, 轮数=3, chat_total=0, inserted=0, step=0)
    assert not sent


# ============================================================
# 连接重建
# ============================================================

def test_重建连接能恢复写入(tmp_path):
    """核心保障：重建连接后，之前的「写不进去」要能治好"""
    from src.storage.db_storage import DBStorage

    db_path = tmp_path / "t.db"

    async def _跑():
        store = DBStorage(str(db_path))
        await store.init_db()
        # 先写一条，确认正常
        await store._db.execute(
            "CREATE TABLE IF NOT EXISTS t(x TEXT)")
        await store._db.commit()

        # 模拟「连接坏了」：把连接换成一个会报错的假货
        class _Bad:
            async def execute(self, *a, **k):
                raise RuntimeError("database is locked")
            async def commit(self):
                raise RuntimeError("database is locked")
            async def close(self):
                return None
        store._db = _Bad()

        # 自愈
        ok = await store.reopen_connection()
        assert ok is True

        # 重建后必须能写
        await store._db.execute("INSERT INTO t VALUES ('ok')")
        await store._db.commit()
        rows = await (await store._db.execute("SELECT x FROM t")).fetchall()
        assert len(rows) == 1
        await store.close()

    asyncio.run(_跑())
