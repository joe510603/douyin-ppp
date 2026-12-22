"""「只处理指定的抖音号」不能被插队绕过（2026-12-22）

现场
----
12-22 干跑验证触达流水线时，指定 ``only=["dyntdof4paiv"]``（#1815 肥仔快乐水），
日志却写着「✓ 定位到 苏晴^」—— 处理的**根本不是指定的那条**。

根因
----
``worker._promote_hot_leads()``（连续模式插队）每处理一条之前会**重新查一遍队列**，
那一查**不带 only 过滤** → 把更新的线索换上来，同时 ``picked.pop()`` 掉队尾那条：

    picked = [A]  →  插入 B  →  [B, A]  →  pop()  →  [B]

于是 A 被静默跳过，实际处理了 B。

为什么线上也有事
----------------
即时触达跑的就是 ``runner.run(limit=1, only=[did])``（用户要的「只处理刚进来的那一条」）。
插队一旦命中，**新线索就被顶掉、错失即时触达窗口**，而且没人知道。
（配置里 ``auto_continuous: true`` → 每轮都跑插队，包括即时触达那一轮。）

要盯住的
--------
1. 指定名单时，插队**不能**把名单外的人换上来
2. ``run(only=[...])`` 真的把名单记下来（否则 1 的闸门形同虚设）
3. 不指定名单时，原有的插队功能**不能坏**
4. 即时触达：worker 处理了别人 → 指定的那条要**放回队列 + 报错**，
   不能当成「已触达」蒙混过去
"""

from __future__ import annotations

import asyncio
import pathlib
import sqlite3
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))

from src.config import get_config  # noqa: E402
from src.outreach.instant_trigger import InstantTrigger  # noqa: E402
from src.outreach.worker import OutreachWorker  # noqa: E402

LEADS_DDL = """
CREATE TABLE leads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    lead_key TEXT NOT NULL DEFAULT '',
    display_id TEXT DEFAULT '',
    nickname TEXT DEFAULT '',
    intent_level TEXT DEFAULT 'medium',
    intent_score INTEGER DEFAULT 0,
    intent_reason TEXT DEFAULT '',
    evidence TEXT DEFAULT '[]',
    car_model TEXT DEFAULT '',
    store TEXT DEFAULT '',
    monitor_name TEXT DEFAULT '',
    outreach_status TEXT DEFAULT 'pending',
    outreach_note TEXT DEFAULT '',
    outreach_at TEXT DEFAULT '',
    bitable_record_id TEXT DEFAULT '',
    sec_uid TEXT DEFAULT '',
    last_hit_at TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime'))
)
"""

OUTREACH_RECORDS_DDL = """
CREATE TABLE outreach_records (
    id TEXT PRIMARY KEY,
    lead_id INTEGER DEFAULT NULL,
    display_id TEXT DEFAULT '',
    nickname TEXT DEFAULT '',
    message TEXT DEFAULT '',
    status TEXT DEFAULT 'pending',
    error TEXT DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now', 'localtime')),
    record_id TEXT DEFAULT '',
    sec_uid TEXT DEFAULT '',
    aweme_id TEXT DEFAULT '',
    aweme_desc TEXT DEFAULT '',
    template_id TEXT DEFAULT '',
    channel TEXT DEFAULT 'comment',
    verified INTEGER DEFAULT 0
)
"""


# ============================================================
# 脚手架
# ============================================================

def _建库(tmp_path) -> str:
    path = tmp_path / "t.db"
    conn = sqlite3.connect(str(path))
    conn.execute(LEADS_DDL)
    conn.execute(OUTREACH_RECORDS_DDL)
    conn.commit()
    conn.close()
    return str(path)


def _加线索(db_path: str, display_id: str, last_hit_at: str) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute(
        "INSERT INTO leads (lead_key, display_id, nickname, intent_level, "
        "intent_score, outreach_status, last_hit_at, created_at, updated_at) "
        "VALUES (?, ?, ?, 'medium', 50, 'pending', ?, ?, ?)",
        [display_id, display_id, f"某人{display_id}", last_hit_at,
         last_hit_at, last_hit_at],
    )
    conn.commit()
    conn.close()


def _worker(db_path: str):
    cfg = get_config().model_copy(deep=True)
    cfg.outreach.auto_continuous = True     # 现场就是开着插队的
    cfg.outreach.adaptive_delay = False
    cfg.outreach.min_delay = 0
    cfg.outreach.max_delay = 0
    logs: list[str] = []
    w = OutreachWorker(cfg, db_path, log=logs.append)
    return w, logs


class _假抖音:
    """只够 run() 跑进处理循环的假抖音（真发逻辑不在这里测）"""

    def __init__(self, page, shot_dir=None, log=print):
        self.page = page

    def set_control_account(self, sec_uid: str) -> None:
        pass

    def cookies_ok(self) -> bool:
        return True


@pytest.fixture
def 不真开浏览器(monkeypatch):
    """run() 会去开浏览器 —— 测试里必须换掉（profile 也会被占用）"""
    from contextlib import contextmanager

    @contextmanager
    def _fake_page_ctx(profile_dir, headless, session):
        yield object()

    monkeypatch.setattr("src.outreach.worker.Douyin", _假抖音)
    return _fake_page_ctx


# ============================================================
# 1. 插队不能越过 only 名单
# ============================================================

def test_指定名单时插队不插别人(tmp_path):
    """核心闸门：名单外的人不许插到前面（会把指定的挤掉）"""
    db = _建库(tmp_path)
    _加线索(db, "a", "2026-12-22 08:50:00")
    _加线索(db, "b", "2026-12-22 17:00:00")   # b 更新 → 平时它会被插到队头
    w, _logs = _worker(db)

    w._only_set = {"a"}
    picked = [dict(r) for r in w.st._conn.execute(
        "SELECT * FROM leads WHERE display_id = 'a'").fetchall()]

    assert w._promote_hot_leads(picked, 0) == 0, "名单外的人不该插队"
    assert [ld["display_id"] for ld in picked] == ["a"], \
        f"指定的线索被挤掉了：{[ld['display_id'] for ld in picked]}"


def test_不指定名单时插队照旧(tmp_path):
    """加了 only 闸门不能把原有的插队功能弄坏"""
    db = _建库(tmp_path)
    _加线索(db, "old", "2026-12-22 08:50:00")
    _加线索(db, "new", "2026-12-22 17:00:00")
    w, _logs = _worker(db)

    w._only_set = set()
    picked = [dict(r) for r in w.st._conn.execute(
        "SELECT * FROM leads WHERE display_id = 'old'").fetchall()]

    assert w._promote_hot_leads(picked, 0) == 1
    assert picked[0]["display_id"] == "new"


# ============================================================
# 2. run() 要真的把 only 名单记下来
# ============================================================

def test_run_只处理指定的那条(tmp_path, monkeypatch, 不真开浏览器):
    """端到端：指定 a → 处理的就是 a，不能是更新的 b

    这就是 12-22 现场那一条：干跑指定 #1815，实际处理了 #1826。
    """
    db = _建库(tmp_path)
    _加线索(db, "a", "2026-12-22 08:50:00")
    _加线索(db, "b", "2026-12-22 17:00:00")
    w, logs = _worker(db)

    处理过的: list[str] = []
    monkeypatch.setattr(
        w, "_handle_one",
        lambda dy, lead, summary: 处理过的.append(str(lead.get("display_id"))),
    )
    monkeypatch.setattr(w, "_page_ctx", 不真开浏览器)
    monkeypatch.setattr(w, "_sleep", lambda s: None)

    try:
        w.run(limit=1, only=["a"], dry_run=True)
    except Exception:
        pass  # 浏览器这层在测试里是假的，异常不重要

    assert 处理过的 == ["a"], \
        f"指定的线索被顶掉了，实际处理了：{处理过的}"
    assert w._only_set == {"a"}
    assert any("只处理指定的 1 条" in m for m in logs), \
        f"日志里应写明只处理 1 条：{[m for m in logs if '只处理指定' in m]}"


def test_run_不给名单就记空(tmp_path, monkeypatch, 不真开浏览器):
    """批量触达（不指定）→ 名单为空，插队照旧"""
    db = _建库(tmp_path)
    _加线索(db, "a", "2026-12-22 08:50:00")
    w, _logs = _worker(db)

    monkeypatch.setattr(w, "_handle_one", lambda dy, lead, summary: None)
    monkeypatch.setattr(w, "_page_ctx", 不真开浏览器)
    monkeypatch.setattr(w, "_sleep", lambda s: None)

    try:
        w.run(limit=1, dry_run=True)
    except Exception:
        pass

    assert w._only_set == set()


# ============================================================
# 3. 即时触达：跑偏了要说出来 + 把线索放回队列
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


def _patch_instant(monkeypatch, runner):
    import src.outreach.instant_trigger as it_mod

    monkeypatch.setattr(it_mod, "get_outreach_runner", lambda: runner)
    monkeypatch.setattr(it_mod, "get_auto_scheduler", lambda: _假Scheduler())


@pytest.fixture
def cfg_instant(monkeypatch):
    """即时触达：开关开、干跑、间隔 0、每小时不限"""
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


def test_跑偏了要放回队列并报错(cfg_instant, monkeypatch):
    """worker 处理了别的线索 → 指定的那条不能被当成「已触达」"""
    runner = _假Runner({
        "ok": True, "sent": 1, "dry": 0, "failed": 0, "not_found": 0,
        "stopped": "", "touched": ["someone_else"],
    })
    _patch_instant(monkeypatch, runner)

    trig = InstantTrigger()
    trig._queue.put_nowait("target")
    asyncio.run(trig._process("target"))

    assert trig.stats.get("failed", 0) >= 1, "跑偏了要算失败"
    # 队列里本来就有 1 条（测试自己放的）→ 跑偏后应该**多出**一条（放回来的）
    assert trig._queue.qsize() == 2, \
        f"指定的那条要放回队列，不能凭空消失（队列里应有 2 条）"
    assert trig._queue.get_nowait() == "target"
    assert trig._queue.get_nowait() == "target"
    assert "跑偏" in trig.last_error or "实际处理" in trig.last_error, trig.last_error


def test_处理对了才算触达(cfg_instant, monkeypatch):
    """正常路径不受影响：处理的正是指定的那条 → 记为已触达"""
    runner = _假Runner({
        "ok": True, "sent": 1, "dry": 0, "failed": 0, "not_found": 0,
        "stopped": "", "touched": ["target"],
    })
    _patch_instant(monkeypatch, runner)

    trig = InstantTrigger()
    trig._queue.put_nowait("target")
    asyncio.run(trig._process("target"))

    assert trig.stats.get("sent", 0) == 1, trig.stats
    assert trig._queue.qsize() == 1, \
        "处理对了就不用放回队列（队列里只剩测试自己放的那条）"


def test_老代码没给touched也不该误报(cfg_instant, monkeypatch):
    """worker 还没升级（没有 touched 字段）→ 不该把它当成跑偏

    保守做法：没这个字段就按老逻辑走，只是不再计数 sent。
    """
    runner = _假Runner({
        "ok": True, "sent": 1, "dry": 0, "failed": 0, "not_found": 0,
        "stopped": "",
    })
    _patch_instant(monkeypatch, runner)

    trig = InstantTrigger()
    trig._queue.put_nowait("target")
    asyncio.run(trig._process("target"))

    # 没有 touched → 无法核对 → 不当成跑偏（不报错、不放回）
    assert trig.stats.get("failed", 0) == 0, trig.stats
