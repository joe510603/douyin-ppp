"""值得立刻知道的两件事 —— 飞书群机器人告警

1. **拿到新电话**（橙色卡片 + @）
   客户主动留了联系方式 —— 弹幕里说的，或个人简介里写的。
   这是**最值钱**的一类线索：销售能马上打过去，不用等系统慢慢触达。

2. **今天有弹幕却一条线索都没有**（红色卡片 + @）
   采集/判定链路坏了，而且是**无声无息**的坏。

为什么都走「告警群」（``notify.risk_webhook_url``）
------------------------------------------------
那个群已经验证过两件事（都是实测踩出来的）：
  · **群消息会推手机**，飞书私聊会话**不产生推送**（消息发得出去，人就是不知道）
  · ``<at user_id="ou_xxx">`` 会触发强提醒（红点 + 横幅），普通群消息很容易被刷过去

所以「要提醒我」= 告警群发卡片 + @ 你。
"""

from __future__ import annotations

import re
from typing import Optional

from ..utils.logger import get_logger

log = get_logger("alerts")


def _risk_notifier(config=None):
    """取「告警群」的通知器（不是新线索推送那个 webhook）"""
    from .feishu import FeishuNotifier

    if config is None:
        from ..config import get_config
        config = get_config()
    n = config.notify
    if not (getattr(n, "risk_webhook_enabled", False)
            and (getattr(n, "risk_webhook_url", "") or "").strip()):
        return None
    return FeishuNotifier(
        webhook_url=n.risk_webhook_url,
        secret=getattr(n, "risk_webhook_secret", "") or "",
    )


def _at_open_id(config=None) -> str:
    if config is None:
        from ..config import get_config
        config = get_config()
    return (getattr(config.notify, "risk_at_open_id", "") or "").strip()


def _card(template: str, title: str, body_lines: list[str], at_open_id: str,
          at_text: str) -> dict:
    elements: list[dict] = [{
        "tag": "div",
        "text": {"tag": "lark_md", "content": "\n".join(body_lines)},
    }]
    if at_open_id:
        elements.append({"tag": "hr"})
        elements.append({
            "tag": "div",
            "text": {
                "tag": "lark_md",
                "content": f'<at user_id="{at_open_id}">{at_text}</at>',
            },
        })
    return {
        "config": {"wide_screen_mode": True},
        "header": {
            "template": template,
            "title": {"tag": "plain_text", "content": title},
        },
        "elements": elements,
    }


# ============================================================
# 1. 新电话
# ============================================================

_PHONE_RE = re.compile(r"(1\d{10})")


def extract_phone_number(contact_value: str) -> str:
    """从 contact_value（可能是「电话 138xxx」「微信 abc 电话 138xxx」）里取出手机号

    取不到就返回空 —— 拿不到号码就别发通知（发个空电话更糟）。
    """
    m = _PHONE_RE.search(str(contact_value or ""))
    return m.group(1) if m else ""


async def notify_new_phone(
    phone: str,
    nickname: str = "",
    display_id: str = "",
    intent_level: str = "",
    source: str = "",
    comment: str = "",
    at_open_id: str = "",
) -> tuple[bool, str]:
    """拿到新电话 → 告警群橙色卡片 + @

    Args:
        phone: 手机号（纯数字）
        source: 这个电话是从哪来的（「弹幕」/「主页简介」）
        comment: 客户当时说的原话（让人能判断是不是真客户）
    """
    phone = (phone or "").strip()
    if not phone:
        return False, "没有手机号"
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        lines = [
            f"**📞 {phone}**",
            f"**客户**：{nickname or '匿名'}（抖音号 {display_id or '无'}）",
        ]
        if intent_level:
            lines.append(f"**意向**：{intent_level}")
        if source:
            lines.append(f"**来源**：{source}")
        if comment:
            lines.append(f"**原话**：{comment[:80]}")
        lines.append("")
        lines.append("客户主动留了电话，**可以马上打过去**。")
        card = _card(
            "orange",
            "📞 拿到新电话了",
            lines,
            at_open_id,
            "这个电话是新拿到的",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.error(f"新电话通知失败: {e}")
        return False, str(e)


# ============================================================
# 2. 今天有弹幕却一条线索都没有
# ============================================================

async def notify_no_leads_today(
    chat_count: int,
    min_chats: int = 30,
    at_open_id: str = "",
) -> tuple[bool, str]:
    """「今天有弹幕但一条线索都没有」→ 告警群红色卡片 + @

    这个告警的由来（2026-12-10 实测）：
    12-08 11:04 起，采集器里一个未定义的方法让**每一条聊天弹幕**处理时抛异常，
    被 except 吞掉 → 弹幕不入库 → 不建线索 → 飞书表里空空如也。
    日志里有 ERROR，但**没人看** → 静默丢了两天半、1703 条弹幕。

    判据不是「今天线索数为 0」，而是「**今天有聊天弹幕、却一条线索都没有**」——
    晚上不开播、没人说话是正常的，不该报警。
    """
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        card = _card(
            "red",
            "🚨 今天有弹幕，却一条线索都没有",
            [
                f"今天已经收到 **{chat_count}** 条聊天弹幕（阈值 {min_chats} 条），"
                f"但**一条线索都没建出来**。",
                "",
                "正常情况下这个数量至少该出几条线索。"
                "如果弹幕都是真的、也都在聊车，那说明**判定或入库这一段坏了**。",
                "",
                "⚠️ 这种故障是**无声的**：日志里有 ERROR，但线索表和飞书表都只是「空」，"
                "不主动查就发现不了。",
                "",
                "怎么办：\n"
                "1. 我会去看日志确认（采集链路抛异常 / 判定口径变了 / 抓错直播间）\n"
                "2. 在修好之前，**今天的线索基本是漏掉的**，不是「今天没人问」",
            ],
            at_open_id,
            "今天的线索可能正在丢，请看一下",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.error(f"零线索告警发送失败: {e}")
        return False, str(e)


# ============================================================
# 3. 看门狗自己瞎了
# ============================================================

async def notify_watchdog_blind(
    fail_count: int,
    error: str = "",
    at_open_id: str = "",
) -> tuple[bool, str]:
    """看门狗连续查库失败 → 告警群红色卡片 + @

    为什么要专门报这个：
    看门狗是**用来发现故障的**。它自己要是坏了却一声不吭，
    那就是「专门用来发现故障的东西，自己坏了也不吭声」——
    跟 12-08 那次（异常被 except 吞掉、静默丢两天半）是同一类错，
    而且更隐蔽：那时候至少还有 ERROR 日志，这回连日志都是「一切正常」。

    所以：查库失败**不能**被当成「今天没弹幕」。
    """
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        lines = [
            f"「今天有弹幕却 0 线索」看门狗已经**连续 {fail_count} 次查不到数据**"
            f"（约 {fail_count * 10} 分钟）。",
            "",
            "**这意味着现在的线索情况是看不见的** —— "
            "如果采集链路正好也坏了，我不会告诉你。",
        ]
        if error:
            lines.append("")
            lines.append(f"最后一次报错：`{error[:200]}`")
        lines.append("")
        lines.append(
            "我会去看数据库连接和日志，修好后会发绿色卡片告诉你恢复。\n"
            "（这个告警本身是**独立**的：它坏了说明「查线索」这件事已经不可信了，"
            "比「今天 0 线索」更严重）"
        )
        card = _card(
            "red",
            "🚨 看门狗自己瞎了：现在看不到线索情况",
            lines,
            at_open_id,
            "看门狗查不到数据，请看一下",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.error(f"看门狗失效告警发送失败: {e}")
        return False, str(e)


# ============================================================
# 4. 写库被锁（数据进不去）
# ============================================================

async def notify_db_locked(
    fail_count: int,
    error: str = "",
    at_open_id: str = "",
) -> tuple[bool, str]:
    """连续写库失败（database is locked）→ 告警群红色卡片 + @

    2026-12-14 实测的故障：写库连续 6 小时失败，
    **弹幕一条都进不了库**，但服务活着、网页正常、弹幕还在收
    —— 外面完全看不出异常，只有「今天一条线索都没有」能发现。

    所以这类故障必须自己喊出来。
    """
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        lines = [
            f"**数据库写不进去了**：连续 {fail_count} 次刷写失败"
            f"（大约 {fail_count * 5} 分钟）。",
            "",
            "**这段时间收到的弹幕一条都存不下来** —— "
            "线索表是空的，但直播间的弹幕其实一直在进。",
            "",
            "⚠️ 这种故障是**无声的**：服务进程活着、网页能打开、"
            "弹幕还在收，只有查库才知道数据根本没落盘。",
        ]
        if error:
            lines.append("")
            lines.append(f"最后一次报错：`{error[:200]}`")
        lines.append("")
        lines.append(
            "我已经自动重建了数据库连接并重试。\n"
            "如果还在报，我会继续重试并告诉你；这段时间的弹幕会补写进来。"
        )
        card = _card(
            "red",
            "🚨 数据库写不进去了：弹幕收得到，存不下来",
            lines,
            at_open_id,
            "数据正在丢，请看一下",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.error(f"写库失败告警发送失败: {e}")
        return False, str(e)


# ============================================================
# 5. 弹幕在收，但一条都没进库
# ============================================================

async def notify_ingest_stalled(
    received: int,
    minutes: int = 10,
    at_open_id: str = "",
) -> tuple[bool, str]:
    """「弹幕在收，但一条都没进库」→ 告警群红色卡片 + @

    为什么单独报这个（2026-12-14 实测）
    ----------------------------------
    之前那个「今天有弹幕却 0 线索」告警的判据是
    「今天聊天弹幕 ≥ 30 条 且 线索 = 0」
    —— **一条弹幕都没进来时它永远不会报警**，
    恰恰「完全没数据」是最严重的情况，却被判据挡在门外。

    这个新判据精确得多：
      · 采集器还活着，而且**确实收到了聊天消息**
      · 但同一段时间**入库 0 条**
    → 卡在「收到 → 入库」这一段（写库失败 / 判定链路挂了）。
    """
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        lines = [
            f"最近 **{minutes} 分钟**收到了 **{received}** 条聊天消息，"
            f"但**一条都没进库**。",
            "",
            "也就是说：**直播间的弹幕一直在进，但系统一条都没存下来**。",
            "",
            "⚠️ 这跟「没人问车」是两回事 —— 是**入库这一段坏了**。",
            "在这段时间里看到的「今天 0 线索」，不是真的没人问，是数据没落盘。",
            "",
            "我会去看日志（写库失败 / 判定链路异常），修好后会告诉你。",
        ]
        card = _card(
            "red",
            "🚨 弹幕在收，但一条都没进库",
            lines,
            at_open_id,
            "数据正在丢，请看一下",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.error(f"入库停滞告警发送失败: {e}")
        return False, str(e)


# ============================================================
# 6. 触达通道卡住（队列有货，但一条都发不出去）
# ============================================================

async def notify_outreach_batch_stalled(
    stuck_minutes: int = 0,
    current: str = "",
    at_open_id: str = "",
) -> tuple[bool, str]:
    """**批量触达**这一轮卡住了 → 告警群红色卡片 + @

    2026-12-23 实测：22:08 有一条线索的浏览器请求不返回 →
    批量那一轮是**串行**的 → 整轮停在那条上不动 →
    **3.5 小时一条都没发出去**，而两个已有的判据都看不出来
    （那一轮压根没跑完；即时通道又被「已有触达任务在跑」一直刷新时间戳）。
    """
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        lines = [
            f"**批量触达卡住了**：这一轮已经 **{max(1, int(stuck_minutes))} 分钟**"
            "没有进展，一条都没发出去。",
            "",
            "⚠️ 批量那一轮是**串行**的 —— 有一条线索卡住，整轮就停在那儿。",
        ]
        if current:
            lines.append("")
            lines.append(f"卡在：`{current}`")
        lines.append("")
        lines.append(
            "独立健康检查会**重启服务**（重启能杀掉卡死的浏览器线程），"
            "卡住的线索会自动退回队列（没丢）。"
        )
        card = _card(
            "red",
            "🚨 批量触达卡住了：一轮卡住，整批都不动了",
            lines,
            at_open_id,
            "批量停了，请看一下",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.opt(exception=True).error(f"批量触达卡住告警发送失败: {e}")
        return False, str(e)


async def notify_outreach_session_blocked(
    reason: str = "",
    wait_minutes: int = 0,
    queued: int = 0,
    at_open_id: str = "",
) -> tuple[bool, str]:
    """触达**通道**坏了（不是某一条线索的问题）→ 告警群橙色卡片 + @

    2026-12-23 实测的故障：12:55 一次浏览器启动失败 → Playwright 实例泄漏
    → 之后**每一条**线索都撞「Sync API inside the asyncio loop」
    → 通道死了 **9 小时**，一条留言都没发出去，
    而飞书表上今天的新线索全是「待触达」，**没有人知道为什么**。

    这类故障必须自己喊出来（用户原话：故障必须主动告知）。
    """
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        lines = [
            "**触达通道暂时用不了**（不是某一条线索的问题，是通道/平台的问题）。",
            "",
            f"新线索会**先排队等着**，通道恢复后自动接着发；"
            f"大约 **{max(1, int(wait_minutes))} 分钟**后再试一轮。",
        ]
        if queued:
            lines.append("")
            lines.append(f"当前队列里排着 **{queued}** 条线索，一条都没丢。")
        if reason:
            lines.append("")
            lines.append(f"原因：`{str(reason)[:200]}`")
        lines.append("")
        lines.append(
            "如果一直不好：换个网络（手机热点）往往立刻恢复；"
            "也可以让我重启服务（会清掉卡死的浏览器线程）。"
        )
        card = _card(
            "orange",
            "⚠️ 触达通道暂时用不了，新线索在排队等它恢复",
            lines,
            at_open_id,
            "触达暂停了，请看一下",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.opt(exception=True).error(f"通道故障告警发送失败: {e}")
        return False, str(e)


async def notify_outreach_given_up(
    display_id: str = "",
    reason: str = "",
    at_open_id: str = "",
) -> tuple[bool, str]:
    """一条线索**彻底没触达出去** → 告警群卡片 + @

    为什么不能只在日志里说一句（2026-12-23）：
    放弃之后这条线索就停在「待触达」了 ——
    用户在飞书表上只看到「未触达」，不知道为什么、也没人告诉他。
    """
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        lines = [
            f"有一条线索**重试 3 次都没发出去**，已经放弃即时触达。",
            "",
            f"抖音号：`{display_id}`",
        ]
        if reason:
            lines.append("")
            lines.append(f"原因：`{str(reason)[:200]}`")
        lines.append("")
        lines.append(
            "⚠️ 它**没有丢**：还在待触达队列里（飞书表上显示「未触达」），"
            "批量触达时会再轮到它。"
        )
        card = _card(
            "orange",
            "⚠️ 有一条线索没触达出去",
            lines,
            at_open_id,
            "这条没发出去",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.opt(exception=True).error(f"放弃线索告警发送失败: {e}")
        return False, str(e)


async def notify_outreach_stalled(
    queued: int,
    since_last_seconds: int = 0,
    stuck_leads: int = 0,
    last_lead: str = "",
    last_error: str = "",
    at_open_id: str = "",
) -> tuple[bool, str]:
    """即时触达通道卡住 → 告警群红色卡片 + @

    2026-12-22 实测的故障：12-16 19:55 有一条线索卡在「搜人」那一步
    （浏览器请求没返回），而消费者是**串行**的 → 这一条挂住，
    后面 339 条全堵在队列里，**整整 6 天一条也没发出去**。

    而外面完全看不出异常：
      · 服务进程活着、网页能打开
      · 健康检查只看端口 → 端口通着
      · 网页上「即时触达：运行中」→ 看着像好的
      · 队列满了也只是「丢最老的一条」，没人喊

    所以这类故障必须自己喊出来（用户原话：故障必须主动告知）。
    """
    try:
        notifier = _risk_notifier()
        if notifier is None:
            return False, "没配告警群 webhook"
        if not at_open_id:
            at_open_id = _at_open_id()
        mins = max(1, int(since_last_seconds // 60))
        lines = [
            f"**触达通道卡住了**：队列里排着 **{queued}** 条线索，"
            f"但**已经 {mins} 分钟一条都没发出去**。",
            "",
            "也就是说：线索一直在进池子，但**一条留言/私信都没发出去**。",
            "",
            "⚠️ 这类故障是**无声的**：服务活着、网页正常、"
            "「运行中」也照常显示，只有看队列才知道早就不动了。",
        ]
        if last_lead:
            lines.append("")
            lines.append(f"卡在处理：`{last_lead}`")
        if stuck_leads:
            lines.append("")
            lines.append(
                f"有 **{stuck_leads}** 条线索卡在「搜索中/已定位」，"
                "我已经把它们退回队列（没丢）。"
            )
        if last_error:
            lines.append("")
            lines.append(f"最后一次错误：`{last_error[:200]}`")
        lines.append("")
        lines.append(
            "我已经加了硬超时（单条卡死不再拖垮整条通道）和自动复位，"
            "会自己恢复；如果还不行，我会继续报。"
        )
        card = _card(
            "red",
            "🚨 触达通道卡住了：队列有货，一条都没发出去",
            lines,
            at_open_id,
            "触达停了，请看一下",
        )
        return await notifier.send_card(card)
    except Exception as e:
        log.error(f"触达停滞告警发送失败: {e}")
        return False, str(e)
