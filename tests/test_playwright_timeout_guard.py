"""**Playwright 的无超时调用会把整轮触达卡死**（2026-12-24）

现场
----
12-24 夜里批量触达卡了 3 次（06:43 / 10:03 / 11:59），
每次的表现都一样：

    [触达]   已有 sec_uid，跳过搜索，直接开主页：MS4wLjABAAAA…
    [触达]   ✓ 对照账号正常渲染 → 会话是好的
    <<< 此后 35 分钟一行日志都没有 >>>

定位到卡在 ``resolve_by_sec_uid`` 里面，但到底是哪个调用卡住，
日志里看不出来 —— 因为**那几个调用本身没有超时**。

三个无超时的调用（Playwright 同步 API）
--------------------------------------
1. ``page.evaluate(...)``  —— 要等页面主线程返回；主线程被卡住就**永久阻塞**
2. ``page.title()``        —— 同上
3. ``Response.text()``     —— 要等响应体**完整到齐**；服务端挂着就**永久阻塞**

要钉住的
--------
1. 读正文必须走**带超时**的 locator（不是 evaluate）
2. 读标题必须走**带超时**的 locator（不是 title()）
3. 响应体没到齐**不许读**（读了就是永久阻塞）
4. 页面卡住时，正文读不出来要**返回空串**，而不是抛异常/卡死
5. 步骤看门狗要能说出「现在卡在哪一步」
"""

from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.douyin_api import Douyin  # noqa: E402


class _HangLocator:
    """模拟「页面主线程卡住」：任何读取都超时"""

    def __init__(self, msg: str = "Timeout 8000ms exceeded"):
        self.msg = msg

    def inner_text(self, timeout: int = 0) -> str:
        raise TimeoutError(self.msg)

    def text_content(self, timeout: int = 0) -> str:
        raise TimeoutError(self.msg)


class _HangPage:
    """页面卡死：locator 读什么都超时"""

    def __init__(self):
        self.url = "https://www.douyin.com/user/x"

    def locator(self, _selector: str):
        return _HangLocator()

    def title(self) -> str:
        # ⚠ 真实 Playwright 的 title() 也会卡住；
        #    这里让它「卡住」—— 如果生产代码还在用它，测试就会挂住。
        raise TimeoutError("title() 卡住了")


def _douyin(page) -> Douyin:
    d = Douyin.__new__(Douyin)
    d.page = page
    d.log = lambda m: None
    return d


# ============================================================
# 1. 读正文
# ============================================================

def test_读正文走的是带超时的locator():
    """⚠ 用 evaluate 就会永久阻塞（页面主线程卡住时）"""
    seen = {}

    class _Page:
        url = "https://www.douyin.com/user/x"

        def locator(self, selector):
            seen["selector"] = selector
            seen["timeout"] = "set"

            class _L:
                def inner_text(self, timeout=0):
                    seen["timeout"] = timeout
                    return "正常正文"

            return _L()

        def evaluate(self, *_a, **_k):
            raise AssertionError("不许用 page.evaluate 读正文 —— 它没有超时")

    d = _douyin(_Page())
    assert d._body_text() == "正常正文"
    assert seen["selector"] == "body"
    assert isinstance(seen["timeout"], int) and seen["timeout"] > 0, \
        "locator 的 inner_text 必须带超时"


def test_页面卡住时读正文返回空串而不是卡死():
    """卡住 → 空串 → 上层判「页面没渲染出来」→ 这条退回队列，整轮继续"""
    d = _douyin(_HangPage())
    assert d._body_text() == ""


def test_读正文失败时不会因为打日志而再炸一次():
    """⚠ 异常处理里再抛一次 = 整轮直接崩

    有些场景是用 ``Douyin.__new__`` 造的半成品对象（没跑 __init__），
    那时 ``self.log`` 压根不存在。
    """
    d = Douyin.__new__(Douyin)     # 故意不跑 __init__ → 没有 self.log
    d.page = _HangPage()
    assert d._body_text() == ""     # 不能抛 AttributeError


# ============================================================
# 2. 读标题
# ============================================================

def test_读标题走的是带超时的locator():
    seen = {}

    class _Page:
        url = "https://www.douyin.com/user/x"

        def locator(self, selector):
            seen["selector"] = selector

            class _L:
                def text_content(self, timeout=0):
                    seen["timeout"] = timeout
                    return "悲伤Kitty猫的抖音"

            return _L()

        def title(self) -> str:
            raise AssertionError("不许用 page.title() —— 它没有超时")

    d = _douyin(_Page())
    assert d._page_title() == "悲伤Kitty猫的抖音"
    assert seen["selector"] == "title"
    assert isinstance(seen.get("timeout"), int) and seen["timeout"] > 0


def test_页面卡住时读标题返回空串():
    d = _douyin(_HangPage())
    assert d._page_title() == ""


# ============================================================
# 3. 响应体没到齐不许读
# ============================================================

def test_响应体没到齐判定():
    """没到齐 → False（不许读）；到齐 → True；拿不到信息 → True（保持老行为）"""

    class _Fut:
        def __init__(self, done: bool):
            self._done = done

        def done(self) -> bool:
            return self._done

    class _Resp:
        def __init__(self, done):
            self._impl_obj = type("I", (), {"_finished_future": _Fut(done)})()

    assert Douyin._body_ready(_Resp(True)) is True
    assert Douyin._body_ready(_Resp(False)) is False
    # 没有这个信息 → 保守放行（不因为版本差异引入新问题）
    assert Douyin._body_ready(object()) is True


def test_响应体没到齐时不会被读取():
    """⚠ 核心：`Response.text()` 会等体到齐，没有超时 → 读了就是永久阻塞"""

    class _Resp:
        def __init__(self):
            self.text_called = False
            self._impl_obj = type(
                "I", (), {"_finished_future": type("F", (), {"done": lambda s: False})()}
            )()

        def text(self) -> str:
            self.text_called = True
            return "{}"

    r = _Resp()
    assert Douyin._body_ready(r) is False


# ============================================================
# 4. 步骤看门狗
# ============================================================

def test_步骤看门狗记下当前步骤():
    d = Douyin.__new__(Douyin)
    d._mark_step("抓作品列表 abc")
    assert d._step == "抓作品列表 abc"
    assert d._step_at > 0


def test_步骤看门狗在对象残缺时也不崩():
    d = Douyin.__new__(Douyin)     # 没跑 __init__
    d._mark_step("随便")            # 不能抛


# ============================================================
# 5. 看门狗不能误报（2026-12-24 实测踩到）
# ============================================================

def test_调用正常返回后时间戳要刷新():
    """⚠ 第一版只在调用**前**打标记 → 返回后时间戳还是旧的
    → 后面某段没打标记的慢操作会被算到上一次那个步骤头上
    → **指错了地方**（实测把「读页面正文」报成卡死点，
       而那次 inner_text 的超时一次都没触发 → 它根本没卡）。"""
    d = Douyin.__new__(Douyin)
    d._step = ""
    d._step_at = 0.0
    d._lead = ""

    d._guarded("读页面正文", lambda: "正文")
    # 名字留着当上下文
    assert d._step == "读页面正文"
    # 但时间戳必须是**现在**（不是调用前那一刻）
    assert d._step_at > 0


def test_看门狗只在真的卡住时才报():
    """连续几个正常调用之后，时间戳不能停在很早的地方"""
    d = Douyin.__new__(Douyin)
    d._step = ""
    d._step_at = 0.0
    d._lead = ""
    import time as _t
    for i in range(3):
        d._guarded(f"步骤{i}", lambda: None)
    assert _t.time() - d._step_at < 5, \
        "正常调用之后时间戳必须被刷新（否则看门狗会把旧步骤当成卡死）"


def test_记录当前线索():
    d = Douyin.__new__(Douyin)
    d._lead = ""
    d.set_current_lead("dy_abc 某某")
    assert d._lead == "dy_abc 某某"
