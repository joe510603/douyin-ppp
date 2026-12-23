"""新线索即时触达 —— 新进线索一进来就发，不等批量轮询

用户要求（2026-11-18）
----------------------
「新加一个功能，新进线索自动触达，开启后，有新的符合要求的抖音号进来，
就立刻触达，其他的抖音号不管，这样既可以提高回复的概率，
也可以不用集中去触达。」

和 ``auto_mode`` 的分工
----------------------
``auto_mode`` 是**批量轮询**：一轮一批（配置 30 条），轮与轮之间还有换手间隙。
新线索要等当前轮跑到它，或者等下一轮 —— 转化窗口就过了。

本模块是**事件驱动**：线索一落库就入队，后台消费，一轮到就发。
两者共用同一套风控机制，但**互不依赖** —— ``auto_mode`` 关着也能用本功能。

「其他的抖音号不管」
------------------
只处理**刚进来的那一条**：``runner.run(limit=1, only=[display_id])``。
``only`` 是按抖音号过滤的，所以积压的旧线索一条都不会被卷进来。

⚠ 单条触达必须自己控速（这是本模块最容易踩的坑）
-------------------------------------------------
``worker`` 的自适应间隔是**两条之间**才 sleep 的
（源码里是 ``if idx < len(picked)`` —— 一轮只有一条就不睡）。
即时触达每次只跑一条 → 间隔**不生效** → 新线索密集时会连着发，
等于拿账号硬撞风控。

所以这里自己加最小间隔（``auto_instant_gap_seconds``），
再加一道每小时封顶（``auto_instant_max_per_hour``）。

风控复用
--------
冷却、验证冷却、暂停、每日上限、30 天去重 —— 全部走现有的机制，
一个都不绕过：

* 能不能跑 → ``AutoScheduler.blockers()``（两边同一份判断）
* 撞了验证怎么办 → ``AutoScheduler.note_round_result()``
  （自动暂停 + 飞书红卡，和批量轮询完全一样）
* 每日上限、去重 → ``worker`` 内部本来就判

排队而不是丢
------------
跑不了的时候（正在跑批量轮询 / 冷却中 / 暂停中），
线索**留在队列里等**，不丢。等条件好了再来。
"""

from __future__ import annotations

import asyncio
import time
from typing import Optional

from ..config import get_config
from ..utils.logger import get_logger
from .auto_scheduler import get_auto_scheduler
from .runner import get_outreach_runner

log = get_logger("outreach_instant")

# 队列上限：弹幕潮来的时候不至于把内存撑爆
_QUEUE_MAX = 100
# 同一条线索最多重试几次（免得一条卡死的线索把队列堵死）
_MAX_RETRY = 3

# 「会话级故障」的退避阶梯（秒）
#
# 2026-12-23 实测踩到的坑：会话级故障被当成「这一条线索的问题」处理 →
# 重试 3 次（每次隔 30 秒 = 90 秒）就放弃 → 这条线索从此停在「待触达」，
# 而**通道其实还坏着** → 后面每条新线索都重蹈覆辙。
# 用户看到的现象就是「今天的线索全是待触达，一条都没发出去」。
#
# 所以：会话级故障 → **全通道一起退避**（2 分钟 → 30 分钟封顶），
# 期间新线索在队列里排队等；退避到期自动恢复。
_SESSION_BACKOFF = (120, 240, 480, 960, 1800, 1800, 1800, 1800)
# 同一个会话级故障最多连续退避几次（超过就彻底放弃这条 + 告警）
_SESSION_MAX_BLOCK = len(_SESSION_BACKOFF)


def is_session_level_error(reason: str) -> bool:
    """这个失败是「通道/平台」的问题，还是「这一条线索」的问题？

    会话级（**不是**这条线索的锅）：
      · 会话被平台降级（对照账号也打不开）
      · 浏览器起不来 / profile 被占
      · Playwright 实例泄漏（"Sync API inside the asyncio loop"）
      · 登录失效、撞验证、风控冷却

    单条级（这条线索自己的问题）：搜不到人、没作品、私信额度没了、话术被拦。

    ⚠ 判错的后果不对称：
      把单条级当会话级 → 一条烂线索把整条通道拖住（大家陪它等）；
      把会话级当单条级 → **通道坏了但看不出来**，每条线索 90 秒就被放弃，
      静默停在「待触达」（2026-12-23 实测：通道死了 9 小时没人知道）。
    """
    text = str(reason or "")
    markers = (
        "对照账号也打不开",     # 会话被降级
        "降级",
        "浏览器",              # 浏览器起不来 / profile 被占用
        "asyncio loop",        # Playwright 实例泄漏
        "登录失效",
        "未登录",
        "扫码",
        "验证",
        "限流",
        "风控",
        "冷却",
        "作品列表抓不到",
    )
    return any(m in text for m in markers)


# 批量触达占着浏览器时的「让路」标记
_CONTENTION_MARKER = "已有触达任务在跑"


def is_contention(reason: str) -> bool:
    """这个失败是「排队」，不是故障

    2026-12-24 实测：
    批量触达占着浏览器时（即时触达只能一次一条，两个通道共用同一个浏览器），
    即时触达会拿到「已有触达任务在跑」。这不是通道坏了，也不是这条线索的锅 ——
    就是**排队**。

    ⚠ 以前当成**单条级**失败 → 重试 3 次（90 秒）就放弃
      → 批量跑一轮的那 40 分钟里进来的新线索**全被丢出即时队列**
      （它们还在「待触达」里，但错失了即时触达窗口）。

    ⚠ 但也**不能**当成**会话级**故障 → 会触发全通道退避 + 飞书告警 +
      健康检查「会话级故障 → 重启服务」→
      **反而把正在跑的那一轮批量触达杀掉**（自己打自己，2026-12-24 差点踩）。

    ✅ 正确处理：放回队列、等一会儿再试；**不计入重试次数**
      （这样它永远不会被放弃，也不会刷告警）。
    """
    return _CONTENTION_MARKER in str(reason or "")


# 单条触达的硬超时（秒）
#
# 为什么（2026-12-22 实测）：
# 12-16 19:55 有一条线索卡在「搜人」那一步（浏览器请求没返回），
# 消费者是**串行**的（一次一条）→ 这一条挂住，后面 339 条全堵在队列里，
# 整整 **6 天**一条也没发出去，而且**没有任何告警**：
#   · 健康检查只看端口 → 端口通着
#   · 网页状态显示「运行中」→ 看着像好的
#   · 队列塞满了也只是「丢最老的一条」，没人喊
#
# 超时怎么定：
#   · 正常一条触达 10~60 秒
#   · 撞上「本人操作验证」时 worker 会**合法地**等人来扫码，
#     那段等待由 captcha_wait_minutes 决定（默认 30 分钟）——
#     所以基础超时必须比它大，否则会把「等人工」误判成「卡死」。
#   · 基础 10 分钟；不够时按「等人工的时间 + 5 分钟」算。
_HARD_TIMEOUT_BASE = 600.0

# 队列里超过这个时间的线索不再即时触达（秒）
#
# 「即时触达」的意义是「客户刚问完价、人还在直播间里，这时候回他」——
# 隔了大半天的留言没有意义，还会把风控额度烧光。
#
# ⚠ 跳过的线索**不是丢了**：它还在待触达队列里（pending），
#   要发得靠批量触达（auto_mode，用户自己管）。
_STALE_AFTER = 3600.0


class InstantTrigger:
    """新线索即时触达触发器

    职责：
    1. ``notify()`` —— 线索落库后调用，**非阻塞**入队
    2. ``loop()``   —— 后台消费队列，一条一条发
    """

    def __init__(self) -> None:
        self._queue: asyncio.Queue[str] = asyncio.Queue(maxsize=_QUEUE_MAX)
        self._task: Optional[asyncio.Task] = None
        # 上次真正发出（开始跑）的时间戳 → 算最小间隔
        self._last_sent_at: float = 0.0
        # 上次**跑完**一条的时间戳 → 看门狗判「通道卡住」用
        #（只看 _last_sent_at 不够：一条开始跑、一直不结束，
        #  「距上次」看起来还很新，实际早就卡死了）
        self._last_success_at: float = 0.0
        # **当前正在处理**的那条 + 它开始处理的时间戳
        #
        # 为什么必须单独记：
        #   如果**第一条**就卡死，「上次跑完」永远是 0，
        #   光看它就判不出卡住（12-16 那次就是第一条卡住的）。
        #   「当前这条处理了多久」才是卡死的直接指纹。
        self._in_progress: str = ""
        self._in_progress_at: float = 0.0
        # 入队时刻（抖音号 → 时间戳）→ 恢复后跳过「过期」的线索
        self._enqueued_at: dict[str, float] = {}
        # 最近一小时的发出时间戳 → 算每小时封顶
        self._sent_times: list[float] = []
        # 每条线索的重试次数（没跑成 → 放回队列）
        self._retries: dict[str, int] = {}
        # ---- 会话级退避（2026-12-23 加）----
        #
        # 通道坏了（浏览器起不来 / 平台降级 / 实例泄漏）时，
        # **不能**把每条线索都「重试 3 次就放弃」——
        # 那样每条线索 90 秒就被放弃、静默停在「待触达」，
        # 而通道其实还坏着 → 用户看到的现象是「今天全是待触达」。
        #
        # 现在改成：全通道一起退避（2 分钟 → 30 分钟封顶），
        # 线索在队列里等；退避到期自动恢复；一直不行才告警 + 放弃。
        self._session_error: str = ""
        self._session_blocked_until: float = 0.0
        self._session_blocks: int = 0
        self._session_alert_at: float = 0.0
        # 每条线索「下次可以再试」的时间戳（退避用）
        self._next_at: dict[str, float] = {}
        # 干跑模式下也算「发出」吗？**算** —— 干跑照样发搜索请求，
        # 照样消耗风控额度，所以节流必须一样。
        self.stats: dict = {
            "queued": 0, "sent": 0, "dry": 0, "failed": 0,
            "dropped": 0, "not_found": 0, "waiting": 0,
            "stale": 0, "timeout": 0,
        }
        self.last_error: str = ""
        self.last_lead: str = ""

    # ================================================================
    # 开关 / 状态
    # ================================================================

    @property
    def enabled(self) -> bool:
        o = get_config().outreach
        return bool(o.auto_instant)

    def status(self) -> dict:
        """给页面显示的状态"""
        o = get_config().outreach
        # ⚠ 0 是合法取值（间隔 0 = 不限速；上限 0 = 不封顶），
        #    所以不能用 ``or 默认值`` —— ``0 or 30`` 会把 0 变成 30。
        raw_gap = o.auto_instant_gap_seconds
        gap = 30 if raw_gap is None else int(raw_gap)
        raw_cap = o.auto_instant_max_per_hour
        cap = 20 if raw_cap is None else int(raw_cap)
        since_last = 0.0
        if self._last_sent_at:
            since_last = max(0.0, time.time() - self._last_sent_at)
        # 「距上次**跑完**」—— 通道卡死时这个值会一直涨，
        # 而「距上次开始」看着还是新的（一条卡住的线索会一直占着「开始」）。
        since_success = 0.0
        if self._last_success_at:
            since_success = max(0.0, time.time() - self._last_success_at)
        # 「当前这条处理了多久」—— 卡死的直接指纹（第一条就卡住时
        # 「上次跑完」永远是 0，光看它判不出来）。
        in_progress_seconds = 0.0
        if self._in_progress and self._in_progress_at:
            in_progress_seconds = max(0.0, time.time() - self._in_progress_at)
        return {
            "enabled": self.enabled,
            "configured": bool(o.auto_instant),
            "dry_run": bool(o.auto_instant_dry_run),
            "gap_seconds": gap,
            "max_per_hour": cap,
            "queued": self._queue.qsize(),
            "waiting": self.stats.get("waiting", 0),
            "sent": self.stats.get("sent", 0),
            "dry": self.stats.get("dry", 0),
            "failed": self.stats.get("failed", 0),
            "not_found": self.stats.get("not_found", 0),
            "dropped": self.stats.get("dropped", 0),
            "stale": self.stats.get("stale", 0),
            "timeout": self.stats.get("timeout", 0),
            "last_lead": self.last_lead,
            "since_last_seconds": int(since_last),
            "since_last_success_seconds": int(since_success),
            "in_progress": self._in_progress,
            "in_progress_seconds": int(in_progress_seconds),
            # ---- 会话级退避（2026-12-23）----
            # 「通道坏了，在等它恢复」——网页上要能看出来，
            # 否则又是一句「运行中」骗人。
            "session_error": self._session_error,
            "session_blocked_seconds": int(
                max(0.0, self._session_blocked_until - time.time())),
            "running": bool(self._task and not self._task.done()),
            "last_error": self.last_error,
        }

    # ================================================================
    # 入队
    # ================================================================

    def notify(self, lead: dict) -> bool:
        """有新线索进来了 → 排进即时触达队列（非阻塞）

        Args:
            lead: 线索 dict（至少要有 ``display_id``）

        Returns:
            True = 入队成功；False = 没入队（开关没开 / 没有抖音号 / 队列满了）
        """
        if not self.enabled:
            return False
        did = str((lead or {}).get("display_id") or "").strip()
        if not did:
            # 没抖音号就搜不到人，触达不了
            return False
        try:
            self._queue.put_nowait(did)
        except asyncio.QueueFull:
            # 队列满了 → 丢最老的一条，保新的
            # （新线索的价值更高，而且老的那条还在待触达队列里，没丢）
            try:
                self._queue.get_nowait()
                self._queue.task_done()
                self.stats["dropped"] = self.stats.get("dropped", 0) + 1
            except Exception:
                pass
            try:
                self._queue.put_nowait(did)
            except Exception:
                self.last_error = "即时触达队列已满，这条没能入队"
                log.warning(f"⚠️ {self.last_error}")
                return False
        self.stats["queued"] = self.stats.get("queued", 0) + 1
        self._enqueued_at[did] = time.time()
        log.info(f"⚡ 新线索入队（即时触达）：{did}")
        return True

    # ================================================================
    # 生命周期
    # ================================================================

    async def start(self) -> None:
        if self._task and not self._task.done():
            return
        self._task = asyncio.create_task(self.loop(), name="instant-outreach")
        log.info("⚡ 即时触达通道已启动")

    async def stop(self) -> None:
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        log.info("⚡ 即时触达通道已停止")

    # ================================================================
    # 消费
    # ================================================================

    async def loop(self) -> None:
        """后台消费队列

        一次一条，串行 —— 触达本来就不该并发（同一个浏览器、同一套风控）。
        """
        while True:
            try:
                did = await self._queue.get()
            except asyncio.CancelledError:
                log.info("⚡ 即时触达通道已停止")
                raise
            try:
                # ---- 过期的不再发（2026-12-22 加）----
                #
                # 通道卡住 6 天后恢复时，队列里全是几小时前的线索。
                # 「即时触达」的价值是**当场**回他；隔天的留言没意义，
                # 而且 100 条连着发会把风控额度一次烧光。
                #
                # ⚠ 跳过 ≠ 丢数据：这些线索还在待触达队列里（pending），
                #   要发得靠批量触达（auto_mode，用户自己管）。
                enq = self._enqueued_at.pop(did, 0.0)
                age = time.time() - enq if enq else 0.0
                if enq and age > self._stale_after():
                    self.stats["stale"] = self.stats.get("stale", 0) + 1
                    log.info(
                        f"⚡ 跳过 {int(age // 60)} 分钟前入队的线索：{did}"
                        f"（它还在待触达队列里，没丢）"
                    )
                    continue

                # ---- 退避：还没到重试时间 → 先放回队尾（2026-12-23）----
                #
                # 会话级故障时，线索不能「重试 3 次就放弃」——
                # 那样它会静默停在「待触达」，而通道还坏着。
                # 现在退避到点自动再试，线索一直在队列里等着。
                wait = self._retry_after(did)
                if wait > 0:
                    try:
                        self._queue.put_nowait(did)
                    except asyncio.QueueFull:
                        pass
                    self.last_error = (
                        f"{did} 等通道恢复（还有 {int(wait // 60) + 1} 分钟）"
                        f"：{self._session_error or '通道暂时不可用'}"
                    )
                    await asyncio.sleep(min(wait, 30))
                    continue

                await self._process(did)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self.last_error = f"{type(e).__name__}: {e}"
                log.opt(exception=True).error(f"⚡ 即时触达异常：{e}")
            finally:
                try:
                    self._queue.task_done()
                except Exception:
                    pass

    async def _process(self, did: str) -> None:
        """处理一条新线索：等条件满足 → 发 → 记账"""
        scheduler = get_auto_scheduler()
        runner = get_outreach_runner()
        o = get_config().outreach

        # ---- 1. 等到能跑 ----
        while True:
            if not self.enabled:
                # 开关被关了 → 这条不发了（它还在待触达队列里，不会丢）
                self.last_error = "即时触达开关已关闭"
                return

            blockers = scheduler.blockers(ignore_auto_mode=True)
            if blockers:
                # 跑不了 → 等一等再看，别丢
                self.last_error = blockers[0]
                self.stats["waiting"] = self._queue.qsize() + 1
                await asyncio.sleep(self._wait_seconds(blockers))
                continue

            # 每日上限（worker 内部也会判，这里先挡一层，别白跑）
            try:
                sent_today = int(runner.sent_today() or 0)
            except Exception:
                sent_today = 0
            # ⚠️ daily_limit = 0 表示**不限**（2026-11-27 用户要求）
            #   原来写的是 `int(o.daily_limit or 0)`，daily_limit=0 时算出 0，
            #   而 `sent_today >= 0` 永远成立 → 即时触达会**一条都发不出去**。
            daily_limit = int(o.daily_limit if o.daily_limit is not None else 0)
            if daily_limit > 0 and sent_today >= daily_limit:
                self.last_error = f"今日已发满 {sent_today}/{daily_limit}"
                await asyncio.sleep(60)
                continue

            # 每小时封顶
            if self._hour_cap_reached():
                self.last_error = (
                    f"本小时即时触达已达上限 "
                    f"{len(self._sent_times)}/{o.auto_instant_max_per_hour}"
                )
                await asyncio.sleep(60)
                continue

            # 最小间隔（单条触达没有轮内间隔，必须自己控速）
            gap_left = self._gap_left()
            if gap_left > 0:
                await asyncio.sleep(gap_left)
                continue

            break

        # ---- 2. 真跑 ----
        dry = bool(o.auto_instant_dry_run)
        self.last_lead = did

        log.info(f"⚡ 即时触达：{did}（{'干跑' if dry else '真发'}）")
        self._in_progress = did
        self._in_progress_at = time.time()
        try:
            result = await self._run_guarded(did, dry)
        except asyncio.TimeoutError as e:
            # 单条卡死 → **放弃这条，但通道继续跑**
            #
            # 12-16 那次就是一条挂住、整条通道停摆 6 天。
            # 这里绝不能把整个通道陪葬掉。
            #
            # ⚠ 不放回队列：那条线索的 worker 线程可能还活着
            #   （浏览器请求没返回而已），放回去可能对同一个人发两次。
            #   它会由看门狗按「卡住超过 1 小时」复位回 pending。
            self.last_error = f"{did} 触达卡死：{e}"
            self.stats["failed"] = self.stats.get("failed", 0) + 1
            self.stats["timeout"] = self.stats.get("timeout", 0) + 1
            log.opt(exception=True).error(f"⚡ 即时触达超时，已放弃这条（通道继续跑）：{e}")
            return
        except Exception as e:
            self.last_error = f"{type(e).__name__}: {e}"
            self.stats["failed"] = self.stats.get("failed", 0) + 1
            log.error(f"⚡ 即时触达失败：{e}")
            self._requeue(did, reason=str(e))
            return
        finally:
            # 间隔从**这一轮结束**开始算（和 worker 轮内的语义一致）。
            #
            # 为什么不是从开始算：一轮触达本身要十几秒（搜人+挑作品+发），
            # 从开始计时的话，实际两条之间的间隔会被压缩成
            # 「间隔 - 本轮耗时」—— 轮跑得越久，间隔越短，越容易撞风控。
            self._mark_attempt()
            # 「当前这条」清掉（不管跑完、失败还是超时）
            self._in_progress = ""
            self._in_progress_at = 0.0

        result = result or {}

        # 跑完了 → 记一次「通道有进展」。
        # 看门狗判「卡住」看的就是这个：
        # 一条卡死的线索会一直占着「开始」，但「跑完」的时间不会更新。
        #
        # ⚠ 但「已有触达任务在跑」**不算跑完**（2026-12-23 实测）：
        #   批量触达占着浏览器时，即时触达每 30 秒试一次、
        #   每次都被挡回来 —— 要是把它当成「跑完了」，
        #   看门狗的时间戳会被一直刷新 → **通道真卡住了也判不出来**
        #   （实测：批量那一轮从 22:08 卡到 02:0x，整晚没人知道）。
        _busy = "已有触达任务在跑" in str(result.get("error") or "")
        if not _busy:
            self._last_success_at = time.time()

        # 撞验证 / 发满 → 和批量轮询一样：暂停 + 飞书红卡，不硬撞
        #
        # ⚠ 必须在下面「没跑成要放回队列」的判断**之前** ——
        #   撞验证时 result["ok"] 也是 False（压根没发出去），
        #   如果先 return，就永远走不到这里 →
        #   撞了抖音验证不会暂停 → 接着撞下一条 → 越撞越凶。
        scheduler.note_round_result(result)

        # 没跑成（例：批量轮询刚好也在跑）→ 放回队列，别把这条丢了。
        #
        # 竞态是真的：``blockers()`` 查「有没有在跑」和真正 ``runner.run()``
        # 之间隔着 await（间隔等待），这中间批量轮询可能刚好启动。
        # 这时候 run() 会直接返回 ok=False、这条根本没被处理 ——
        # 不放回去的话，新线索就此消失（它还在待触达队列里，但不再享受即时触达）。
        if result.get("ok") is False and not result.get("sent") and not result.get("dry"):
            self._requeue(
                did,
                reason=str(result.get("error") or result.get("stopped") or "没跑成"),
            )
            return

        # ---- 会话级故障（worker 自己把线索退回 pending 了）----
        #
        # 场景：抖音把会话降级了（对照账号也打不开）/ 作品接口被挡 →
        # worker 判断「这不是这个人的问题」→ 把线索退回 pending，
        # **但这条线索就此离开了即时触达队列** → 静默停在「待触达」。
        #
        # 2026-12-23 实测：通道坏着的时候，今天的新线索一条都没发出去，
        # 飞书表上全是「待触达」，而没人知道为什么。
        #
        # 现在：会话级 → 全通道退避 + 这条线索**放回即时队列**等恢复。
        if result.get("session_blocked"):
            self._block_session(
                str(result.get("session_error") or "通道暂时不可用（会话被降级）"))
            self._defer(did)
            return

        # ⚠ 2026-12-22：核对这一轮处理的**是不是**我指定的那条。
        #
        # 背景：插队逻辑（worker._promote_hot_leads）每处理一条之前会重查队列，
        # 那一查不带 only 过滤 → 曾经会把**别的线索**换上来，
        # 指定的线索被 pop 掉 → 实际处理了别人，我指定的那条被静默跳过
        # （它还留在 pending，但错失了即时触达窗口，而且没人知道）。
        #
        # 插队已修（只在 only 名单里插）。这里再加一道校验兜底：
        # 万一以后谁又动了插队，这里立刻发现 → 把线索放回队列 + 报错误，
        # 而不是悄无声息地做无用功。
        #
        # ⚠ ``touched`` 这个字段是 worker 新加的：
        #   - 字段**不存在** → 没法核对（老 worker）→ 不当成跑偏，别误报
        #   - 字段**存在但没我这条** → 跑偏了 → 放回队列 + 报错
        touched_raw = result.get("touched")
        if touched_raw is not None:
            touched = [str(x) for x in touched_raw if str(x).strip()]
            if did.lower() not in {t.lower() for t in touched}:
                got = "、".join(touched) if touched else "（一条都没处理）"
                self.last_error = f"指定 {did}，实际处理 {got}"
                log.error(
                    f"⚡ 即时触达跑偏了：{self.last_error} → {did} 放回队列重试"
                )
                self.stats["failed"] = self.stats.get("failed", 0) + 1
                self._requeue(did, reason="实际处理的不是指定的那条")
                return

        self.stats["sent"] = self.stats.get("sent", 0) + int(result.get("sent") or 0)
        self.stats["dry"] = self.stats.get("dry", 0) + int(result.get("dry") or 0)
        self.stats["failed"] = self.stats.get("failed", 0) + int(result.get("failed") or 0)
        self.stats["not_found"] = (
            self.stats.get("not_found", 0) + int(result.get("not_found") or 0)
        )
        # 跑通了 → 通道恢复了 → 退避阶梯归零（下次再坏从头开始）
        if result.get("sent") or result.get("dry"):
            if self._session_blocks:
                log.info("⚡ 触达通道恢复了，退避阶梯归零")
            self._session_blocks = 0
            self._session_error = ""
            self._session_blocked_until = 0.0
        self.last_error = str(result.get("stopped") or "")

        log.info(
            f"⚡ 即时触达完成：发 {result.get('sent', 0)}　"
            f"干跑 {result.get('dry', 0)}　失败 {result.get('failed', 0)}"
            + (f"　停止原因：{result.get('stopped')}" if result.get("stopped") else "")
        )

    # ================================================================
    # 硬超时（2026-12-22 加）
    # ================================================================

    def _hard_timeout(self) -> float:
        """单条触达最多允许跑多久（秒）

        基础 10 分钟；但撞上「本人操作验证」时 worker 会合法地等人扫码，
        那段等待由 ``captcha_wait_minutes`` 决定（默认 30 分钟）——
        超时必须比它大，否则会把「等人工」误判成「卡死」。
        """
        base = _HARD_TIMEOUT_BASE
        try:
            o = get_config().outreach
            wait_min = float(getattr(o, "captcha_wait_minutes", 0) or 0)
        except Exception:
            wait_min = 0.0
        if wait_min > 0:
            base = max(base, wait_min * 60 + 300)
        return base

    def _stale_after(self) -> float:
        """队列里超过多久的线索不再即时触达（秒）

        ⚠ 0 是合法取值（= 不限制），别用 ``or 默认值`` ——
        ``0 or 3600`` 是 3600，会把用户设的「不限制」悄悄变成 1 小时。
        """
        try:
            o = get_config().outreach
            raw = getattr(o, "auto_instant_max_age_seconds", None)
            if raw is None:
                return _STALE_AFTER
            val = float(raw)
            if val <= 0:
                return float("inf")     # 0 = 不限制
            return val
        except Exception:
            return _STALE_AFTER

    async def _run_guarded(self, did: str, dry: bool) -> dict:
        """跑一轮即时触达，但**不允许它无限期挂着**

        为什么（2026-12-22 实测）：
        12-16 19:55 有一条线索卡在「搜人」那一步（浏览器请求没返回），
        消费者是**串行**的（一次一条）→ 这一条挂住，后面 339 条全堵在队列里，
        整整 6 天一条也没发出去，而且没有任何告警。

        关键：**区分「等人工」和「真卡死」**——
        撞上抖音的「本人操作验证」时，worker 会停下来等人扫码（合法行为，
        也会飞书 @ 人），那段时间不该被判成卡死，所以这里给它**续命**；
        真的没动静（浏览器请求不返回）才判定超时。

        超时后：放弃这一条，**通道继续跑下一条**。
        """
        runner = get_outreach_runner()
        task = asyncio.create_task(
            runner.run(limit=1, only=[did], dry_run=dry),
            name=f"instant-touch-{did}",
        )
        budget = self._hard_timeout()
        deadline = time.monotonic() + budget
        while True:
            # 轮询间隔按「离截止还剩多久」来定：
            # 固定 5 秒会让超时最多晚 5 秒才判出来（测试里很明显）。
            remaining = deadline - time.monotonic()
            poll = min(5.0, max(0.05, remaining))
            done, _pending = await asyncio.wait({task}, timeout=poll)
            if task in done:
                return task.result() or {}
            # 正在等人工验证 → 合法等待，续命
            if getattr(runner, "waiting_human", False):
                deadline = time.monotonic() + budget
                continue
            if time.monotonic() > deadline:
                task.cancel()
                raise asyncio.TimeoutError(
                    f"单条触达超过 {int(budget)} 秒还没结束（判定为卡死）"
                )

    def _requeue(self, did: str, reason: str = "") -> None:
        """没跑成 → 放回队列，等下一轮再试

        两类失败，处理方式完全不同（2026-12-23）：
        · **会话级**（浏览器坏了 / 平台降级 / 实例泄漏 / 登录失效）
          → 不是这条线索的锅，是**通道**的锅。
          → 全通道一起退避（2 分钟 → 30 分钟封顶），线索留在队列里等；
            一直修不好才放弃 + 告警。
          → 以前这里跟单条级一样「重试 3 次就放弃」→ **通道坏着，
            而每条线索 90 秒就被放弃、静默停在「待触达」**
            （2026-12-23 实测：通道死了 9 小时，一条没发出去）。
        · **单条级**（这个号废了 / 没作品 / 私信额度没了）
          → 重试 3 次仍不行就放弃 —— 但**必须告警**，
            不能让用户只看到飞书表上的「待触达」却没人告诉他为什么。

        ⚠ 放弃之后**不要**把计数 pop 掉 ——
        pop 掉的话下一次又从 1 开始数，这条线索就会无限重试
        （实测踩过：队列每轮 +1，永远清不掉）。
        """
        # ⚠ 「排队」既不是会话级也不是单条级 —— 单独处理（2026-12-24）
        #
        # 批量触达占着浏览器时就是这个情况：
        #   · 当会话级 → 全通道退避 + 告警 + 健康检查重启 → 把批量那一轮杀了
        #   · 当单条级 → 3 次 90 秒就放弃 → 新线索被丢出即时队列
        # 正确做法：放回队列稍后再试，**不计入重试次数**（永远不会被放弃）。
        if is_contention(reason):
            self._next_at[did] = time.time() + 60
            try:
                self._queue.put_nowait(did)
            except asyncio.QueueFull:
                pass
            self.last_error = f"{did} 排队中（批量触达正占着浏览器），稍后重试"
            log.info(f"⚡ {self.last_error}")
            return

        if is_session_level_error(reason):
            self._block_session(reason)
            self._defer(did)
            return

        retry = self._retries.get(did, 0) + 1
        self._retries[did] = retry
        if retry > _MAX_RETRY:
            self.last_error = f"{did} 重试 {_MAX_RETRY} 次仍没跑成，放弃（即时触达）"
            log.warning(f"⚡ {self.last_error}：{reason}")
            self._notify_given_up(did, reason)
            return
        try:
            self._queue.put_nowait(did)
        except asyncio.QueueFull:
            pass
        self.last_error = f"{did} 没跑成，稍后重试（第 {retry} 次）：{reason}"
        log.info(f"⚡ {self.last_error}")

    # ---------------------------------------------------------------- 会话级退避

    def _block_session(self, reason: str) -> None:
        """通道级故障 → 全通道退避（不是每条线索各退各的）

        退避阶梯：2 → 4 → 8 → 16 → 30 → 30 …分钟。
        退避期间新线索在队列里排队等；到点自动恢复。
        """
        self._session_error = str(reason)[:300]
        idx = min(self._session_blocks, len(_SESSION_BACKOFF) - 1)
        wait = _SESSION_BACKOFF[idx]
        self._session_blocks += 1
        self._session_blocked_until = time.time() + wait
        log.error(
            f"⚡ 触达通道暂时不可用（{int(wait // 60)} 分钟后自动重试）："
            f"{self._session_error}"
        )
        self._notify_session_blocked(int(wait // 60))

    def _defer(self, did: str) -> None:
        """把线索推到「退避到期再试」（留在队列里，不会丢）"""
        due = max(self._next_at.get(did, 0.0), self._session_blocked_until)
        self._next_at[did] = due
        try:
            self._queue.put_nowait(did)
        except asyncio.QueueFull:
            pass

    def _retry_after(self, did: str) -> float:
        """这条线索还要等多久才能再试（0 = 现在就能试）"""
        due = self._next_at.get(did, 0.0)
        if not due:
            return 0.0
        left = due - time.time()
        if left <= 0:
            self._next_at.pop(did, None)
            return 0.0
        return left

    # ---------------------------------------------------------------- 告警

    def _notify_session_blocked(self, wait_minutes: int) -> None:
        """通道坏了 → 告警群喊人（30 分钟冷却防刷屏）"""
        now = time.time()
        if now - self._session_alert_at < 1800:
            return
        self._session_alert_at = now
        try:
            from ..notify.alerts import notify_outreach_session_blocked

            asyncio.create_task(notify_outreach_session_blocked(
                reason=self._session_error,
                wait_minutes=wait_minutes,
                queued=self._queue.qsize(),
            ))
        except Exception as e:
            log.opt(exception=True).error(f"通道故障告警发送失败: {e}")

    def _notify_given_up(self, did: str, reason: str) -> None:
        """一条线索彻底没触达出去 → 必须告诉用户（不能只在日志里）"""
        try:
            from ..notify.alerts import notify_outreach_given_up

            asyncio.create_task(notify_outreach_given_up(
                display_id=did, reason=str(reason)[:200]))
        except Exception as e:
            log.opt(exception=True).error(f"放弃线索告警发送失败: {e}")

    # ================================================================
    # 限速辅助
    # ================================================================

    def _mark_attempt(self) -> None:
        """记一次尝试（不管成功失败）—— 用于算间隔和每小时封顶"""
        self._last_sent_at = time.time()
        self._sent_times.append(self._last_sent_at)
        self._trim_sent_times()

    def _gap_left(self) -> float:
        """距离上次发出还差几秒

        ⚠ 别写成 ``o.auto_instant_gap_seconds or 30`` ——
        ``0 or 30`` 是 **30**！0 是合法取值（= 不限速），
        那个写法会把用户设的「0 秒」悄悄变成 30 秒。
        """
        if not self._last_sent_at:
            return 0.0
        o = get_config().outreach
        raw = o.auto_instant_gap_seconds
        gap = 30.0 if raw is None else float(raw)
        return max(0.0, gap - (time.time() - self._last_sent_at))

    def _hour_cap_reached(self) -> bool:
        """这一小时是否已经到上限（0 = 不封顶）"""
        o = get_config().outreach
        raw = o.auto_instant_max_per_hour
        cap = 20 if raw is None else int(raw)
        if cap <= 0:
            return False
        self._trim_sent_times()
        return len(self._sent_times) >= cap

    def _trim_sent_times(self) -> None:
        """只保留最近一小时的记录"""
        cutoff = time.time() - 3600
        self._sent_times = [t for t in self._sent_times if t >= cutoff]

    @staticmethod
    def _wait_seconds(blockers: list[str]) -> float:
        """被挡住时等多久再看一次

        「已有触达任务在跑」→ 轮次可能要跑好几分钟，等久一点；
        其它（冷却/暂停）→ 短一点，恢复了就赶紧发。
        """
        if any("在跑" in b for b in blockers):
            return 15.0
        if any("冷却" in b for b in blockers):
            return 30.0
        return 10.0


# ================================================================
# 单例
# ================================================================

_trigger: Optional[InstantTrigger] = None


def get_instant_trigger() -> InstantTrigger:
    global _trigger
    if _trigger is None:
        _trigger = InstantTrigger()
    return _trigger


def notify_new_lead(lead: dict) -> bool:
    """有新线索进来了 —— 通知即时触达通道（给 lead_service 调）

    刻意做成**不抛异常、不阻塞**：实时采集链路不能因为触达通道出问题就卡住。
    触达通道自己会记日志。
    """
    try:
        return get_instant_trigger().notify(lead)
    except Exception as e:
        log.warning(f"⚡ 即时触达通知失败（不影响采集）：{e}")
        return False
