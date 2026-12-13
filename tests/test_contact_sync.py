"""联系方式对账（2026-12-13）

背景：销售看的是**飞书表**的「联系方式」列。
本地库有电话、飞书里空着 → 销售根本不知道这个客户留过电话（白抓）。

实测漏了 2 个（#74 / #403）：都是回填脚本只写本地库造成的。
所以要有「对账」兜底，而不是指望某条路径顺手写一下。
"""

from __future__ import annotations

import asyncio

import pytest

from src.notify.contact_sync import reconcile_contacts


class _FakeDB:
    """最小可用的假 DB：只支持 _db.execute().fetchall()"""

    def __init__(self, rows):
        self.rows = rows

    class _Cur:
        def __init__(self, rows):
            self._rows = rows

        async def fetchall(self):
            return self._rows

    class _Conn:
        def __init__(self, rows):
            self._rows = rows

        async def execute(self, sql, params=None):
            return _FakeDB._Cur(self._rows)

    @property
    def _db(self):
        return _FakeDB._Conn(self.rows)


class _FakeWriter:
    """假飞书写入器：remote = {record_id: {"联系方式": 值}}"""

    def __init__(self, remote=None, patch_ok=True):
        self.remote = remote or {}
        self.patch_ok = patch_ok
        self.patched = []

    async def get_records(self, record_ids):
        return {rid: dict(self.remote.get(rid, {})) for rid in record_ids}

    async def patch_fields(self, record_id, fields):
        self.patched.append((record_id, dict(fields)))
        if not self.patch_ok:
            return False, "模拟写入失败"
        return True, ""


def _行(rid, name, phone, contact="电话 13800138000"):
    return (rid, name, "dy123", contact, "rec_" + str(rid))


def test_飞书里空着的就补上():
    """本地有电话、飞书联系方式列是空的 → 补进去"""
    db = _FakeDB([_行(1, "张三", "")])
    writer = _FakeWriter({"rec_1": {"联系方式": ""}})

    result = asyncio.run(reconcile_contacts(db, writer))

    assert result["checked"] == 1
    assert result["missing"] == 1
    assert result["fixed"] == 1
    assert writer.patched == [("rec_1", {"联系方式": "电话 13800138000"})]


def test_飞书里已有的不动():
    """飞书里已经有 → 不写。
    销售可能手工改过号码，覆盖回去就是把人工修正冲掉。"""
    db = _FakeDB([_行(1, "张三", "")])
    writer = _FakeWriter({"rec_1": {"联系方式": "电话 13900000000"}})

    result = asyncio.run(reconcile_contacts(db, writer))

    assert result["missing"] == 0
    assert result["fixed"] == 0
    assert writer.patched == []


def test_干跑只查不写():
    db = _FakeDB([_行(1, "张三", "")])
    writer = _FakeWriter({"rec_1": {"联系方式": ""}})

    result = asyncio.run(reconcile_contacts(db, writer, dry_run=True))

    assert result["missing"] == 1
    assert result["fixed"] == 0
    assert writer.patched == []


def test_写失败要记下来():
    """写失败不能装作没事 —— 要计数、要能看出来"""
    db = _FakeDB([_行(1, "张三", "")])
    writer = _FakeWriter({"rec_1": {"联系方式": ""}}, patch_ok=False)

    result = asyncio.run(reconcile_contacts(db, writer))

    assert result["missing"] == 1
    assert result["fixed"] == 0
    assert result["failed"] == 1
    assert result["items"][0].get("error")


def test_本地没有电话就什么都不做():
    db = _FakeDB([])
    writer = _FakeWriter()

    result = asyncio.run(reconcile_contacts(db, writer))

    assert result["checked"] == 0
    assert result["missing"] == 0
    assert writer.patched == []


def test_飞书读不到记录也要算缺():
    """飞书返回里没有这条记录（被删了/读失败）→ 当成缺，后面会补写并暴露问题"""
    db = _FakeDB([_行(1, "张三", "")])
    writer = _FakeWriter({})     # 读不到 rec_1

    result = asyncio.run(reconcile_contacts(db, writer))

    assert result["missing"] == 1
    assert result["fixed"] == 1


def test_一次只补真正缺的那几条():
    db = _FakeDB([
        _行(1, "甲", ""),
        _行(2, "乙", ""),
        _行(3, "丙", ""),
    ])
    writer = _FakeWriter({
        "rec_1": {"联系方式": "电话 13800138000"},
        "rec_2": {"联系方式": ""},
        "rec_3": {"联系方式": "电话 13900000000"},
    })

    result = asyncio.run(reconcile_contacts(db, writer))

    assert result["checked"] == 3
    assert result["missing"] == 1
    assert len(writer.patched) == 1
    assert writer.patched[0][0] == "rec_2"
