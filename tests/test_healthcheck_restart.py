"""**健康检查的「重启服务」曾经是假的**（2026-12-24 实测）

现场
----
12-23 22:08 批量触达卡住 3.5 小时零告警（另一条线修）。
补上「批量卡住 → 告警 → 重启」这条闭环后做端到端实测：

    伪造 batch_stalled=1 → 跑健康检查
    → 日志打「🔧 因「批量触达卡住」重启服务」
    → **主程序 PID 纹丝不动**（76167 → 76167）

根因
----
``launchctl kickstart <job>``（**不带 -k**）对**已经在运行**的 job
**什么都不做** —— 只有 job 没在跑时它才起作用。
而健康检查重启的恰恰是「服务活着、但触达卡住」的情况 → 永远无效。

⚠ 也不能改成 `kickstart -k`：
   那会给守护脚本发 SIGTERM → 它 trap 里 ``exit 0`` →
   plist 的 ``KeepAlive{SuccessfulExit: false}`` 判成「正常退出」→
   **launchd 不再拉起** → 服务彻底停掉（比不重启更糟）。

✅ 正确做法：**只杀主程序**（卡住的是它里面的浏览器线程 / 触达 worker），
   让守护脚本的守护循环在十几秒内把它拉起来；
   守护脚本自己也不在了 → 再升级成打死守护脚本（SIGKILL → 非零退出 → launchd 拉起）。

这些脚本不在 git 里（``~/bin/*.sh``），
所以这里用「文件不存在就跳过」的方式留一道护栏。
"""

from __future__ import annotations

import pathlib
import re

import pytest

HEALTHCHECK = pathlib.Path.home() / "bin" / "healthcheck-douyin.sh"


def _script() -> str:
    return HEALTHCHECK.read_text(encoding="utf-8")


def _code_only(src: str) -> str:
    """去掉注释行 —— 注释里可以自由讨论这些命令（甚至引用它们当反面教材）"""
    return "\n".join(
        line for line in src.splitlines()
        if not line.lstrip().startswith("#")
    )


def _func_body(src: str, name: str) -> str:
    """取出 ``name() { ... }`` 的函数体"""
    m = re.search(rf"^{name}\(\)\s*\{{", src, re.M)
    assert m, f"脚本里找不到函数 {name}"
    start = m.end()
    depth = 1
    i = start
    while i < len(src) and depth:
        if src[i] == "{":
            depth += 1
        elif src[i] == "}":
            depth -= 1
        i += 1
    return src[start:i - 1]


pytestmark = pytest.mark.skipif(
    not HEALTHCHECK.exists(),
    reason="这台机器上没有 ~/bin/healthcheck-douyin.sh（运维脚本不在 git 里）",
)


def test_脚本语法没坏():
    """最起码：能被 bash 解析"""
    import subprocess

    r = subprocess.run(["bash", "-n", str(HEALTHCHECK)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_不许用_kickstart_k():
    """⚠ `kickstart -k` 会让守护脚本 exit 0 → plist 不再拉起 → 服务彻底停掉"""
    assert "kickstart -k" not in _code_only(_script()), \
        "脚本里出现了 `launchctl kickstart -k`：守护脚本 trap 里 exit 0，" \
        "plist 的 KeepAlive{SuccessfulExit:false} 判成正常退出 → 不再拉起"


def test_touch_restart必须真的杀掉主程序():
    """原来的写法：只 kickstart（不带 -k）→ 对已运行的 job 什么都不会做"""
    body = _code_only(_func_body(_script(), "touch_restart"))
    assert re.search(r'kill\s+"?\$APP_PID', body), \
        "touch_restart 必须在杀主程序（只 kickstart 不会重启已运行的 job）"
    assert "launchctl kickstart" not in body, \
        "touch_restart 里不该直接 kickstart（对已运行的 job 无效）"


def test_touch_restart必须等主程序真的回来():
    """光 kill 不算「重启成功」→ 得确认新进程起来了"""
    body = _func_body(_script(), "touch_restart")
    assert "is_port_listening" in body or "lsof -ti :$APP_PORT" in body, \
        "touch_restart 必须确认主程序重新监听了端口"


def test_有_restart_job_做整job级别的兜底():
    """守护脚本自己也不在 → 要有升级路径"""
    src = _script()
    assert "restart_job()" in src
    body = _func_body(src, "restart_job")
    assert "kill -9" in body, \
        "restart_job 要能打死守护脚本（SIGKILL → 非零退出 → launchd 重新拉起）"


def test_批量卡住字段名和应用里写的一致():
    """应用写 health 文件、健康检查读 health 文件 —— 字段名必须对得上"""
    src = _script()
    assert "batch_stalled" in src, "健康检查没读 batch_stalled 字段"

    import app as app_mod

    keys = set(app_mod._compute_outreach_health(
        queued=1, since_success=0, in_progress=0, waiting_human=False,
        stall_minutes=30, batch_running=True, batch_since_progress=0,
    ).keys())
    assert "batch_stalled" in keys
    assert "batch_running" in keys
    assert "batch_since_progress_seconds" in keys
