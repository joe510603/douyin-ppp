"""**私信「输入框没渲染」的失败分类**（2026-12-24）

问题
----
今天私信失败 26 次，**全部**是同一句报错：

    私信输入框没渲染出来（无头模式下常见，必须用有头模式跑）

这条报错把**两种完全不同**的情况混成了一种：

1. **我们环境的错**：页面没渲染出私信编辑器 → 换有头模式可能就好了
2. **对方的错**：对方是**私密账号** → 私信永远发不出去，换任何模式都没用

分类错的后果很具体
-----------------
第 2 种被当成第 1 种 → 分类成 ``DM_FAIL_ENV`` → **退回队列等重试**
→ 同一个私密账号被反复重试（实测一天 26 次失败全是这一种），
白花时间、加重风控，而它**永远发不出去**。

而且这个误判方向是**危险**的：真正的环境问题（验证码中间页那种）
会被当成「对方的问题」→ 不停手、不告警 → 变成静默失效。

证据
----
截图 ``data/outreach_shots/no_dm_input_20261224_133636.png``：
页面正中就是「**私密账号** / 发起关注请求，通过后即可查看该账号内容」，
右侧弹出的是消息面板 —— 点「私信」后**没有打开会话**，
所以输入框根本不会出现。

修法
----
``open_dm`` 在「输入框没渲染」这个分支上**用已经判出来的**
``self.is_private_account``（主页上就判过了）→
私密账号归类为 ``DM_FAIL_TARGET``（对方侧，跳过，不停手），
其余仍归 ``DM_FAIL_ENV``（我们侧，退回重试）。
"""

from __future__ import annotations

import pathlib
import sys

import pytest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from src.outreach.douyin_api import (  # noqa: E402
    DM_FAIL_ENV,
    DM_FAIL_TARGET,
    Douyin,
)


def _make_dy(private: bool) -> Douyin:
    """造一个不带浏览器的 Douyin，只测分类分支"""
    dy = Douyin.__new__(Douyin)
    dy.log = lambda *a, **k: None
    dy.page = None
    dy.profile_dir = ""
    dy.is_private_account = private
    dy._step = ""
    dy._step_at = 0.0
    dy._lead = ""
    dy._rescued = False
    dy._idle_until = 0.0
    dy._idle_reason = ""
    dy._last_report_at = 0.0
    dy._shot = lambda name: None      # type: ignore[method-assign]
    return dy


def test_私密账号的输入框失败要归类为对方侧():
    """私密账号 → DM_FAIL_TARGET（对方侧，跳过，不停手）"""
    dy = _make_dy(private=True)
    el, why, kind = dy._classify_dm_input_failure()
    assert el is None
    assert kind == DM_FAIL_TARGET, (
        f"私密账号被归类成 {kind} → 会被退回队列反复重试"
        f"（实测一天 26 次全是这一种）"
    )
    assert "私密账号" in why


def test_非私密账号的输入框失败仍归类为环境侧():
    """真·环境问题（无头模式等）→ DM_FAIL_ENV（退回重试，不能丢）"""
    dy = _make_dy(private=False)
    el, why, kind = dy._classify_dm_input_failure()
    assert el is None
    assert kind == DM_FAIL_ENV, (
        f"真环境问题被归类成 {kind} → 会被当成「对方关了私信」直接跳过 → 静默丢线索"
    )


def test_私密账号的判据用的是页面正文():
    """判据必须是「主页上有『私密账号』这四个字」，不能是别的"""
    src = (ROOT / "src" / "outreach" / "douyin_api.py").read_text(encoding="utf-8")
    assert '"私密账号" in body' in src, "私密账号判据被改了"
    # ⚠ 只看**可执行代码**，不能连注释一起判：
    #   注释里本来就有一句「页面上的『私密作品』是另一回事」，
    #   那是在解释**不**要把私密作品当成私密账号。
    seg = src.split("def detect_private_account")[1].split("def _classify_dm_input_failure")[0]
    code_lines = [
        ln for ln in seg.splitlines()
        if ln.strip() and not ln.strip().startswith("#")
    ]
    code = "\n".join(code_lines)
    # 去掉 docstring 再看剩下的逻辑
    logic = code.split('"""')[-1] if '"""' in code else code
    assert "私密作品" not in logic, (
        "把「私密作品」当成「私密账号」了 —— 那是两回事，会误判一批人"
    )


def test_分类方法必须存在():
    """open_dm 的输入框分支必须走这个分类方法"""
    dy = _make_dy(private=True)
    assert hasattr(dy, "_classify_dm_input_failure")


def test_源码头失败分支必须调用分类方法():
    """静态护栏：防止有人把分类判断删掉、退回成一刀切的 env_issue"""
    src = (ROOT / "src" / "outreach" / "douyin_api.py").read_text(encoding="utf-8")
    open_dm_part = src.split("def open_dm")[1].split("def send_dm")[0]
    assert "_classify_dm_input_failure" in open_dm_part, (
        "open_dm 的输入框失败分支没走分类方法 → 又会一刀切"
    )


@pytest.mark.parametrize("kind_target,kind_env", [(DM_FAIL_TARGET, DM_FAIL_ENV)])
def test_两种分类互不相同(kind_target, kind_env):
    """护栏：两个分类不能是同一个值（那等于没分类）"""
    assert kind_target != kind_env
