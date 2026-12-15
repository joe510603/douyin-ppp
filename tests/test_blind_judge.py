"""检测盲态判定（2026-12-15）

背景
----
12-15 检测器 17 个监控账号里 16 个被降级，但**一声不吭**：
旧逻辑是 ``if rendered > 0: return`` —— 只要有 1 个账号看得见就当没事。

后果：
  · 看不见的门店 → 检测不到在播 → **采集器不启动** → 那些弹幕全丢
  · 日志上照样有「检测到直播」，看着一切正常
  · 提前 return 还让**自愈（重建 profile 副本）也不跑** → 降级不解除
"""

from __future__ import annotations

from app import _judge_blind


def test_全部看不见算盲():
    assert _judge_blind(rendered=0, degraded=0, verify=0) == (True, "unknown")
    assert _judge_blind(rendered=0, degraded=16, verify=0) == (True, "degraded")
    assert _judge_blind(rendered=0, degraded=0, verify=16) == (True, "verify")


def test_全都看得见不算盲():
    assert _judge_blind(rendered=17, degraded=0, verify=0) == (False, "")


def test_只有一个看不见不算盲():
    """1 个可能是偶发抖动（限流按 profile 目录记），别乱报"""
    assert _judge_blind(rendered=16, degraded=1, verify=0) == (False, "")


def test_半瞎也算盲():
    """核心修复：还有账号看得见，但 ≥2 个降级 → 算故障"""
    assert _judge_blind(rendered=1, degraded=16, verify=0) == (True, "partial")
    assert _judge_blind(rendered=15, degraded=2, verify=0) == (True, "partial")


def test_半盲里同时有验证和降级也算盲():
    assert _judge_blind(rendered=3, degraded=1, verify=1) == (True, "partial")


def test_验证优先于降级():
    """两种都有时，报「验证」——验证要人工过，更致命"""
    assert _judge_blind(rendered=0, degraded=5, verify=3) == (True, "verify")
