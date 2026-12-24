"""触达执行器 —— 找意向客户 → 在他作品下留言

这一层是**同步**的，跑在专用线程里（Playwright sync API 不能跨线程用，
而主进程是 asyncio 架构）。

流程（每条线索）：
    1. 按抖音号在抖音搜到这个人（精确匹配 unique_id / short_id）
    2. 拉他主页最近的作品，挑一条最近发过的
    3. 按弹幕内容和车型生成一条像真人写的留言
    4. 打开作品 → 填评论框 → 发送
    5. 回查：评论区里真的出现了才算「已留言」（抖音会静默删营销评论）
    6. 回写状态：本地 leads.outreach_status + 飞书表「触达状态」

安全阀（都在这里，不散落）：
    - 干跑默认开：不发送、不回写
    - 每日上限 + 单轮上限
    - 两条之间随机间隔，每 N 条长休息
    - 同一抖音号 N 天内不重复
    - 连续异常 N 次停手
    - 撞到验证码/登录失效立即停
"""

from __future__ import annotations

import asyncio
import json
import pathlib
import queue
import random
import threading
import time
from typing import Callable, Optional

from .browser import Browser, Session
from .copywriter import Copywriter
from .douyin_api import (
    Douyin, DouyinError, KIND_DM, KIND_LIMIT, KIND_LOGIN, KIND_SEARCH, KIND_VERIFY,
    KIND_WORKS,
    DM_FAIL_BLOCKED, DM_FAIL_ENV, DM_FAIL_TARGET,
    DmUnavailable, LeadNotFound, NoWorks, NotLoggedIn, RiskControl, SearchNotReady,
    SearchUnavailable, SessionDegraded, VERIFY_TEXTS, WorksUnreachable,
    normalize_kind,
)
from .store import (
    STATUS_COMMENTED,
    STATUS_CONVERTED,
    STATUS_FAILED,
    STATUS_FOUND,
    STATUS_MESSAGED,
    STATUS_NOT_FOUND,
    STATUS_PENDING,
    STATUS_SEARCHING,
    STATUS_SKIPPED,
    OutreachStore,
)
from .stop_text import works_stop_text
from ..intelligence.contact_extractor import extract_contacts

# 触达状态 → 飞书表「触达状态」列的文案
FEISHU_STATUS = {
    STATUS_PENDING: "待触达",
    STATUS_SEARCHING: "搜索中",
    STATUS_FOUND: "已定位",
    STATUS_COMMENTED: "已留言",
    STATUS_FAILED: "失败",
    STATUS_SKIPPED: "已跳过",
    STATUS_NOT_FOUND: "搜不到",
    STATUS_CONVERTED: "已留资",
    # 私信兜底（没作品 → 改发私信）
    STATUS_MESSAGED: "已私信",
}


def _is_transient_error(err: BaseException) -> bool:
    """这个错误是不是「偶发的」？

    偶发的错误**不该**把线索永久踢出队列——
    待触达队列只挑 ``outreach_status='pending'``，
    一旦标成 failed，这条线索就再也不会被处理。

    实测（2026-11-13）：一次搜索限流 + 几次页面超时 / 连接被掐断，
    就把 100 多条**完全有效**的线索判了死刑（failed 有 141 条，pending 只剩 50 条）。
    而这些号在手机上全都是能搜到的。

    判据（按可靠度排）：
    - 异常类型是 TimeoutError（Playwright 的和内建的都算）
    - 报错文本里有超时 / 连接被掐断的痕迹
      （net::ERR_、ERR_CONNECTION、Timeout）
    """
    if type(err).__name__ == "TimeoutError":
        return True
    msg = str(err)
    for kw in ("Timeout", "timeout", "net::ERR_", "ERR_CONNECTION",
               "ERR_TIMED_OUT", "ERR_EMPTY_RESPONSE", "Connection reset"):
        if kw in msg:
            return True
    return False


def lead_to_copywriter_input(lead: dict) -> dict:
    """把 leads 行转成 copywriter 认识的字段名

    ⚠️ 关键：模板选择靠的是**弹幕原文**，不是「判定依据」。
    ``intent_reason`` 是"命中信号：价格询问、金融补贴"这种汇总，
    拿它选模板会答非所问——客户问提车时间却回"看到你问价格"。
    真正的原文在 ``evidence``（JSON 数组）。
    """
    danmaku = ""
    raw = lead.get("evidence") or ""
    if isinstance(raw, str) and raw.strip().startswith("["):
        try:
            items = json.loads(raw)
            if isinstance(items, list):
                danmaku = " / ".join(str(x) for x in items if x)
        except (ValueError, TypeError):
            danmaku = raw
    else:
        danmaku = str(raw or "")

    return {
        "douyin_id": lead.get("display_id") or "",
        "nickname": lead.get("nickname") or "",
        "car_model": lead.get("car_model") or "",
        "store": lead.get("store") or "",
        "intent": lead.get("intent_level") or "",
        "score": lead.get("intent_score") or 0,
        "danmaku": danmaku,
        "evidence": "",
        "live_room": lead.get("monitor_name") or "",
    }


def _run_coro_blocking(coro, timeout: float = 60.0):
    """在当前线程同步地等一个 coroutine 的结果

    为什么不能直接 asyncio.run
    --------------------------
    触达跑在 **Playwright sync API** 的线程里，而 Playwright sync API
    会在这个线程里装一个自己的 running event loop。
    在这个线程里调 asyncio.run() 会直接抛
    ``RuntimeError: asyncio.run() cannot be called from a running event loop``，
    那个 coroutine 从未被 await —— 飞书状态回写就这么静默失败了，
    还只留下一条 RuntimeWarning。

    换一条干净的线程就没有这个问题：coroutine 本身不绑定线程，绑的是 loop。
    """
    box: dict = {}

    def _runner():
        try:
            box["ok"] = asyncio.run(coro)
        except BaseException as e:  # noqa: BLE001 — 异常要带回主线程
            box["err"] = e

    t = threading.Thread(target=_runner, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        raise TimeoutError(f"飞书状态回写超时（{timeout}s）")
    if "err" in box:
        raise box["err"]
    return box.get("ok")


class _FeishuStatusPusher:
    """后台线程写飞书状态，**不阻塞**触达主流程

    为什么必须异步（2026-11-12 实测）：
    飞书多维表格走的是 lark-cli **子进程**，一次 patch_fields 实测要 **1.4 秒**；
    而每条线索要回写 3 次状态（searching / found / commented）。
    同步写 = 每条线索白等 4.2 秒，整个浏览器流程被飞书的网络往返卡着 ——
    这 4.2 秒跟抖音一点关系都没有，纯粹是在等飞书。

    改成后台线程排队写：
    - 本地 SQLite 状态照旧**同步**落库（那是本地的，亚毫秒级）
    - 飞书那边晚几秒无所谓 —— 多机同步本来就是靠**回拉**对齐的，
      不靠推送的实时性
    """

    def __init__(self, cfg, log: Callable[[str], None]):
        self._cfg = cfg
        self._log = log
        self._q: "queue.Queue" = queue.Queue()
        self._lock = threading.Lock()
        self._pending = 0
        self._thread: Optional[threading.Thread] = None
        self._stopping = False

    def _ensure_thread(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._loop, name="feishu-status", daemon=True)
        self._thread.start()

    def push(self, record_id: str, fields: dict,
             on_ok: Optional[Callable[[], None]] = None) -> None:
        """排队写一条状态，立刻返回，不等网络

        ``on_ok``：**写成功之后**才调用的回调（失败不调）。
        用来在「飞书确实已经是这个状态了」之后，再去更新本地的
        「上次同步进飞书的状态」标记 —— 那个标记是回拉判断
        「本地改过没有」的唯一依据，标记早了会让回拉误判（见
        ``_set_status`` 里的说明）。
        """
        if not record_id or not fields:
            return
        # ⚠ 顺序很重要：**先入队、再起线程**。
        #   反过来的话，写入器初始化失败的分支会先 drain 掉队列
        #   （那时队列还是空的，什么都没 drain 到），
        #   随后这里才 put → 那个待写项永远留在队列里，
        #   _pending 也永远差 1，flush 会一直等到超时。
        with self._lock:
            self._pending += 1
        self._q.put((record_id, dict(fields), on_ok))
        self._ensure_thread()

    def _loop(self) -> None:
        from ..notify.bitable import get_bitable_writer
        try:
            writer = get_bitable_writer(self._cfg)
        except Exception as e:
            self._log(f"  ⚠️ 飞书写入器初始化失败，状态只写本地：{str(e)[:80]}")
            self._drain()
            return
        while True:
            try:
                item = self._q.get(timeout=0.3)
            except queue.Empty:
                if self._stopping:
                    return
                continue
            record_id, fields, on_ok = item
            ok = False
            try:
                _run_coro_blocking(writer.patch_fields(record_id, fields), timeout=90)
                ok = True
            except Exception as e:
                self._log(f"  ⚠️ 飞书状态回写失败（不影响触达）：{str(e)[:80]}")
            finally:
                # 只在**真的写成功**之后才对齐同步标记
                if ok and on_ok is not None:
                    try:
                        on_ok()
                    except Exception as e:
                        self._log(f"  ⚠️ 同步标记更新失败: {str(e)[:80]}")
                with self._lock:
                    self._pending -= 1
                try:
                    self._q.task_done()
                except Exception:
                    pass

    def _drain(self) -> None:
        """写入器起不来时把队列清掉，别让 _pending 永远挂着"""
        while True:
            try:
                self._q.get_nowait()
            except queue.Empty:
                break
            with self._lock:
                self._pending -= 1

    def flush(self, timeout: float = 30.0) -> bool:
        """等队列排空（轮次结束时调用，别让状态丢在半路）"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            with self._lock:
                if self._pending <= 0:
                    return True
            time.sleep(0.05)
        return False

    def close(self) -> None:
        self._stopping = True


class OutreachWorker:
    """触达任务执行器（同步，跑在专用线程）"""
    def __init__(
        self,
        cfg,
        db_path: str | pathlib.Path,
        log: Optional[Callable[[str], None]] = None,
        on_event: Optional[Callable[[dict], None]] = None,
        resume_event: Optional[threading.Event] = None,
        show_window_event: Optional[threading.Event] = None,
    ):
        self.cfg = cfg
        self.log = log or (lambda m: print(m))
        self.on_event = on_event or (lambda e: None)
        self.st = OutreachStore(db_path)
        # copywriter 吃的是 dict 配置，这里把 OutreachConfig 转成它认的形状
        self.cw = Copywriter(self._copywriter_cfg(), log=self.log)
        self.stop_reason = ""
        # 这一轮是因为什么停手的：verify / limit / login / 空
        # 跟 stop_reason 一起落库，服务重启后横幅还能恢复
        self._stop_kind = ""
        # 停手的**诊断**（works 用）：session / endpoint / 空
        # 跟 kind 一样要落库 —— 网页横幅要靠它选文案，
        # 不能靠解析 note 文案（文案会漂）。
        self._stop_diag = ""
        self._dry = True
        # 连续「发出去但回查不到」的次数（软风控信号）
        self._silent_blocks = 0
        # 连续「私信发不出去」的次数（私信功能被限的信号）
        # ⚠ 只统计「平台拦了」那一种（对方关了私信 / 环境问题都不算）
        #
        # ⚠ 跨轮有效（2026-11-27 修）：worker 每轮都新建，
        #   这个计数以前只活在内存里 → 每轮只有 1 条私信的话永远到不了阈值
        #   → 「私信熔断」从来没触发过。现在存 DB。
        self._dm_failed = 0
        try:
            self._dm_failed = int(self.st.dm_fail_count() or 0)
        except Exception:
            pass
        # 私信通道暂停到什么时候（0 = 没暂停）
        # 只停私信，不停整个触达 —— 评论是另一个通道
        #
        # ⚠ 这个时间必须**跨轮**有效（2026-11-27 修）：
        #   worker 每轮都会新建，这个暂停以前只活在内存里 →
        #   「暂停私信 60 分钟」实际只管用了当前这一轮，下一轮照撞。
        #   现在从 DB 读，写也写进 DB。
        self._dm_paused_until = 0.0
        try:
            self._dm_paused_until = float(self.st.dm_pause_until() or 0)
        except Exception:
            pass
        # 上一条走的是哪个渠道（私信之后要等更久）
        self._last_channel = ""
        # 撞验证码时用它跟主线程同步「人工验证完了，继续」
        # （worker 在专用线程里跑，主进程是 asyncio，跨不过去，只能靠 Event）
        self.resume_event = resume_event
        # 「把窗口叫到屏幕中间」的信号：网页上点按钮 → 主进程 set → 这里看到后挪窗口
        self.show_window_event = show_window_event
        # 正在等人工验证
        self.waiting_human = False
        # 手上正在处理的那条线索（轮次异常结束时靠它退回队列）
        self._current_lead: Optional[dict] = None
        # 本轮临时覆盖的两条之间间隔（秒）；None = 用配置里的
        self._delay_min: Optional[float] = None
        self._delay_max: Optional[float] = None
        # 连续「干干净净」的条数（用来把慢档撤掉，回到快档）
        self._clean_streak = 0
        # 飞书状态回写：后台线程写，不阻塞触达（见 _FeishuStatusPusher）
        self._feishu = _FeishuStatusPusher(self.cfg, self.log)
        # 当前页面对象（判断验证码是不是过了要用）
        self._dy = None

    # ================================================================
    # 配置适配
    # ================================================================

    def _copywriter_cfg(self) -> dict:
        """把 OutreachConfig 转成 Copywriter 认识的 dict"""
        o = self.cfg.outreach
        return {
            "comment": {
                "max_chars": o.max_chars,
                "salutation": o.salutation,
                "salutation_pool": list(o.salutation_pool or []),
                "templates_file": o.templates_file,
                "allow_contact_words": o.allow_contact_words,
            },
            "dm": {"max_chars": 120},
        }

    # ================================================================
    # 工具
    # ================================================================

    def _emit(self, **kw) -> None:
        try:
            self.on_event(kw)
        except Exception:
            pass

    # ================================================================
    # 撞验证码：叫人 + 停下等
    # ================================================================

    @staticmethod
    def _risk_kind(reason: str) -> str:
        """风控分三类，处理方式完全不同

        - ``verify``：要人工验证（短信/图形验证码）→ 叫人、停下等
        - ``login``：登录态没了 → 叫人扫码
        - ``limit``：账号被限流 → 直接停，扫码没用

        分类必须准：验证码当限流处理，人不在电脑前就白跑一轮；
        限流当验证码处理，会停在那儿等一个永远不会来的人。

        （以前这里还有个 ``_is_captcha``，只分「验证码 / 其他」。
        现在统一成三类，**只有一套判据**——两套判据迟早会漂。）
        """
        r = str(reason or "").lower()
        if any(h in r for h in ("登录", "login", "sessionid", "未登录", "扫码")):
            return KIND_LOGIN
        if any(h in r for h in VERIFY_TEXTS):
            return KIND_VERIFY
        return KIND_LIMIT

    def _notify_risk(self, kind: str, reason: str, lead: Optional[dict] = None,
                     diag: str = "") -> bool:
        """触达停手了 → 飞书通知你

        **任何**让触达停下来的情况都要通知，不能只有验证码才发。
        之前软风控停了却一声不吭，用户在网页上只看到一行日志，
        既不知道发生了什么，也不知道该干什么。

        三种情况给三种指引：
        - verify：要人工验证 → 叫人 + 停下等
        - login：登录态没了 → 叫人扫码
        - limit：账号被限流 → 扫码没用，得等解封

        走哪个通道
        ----------
        **群机器人优先，私聊兜底。**

        2026-11-12 实测：lark-cli 私聊消息**发得出去**（返回 ok=true），
        但飞书私聊会话在手机上**不产生推送**——消息躺在那儿没人知道。
        群消息才会推，而且 @ 人会触发强提醒。
        所以「要提醒我」= 群里发一张红卡片 + @你；
        群机器人没配或发失败时，才退回私聊（总比一声不吭强）。
        """
        kind = normalize_kind(kind)
        n = self.cfg.notify
        wait_min = int(getattr(self.cfg.outreach, "captcha_wait_minutes", 15) or 15)
        cool_min = int(getattr(self.cfg.outreach, "risk_cooldown_minutes", 120) or 120)

        if kind == KIND_VERIFY:
            title = "⚠️ 抖音要求验证本人操作，触达已暂停等你处理"
            steps = (
                "抖音在**发评论**或**搜索用户**时弹了**身份验证**（不是限流，账号是好的）：\n"
                "  「为保障账号安全，请先完成身份验证，以确保为本人操作」\n"
                "  （搜索时触发的话，弹的是一个**拼图滑块**——把拼图拖到缺口上）\n\n"
                "怎么办：\n"
                "1. 回到网页「抖音触达」点橙色提示条里的「打开浏览器窗口」\n"
                "   （窗口平时在屏幕右侧，点一下会跳到屏幕中间）\n"
                "2. 在那个窗口里按抖音的提示验证：\n"
                "   · **拼图滑块**——把拼图块拖到缺口上（搜索验证多半是这个）\n"
                "   · **扫码验证**——弹窗底部有「使用原设备扫码」，用抖音 App 扫\n"
                "   · 或者**短信验证码**——输入 187****52 收到的数字\n"
                "3. 验证完**自动接着跑**，不用再点「继续」\n\n"
                f"（{wait_min} 分钟内没人管就结束本轮）"
            )
        elif kind == "login":
            title = "🔑 抖音触达登录态失效了，需要你扫码"
            steps = (
                "1. 回到网页「抖音触达」点「扫码登录」\n"
                "2. 用抖音 App 扫那个窗口里的二维码\n"
                "3. 扫完回来再点「开始触达」\n\n"
                "（不扫码的话触达跑不了：搜不到人也发不了评论）"
            )
        elif kind == KIND_SEARCH:
            title = "🔍 抖音网页版搜索被限流了，触达已停手"
            steps = (
                "**你的账号没问题，不用扫码。**\n"
                "抖音**网页版的搜索接口**被限流了：它不报错、不弹提示，\n"
                "就是给你一个空的搜索结果（首页推荐流、手机 App 都正常）。\n\n"
                "怎么办：\n"
                "1. 别反复重试搜索——搜索次数越多越容易被继续限流\n"
                "2. 等 30 分钟到几小时再跑，搜索接口会自己恢复\n"
                "3. 系统已经记下了每个线索的抖音 ID，\n"
                "   下次**不用再搜**，直接开主页留言（所以搜不到也不影响触达）\n"
                "4. 急着要的话，用抖音 App 手动发一条试试（App 端不受影响）"
            )
        elif kind == KIND_DM:
            title = "🚫 抖音私信被限了（**评论照发，不受影响**）"
            steps = (
                "**不是账号被限流，也不是验证码，扫码没用。**\n"
                "只是**私信**这个通道被抖音限了（陌生人私信本来就最容易踩风控）。\n"
                f"系统已经自动暂停私信 {int(getattr(self.cfg.outreach, 'dm_pause_minutes', 60) or 60)} 分钟，\n"
                "**评论留言照常在发**，不用你做任何事。\n\n"
                "接下来：\n"
                "1. 不用管，冷却完私信会自动恢复\n"
                "2. 想马上私信就用抖音 App 手动发（App 端不受网页端的限制）\n"
                "3. 如果连评论也开始发不出去，那才说明账号真被限了，\n"
                "   届时会另发一张卡片提醒你"
            )
        elif kind == KIND_WORKS:
            # ⚠ 文案**只有这一份**（stop_text.py）——
            # 网页横幅那边也用它。以前两边各写一份，改了一边忘了另一边，
            # 于是飞书说「不给我们作品列表了」、网页还在说「接口回空响应体」，
            # 同一件事两套互相矛盾的说法。
            title, steps = works_stop_text(diag)
        else:
            title = "🛑 抖音触达撞上账号限流，已停手"
            steps = (
                "**这不是验证码，扫码也没用**——是账号被限流了：\n"
                "评论发出去不报错，但页面上看不到，抖音把它静默吞了。\n\n"
                "怎么办：\n"
                "1. 立刻别再发评论（系统已经自动停了，冷却 "
                f"{cool_min} 分钟）\n"
                "2. 用抖音 App **手动**发一条评论试试：\n"
                "   · 能发出去 = 触达这边还有点问题，冷却完再试\n"
                "   · 也发不出去/看不到 = 账号确实被限流了，\n"
                "     只能等抖音自己解封（通常几小时到一天）\n"
                "3. 冷却结束后再跑，先开「干跑」看话术再开真发\n"
                "4. 还是不行就换个抖音号\n"
            )

        who = ""
        if lead:
            who = f"抖音号 {lead.get('display_id') or ''}"

        # ---- 主通道：飞书群机器人（红卡片 + @人，手机会强提醒）----
        if getattr(n, "risk_webhook_enabled", False) and (
                n.risk_webhook_url or "").strip():
            try:
                from ..notify.feishu import FeishuNotifier

                notifier = FeishuNotifier(
                    webhook_url=n.risk_webhook_url,
                    secret=getattr(n, "risk_webhook_secret", "") or "",
                )
                ok, err = _run_coro_blocking(
                    notifier.send_risk_card(
                        title=title,
                        reason=reason,
                        steps=steps,
                        at_open_id=(getattr(n, "risk_at_open_id", "") or "").strip(),
                        who=who,
                    ),
                    timeout=30,
                )
            except Exception as e:
                ok, err = False, str(e)
            if ok:
                self.log("  📣 已在飞书群里提醒你（红卡片 + @你）")
                return True
            self.log(f"  （群机器人没发出去：{err}，改用私聊）")

        # ---- 兜底：飞书私聊 ----
        if not getattr(n, "lark_im_enabled", False):
            self.log("  （没配飞书通知渠道，只在页面上提示）")
            return False
        try:
            from ..notify.lark_im import get_im_notifier

            im_notifier = get_im_notifier(self.cfg)
        except Exception as e:
            self.log(f"  （通知器初始化失败：{e}）")
            return False
        if not im_notifier.is_configured:
            self.log("  （没配 lark_im_open_id，发不出去）")
            return False

        text = (
            f"{title}\n\n"
            f"原因：{reason}\n"
            + (f"卡在：{who}\n" if who else "")
            + "\n"
            + steps
        )
        try:
            ok, err = _run_coro_blocking(im_notifier.send_text(text), timeout=30)
        except Exception as e:
            self.log(f"  （飞书通知失败：{e}）")
            return False
        if ok:
            self.log("  📱 已飞书私聊通知你")
        else:
            self.log(f"  （飞书通知失败：{err}）")
        return ok

    def _notify_resumed(self, lead: Optional[dict] = None) -> bool:
        """验证过了 → 主动告诉用户一声「已经恢复，接着发」

        为什么必须有这个通知
        ------------------
        2026-11-13 用户反馈「图片验证出来后，手动过了，但是没反应了」。
        查日志发现程序**其实恢复了**（09:54:32 自动检测到验证码已过，继续跑），
        但用户肉眼看过去就是「什么都没发生」：

        - 恢复只有一行内部日志，没人在意；
        - 恢复后紧接着就撞上**搜索接口限流**，一条也没发出去；
        - 然后进入慢档，每条要等 102 秒 → 屏幕上就是一直不動。

        所以恢复必须**主动说一声**。让人知道：程序还活着、在跑、
        以及为什么短时间内看不到留言（搜索限流，线索不会丢）。
        """
        n = self.cfg.notify
        lines = [
            "验证已经过了，触达**自动接着跑**，不用再点「继续」。",
        ]
        if lead:
            lines.append(f"**正在重试**：抖音号 {lead.get('display_id') or ''}")
        lines.append(
            "如果接下来几分钟没看到留言，多半是抖音网页版搜索接口在限流"
            "（不报错、就是搜不出人）。系统会自动退避重试，**线索不会丢**。"
        )
        if not (getattr(n, "risk_webhook_enabled", False)
                and (n.risk_webhook_url or "").strip()):
            self.log("  （没配群机器人，就不打扰你了）")
            return False
        try:
            from ..notify.feishu import FeishuNotifier

            notifier = FeishuNotifier(
                webhook_url=n.risk_webhook_url,
                secret=getattr(n, "risk_webhook_secret", "") or "",
            )
            ok, err = _run_coro_blocking(
                notifier.send_info_card(
                    title="✅ 抖音验证已通过，触达继续",
                    lines=lines,
                ),
                timeout=30,
            )
        except Exception as e:
            ok, err = False, str(e)
        if ok:
            self.log("  📣 已在飞书群里告诉你「验证已过，继续发」")
        else:
            self.log(f"  （群机器人没发出去：{err}）")
        return ok

    def _bring_window_back(self) -> bool:
        """把浏览器窗口挪到屏幕中间并置前

        平时窗口摆在屏幕外（--window-position=-3200,-3200），
        撞验证码时你根本看不见那个验证码长什么样。
        """
        if not getattr(self.cfg.outreach, "captcha_bring_to_front", True):
            return False
        page = getattr(self, "_page", None)
        if page is None:
            return False
        try:
            from .browser import Session, bring_to_front

            ok = bring_to_front(page.context, page, Session.app_name())
            if ok:
                self.log("  🪟 浏览器窗口已挪到屏幕中间")
            return ok
        except Exception as e:
            self.log(f"  （窗口挪不动：{e}）")
            return False

    def _release_focus(self) -> None:
        """把前台还给用户

        撞验证码时我们把浏览器叫到了前面，用户验证完之后如果不管，
        浏览器就会一直占着前台——他切回自己的窗口继续干活，
        打的字却进了浏览器里。

        所以恢复之后必须把焦点还回去。
        """
        try:
            from .browser import release_focus

            if release_focus():
                self.log("  🖥 前台已还给你的窗口")
        except Exception:
            pass

    def _captcha_cleared(self) -> bool:
        """看看验证码是不是已经自己过了

        用户在浏览器里把验证做完之后，页面上的验证码就消失了——
        这时候应该**自动接着跑**，而不是让人再去网页上点一下「继续」。

        判定复用 ``Douyin.check_risk``：它抛异常 = 还有风控信号（还在等），
        不抛 = 干净了（可以继续）。
        """
        page = getattr(self, "_page", None)
        dy = getattr(self, "_dy", None)
        if page is None or dy is None:
            return False
        try:
            url = page.url or ""
            if "/verify" in url or "captcha" in url:
                return False
        except Exception:
            return False
        try:
            dy.check_risk()
            return True
        except Exception:
            # 还在风控页上（或者页面正在跳转，读不到）→ 继续等
            return False

    def _wait_for_human(self, reason: str) -> bool:
        """暂停等人工验证

        返回 True = 人工验证完了，可以接着跑；
        返回 False = 没人管（超时），结束本轮。

        实现上是个跨线程的 Event：worker 在专用线程里等，
        网页上点「我验证好了，继续」时主进程 set()，这边就醒过来。

        等待期间同时做两件事：
        1. 网页上点「打开浏览器窗口」→ 把窗口叫到屏幕中间（用户自己操作）
        2. 每隔几秒看一眼页面：验证码要是已经自己过了，就**自动接着跑**
        """
        ev = self.resume_event
        if ev is None:
            return False
        # 用 float：0.2 分钟（12 秒）这种小值也得能用，
        # int(0.2) 会变成 0，直接变成「不」。
        minutes = float(getattr(self.cfg.outreach, "captcha_wait_minutes", 15) or 0)
        if minutes <= 0:
            return False
        deadline = time.time() + minutes * 60
        ev.clear()
        self.waiting_human = True
        # ⚠ 等人工验证是**主动等待**（最多 30 分钟），不是卡死。
        #   不告诉看门狗的话，它会在这段时间里反复报「没动静」，
        #   超过 120 秒还会**杀掉浏览器**——而人正在那个窗口里手动验证！
        #   （2026-12-24 实测踩过：私信后等 102 秒就被误判成卡死）
        dy = getattr(self, "_dy", None)
        if dy is not None:
            try:
                dy.enter_idle(minutes * 60 + 30, "等人工验证")
            except Exception:
                pass
        self._emit(type="captcha_wait", error=reason, minutes=minutes)
        self.log(f"⏸ 已暂停，等你手动验证（最多等 {minutes} 分钟）")
        self.log("   网页上点「打开浏览器窗口」可以把它叫到屏幕中间，你自己操作")
        next_probe = time.time() + 5.0
        try:
            while time.time() < deadline:
                # 先处理「打开浏览器窗口」信号。
                # 顺序很重要：不能让它被下面的 ev.wait 挡住——
                # 用户点了按钮就得马上看到窗口，不能等到超时或「继续」才响应。
                sw = self.show_window_event
                if sw is not None and sw.is_set():
                    sw.clear()
                    self._bring_window_back()
                    self.log("  🖐 你可以在那个窗口里手动过验证")

                if ev.wait(timeout=0.5):
                    self.waiting_human = False
                    self._emit(type="captcha_resumed")
                    self.log("▶ 收到「继续」信号，接着跑")
                    self._release_focus()
                    return True

                # 自动检测：验证码是不是已经自己过了 → 直接接着跑
                if time.time() >= next_probe:
                    next_probe = time.time() + 5.0
                    if self._captcha_cleared():
                        self.waiting_human = False
                        self._emit(type="captcha_resumed", auto=True)
                        self.log("🔎 检测到验证码已经过了，自动接着跑")
                        self._release_focus()
                        return True
            self.waiting_human = False
            self._emit(type="captcha_timeout")
            self.log(f"⏸ 等待超时（{minutes} 分钟没人管），结束本轮")
            return False
        finally:
            self.waiting_human = False
            # 等人工验证结束 → 恢复正常计时（否则下一步会被当成「已经卡了很久」）
            if dy is not None:
                try:
                    dy.exit_idle()
                except Exception:
                    pass

    def _有新线索在排队(self) -> bool:
        """即时触达队列里有没有等着发的新线索？

        「新线索及时触达」的优先级**高于**批量触达：
        用户要的是「新线索一进来就立刻触达，老的抖音号不管」。
        批量触达一轮要跑十几分钟，不让路的话新线索就得等那么久。

        ⚠ 延迟导入：``instant_trigger`` 会 import ``runner``，
        这里再 import 它容易变成循环依赖（函数内导入就没事）。
        """
        try:
            from .instant_trigger import get_instant_trigger

            it = get_instant_trigger()
            if not it.enabled:
                return False
            return int(it.status().get("queued") or 0) > 0
        except Exception:
            return False

    def _release_current_lead(self) -> None:
        """把「手上正在处理」的那条线索退回待触达

        为什么需要
        ----------
        轮次异常结束（撞验证超时 / 进程被杀 / 抛异常）时，
        手上那条会停在「搜索中」或「已定位」——
        这俩都不是终态，而待触达队列只挑 ``pending``，
        所以这条线索就**永远没人管了**（实测：卡了 3 条出不来）。

        正常跑完的轮次不受影响：那条线索那时已经是
        已留言 / 已跳过 / 失败 这些终态，不会被误改。
        """
        lead = getattr(self, "_current_lead", None)
        if not lead:
            return
        self._current_lead = None
        try:
            row = self.st.get_lead(lead["id"])
        except Exception:
            return
        if not row:
            return
        if row.get("outreach_status") in (STATUS_SEARCHING, STATUS_FOUND):
            self._set_status(lead, STATUS_PENDING, "上一轮中断，重新排队")
            self.log(f"  ↩ 中断时手上这条已退回队列（{lead.get('display_id')}）")

    def _recycle_page(self) -> None:
        """把当前页清空，释放视频解码占的内存"""
        page = getattr(self, "_page", None)
        if page is None:
            return
        try:
            cur = page.url or ""
            if cur.startswith("about:"):
                return
            page.goto("about:blank", timeout=8000)
        except Exception:
            pass

    def _sleep(self, sec: float) -> None:
        """可被 stop_reason 打断的等待"""
        # ⚠ 主动等待 ≠ 卡死（2026-12-24）
        #   这段时间页面本来就没动静 → 看门狗会把「正常的间隔」
        #   判成「浏览器卡死」→ 刷屏 + 差点误杀浏览器。
        #   所以等之前先告诉看门狗「我在等，别计时」。
        dy = getattr(self, "_dy", None)
        if dy is not None:
            try:
                dy.enter_idle(sec + 5, "两条之间的间隔")
            except Exception:
                pass
        end = time.time() + sec
        while time.time() < end:
            if self.stop_reason:
                break
            time.sleep(min(1.0, end - time.time()))
        if dy is not None:
            try:
                dy.exit_idle()
            except Exception:
                pass

    def _sleep_between(self) -> None:
        """两条之间的等待"""
        self._recycle_page()
        o = self.cfg.outreach
        if self._dry:
            # 干跑的间隔也不能太短！
            # 干跑虽然不发评论，但**照样要搜索用户** ——
            # 3-8 秒一次搜索，10 条下来就是 1 分钟内 10 次搜索，
            # 抖音的搜索风控扛不住（2026-11-11 实测：干跑那轮 10 条全部搜不到）。
            sec = random.randint(15, 25)
            self.log(f"  ⏳ 干跑，等 {sec}s 看下一条")
            self._sleep(sec)
            return
        # 私信之后要多等一会儿 —— 陌生人私信比留言敏感得多，
        # 紧挨着发两条很容易被判定为「骚扰」。
        if self._last_channel == "dm":
            lo = int(getattr(o, "dm_delay_min", 90) or 90)
            hi = int(getattr(o, "dm_delay_max", 150) or 150)
            sec = random.randint(lo, hi)
            self.log(f"  ⏳ 私信后多等一会儿（{sec}s，私信比留言敏感）")
            self._sleep(sec)
            return
        lo, hi, why = self._pick_delay()
        sec = random.randint(lo, hi)
        self.log(f"  ⏳ 等 {sec}s 再找下一个（{why}）")
        self._sleep(sec)

    # ================================================================
    # 自适应间隔：平时快，撞风控自动退
    # ================================================================

    def _is_slow_mode(self) -> bool:
        """现在是不是「慢档」（撞过风控、还在退避期里）"""
        try:
            return bool(self.st.speed_state().get("slow"))
        except Exception:
            return False

    def _enter_slow_mode(self, reason: str) -> None:
        """撞了风控 → 切到慢档并记住一段时间

        为什么撞了风控反而要**变慢**：
        抖音开始要验证，说明频率已经踩线了。这时候继续快等于加速把号搞废。
        慢档持续到 slow_delay_minutes 之后（或连续几条都干净了）才回快档。
        """
        o = self.cfg.outreach
        minutes = int(o.slow_delay_minutes or 60)
        try:
            until = self.st.set_slow_delay(minutes, reason)
        except Exception as e:
            self.log(f"  ⚠️ 记不住慢档状态: {str(e)[:60]}")
            return
        self._clean_streak = 0
        self.log(
            f"  🐢 间隔切到慢档（{int(o.slow_delay_min or 90)}-{int(o.slow_delay_max or 120)}s），"
            f"到 {until} 为止"
        )

    def _enter_verify_cooldown(self, reason: str) -> None:
        """撞了验证、这一轮又没人管 → 进验证冷却

        冷却期内系统**不发起任何搜索**（runner 开轮前会检查），
        到点自动重试。

        跟「慢档」的区别：
        - 慢档 = 间隔拉长（90-120 秒），请求照发
        - 冷却 = 干脆不发请求（抖音还在冷却期里，搜了也是白搜）
        """
        o = self.cfg.outreach
        minutes = int(getattr(o, "verify_cooldown_minutes", 45) or 0)
        if minutes <= 0:
            return
        try:
            until = self.st.set_verify_cooldown(minutes, reason)
        except Exception as e:
            self.log(f"  ⚠️ 记不住验证冷却状态: {str(e)[:60]}")
            return
        self.log(
            f"  ❄️ 进入验证冷却，{minutes} 分钟内不再搜索（到 {until} 为止）"
        )
        self.log(
            "     冷却到点会自动重试；想现在就试，"
            "在网页「抖音触达」点「开始触达」手动跑一轮"
            "（手动跑会绕过冷却，系统会把浏览器开起来等你过拼图）"
        )

    def _maybe_exit_slow_mode(self) -> None:
        """连续 N 条都干干净净 → 撤掉慢档，回到快档"""
        o = self.cfg.outreach
        need = int(o.slow_delay_clear_after or 5)
        if self._clean_streak < need or not self._is_slow_mode():
            return
        try:
            self.st.clear_slow_delay()
        except Exception:
            return
        self._clean_streak = 0
        self.log(
            f"  🐇 连续 {need} 条都干净了，间隔回到快档"
            f"（{int(o.fast_delay_min or 20)}-{int(o.fast_delay_max or 30)}s）"
        )

    def _pick_delay(self) -> tuple[int, int, str]:
        """决定这一条要等多久

        优先级（从高到低）：
        1. **网页上当场调的间隔** → 用它（用户显式指定，优先级最高）。
           但当前是慢档时至少不低于慢档下限 —— 用户调快也得被风控兜住。
        2. **自适应**：
           · 慢档（刚撞过验证码/软风控）→ slow_delay_*
           · 否则 → fast_delay_*
        3. 都不是 → 配置里的 min_delay / max_delay
        """
        o = self.cfg.outreach
        slow = self._is_slow_mode()
        u_lo, u_hi = self._delay_min, self._delay_max
        if u_lo is not None and u_hi is not None:
            lo, hi = int(u_lo), int(u_hi)
            if slow:
                lo = max(lo, int(o.slow_delay_min or 90))
                hi = max(hi, int(o.slow_delay_max or 120))
            return max(1, lo), max(1, hi), "网页指定的间隔"
        if getattr(o, "adaptive_delay", True):
            if slow:
                return (int(o.slow_delay_min or 90), int(o.slow_delay_max or 120),
                        "慢档（撞过风控，自动退避）")
            return (int(o.fast_delay_min or 20), int(o.fast_delay_max or 30),
                    "快档（自适应）")
        return int(o.min_delay or 45), int(o.max_delay or 120), "配置里的间隔"

    def _pick_work(self, works: list[dict]) -> Optional[dict]:
        """挑一条留言的作品：优先最近 recent_days 天内发的，退而取最新一条"""
        if not works:
            return None
        days = int(self.cfg.outreach.recent_days or 120)
        now = time.time()
        fresh = [w for w in works if now - float(w.get("create_time") or 0) <= days * 86400]
        if not fresh:
            self.log(f"  ℹ️ 近 {days} 天没有新作品，用最新的一条")
            fresh = works[:3]
        fresh.sort(key=lambda w: float(w.get("create_time") or 0), reverse=True)
        return fresh[0] if fresh else None

    # ================================================================
    # 状态回写
    # ================================================================

    def _set_status(
        self, lead: dict, status: str, error: str = "", synced_status: str = ""
    ) -> None:
        """回写本地 + 飞书

        干跑时**完全不改状态**（本地也不改）。
        干跑只是验证「能不能找到人、能不能挑到作品、话术长什么样」，
        一旦把状态写成 searching/found，这条线索就会卡在队列外——
        回拉也不会把它改回 pending（本地相对上次同步的值变了，走「跳过」分支），
        下一轮真跑时这些线索就再也不会被处理。
        多机共用一张飞书表时更危险：干跑会把另一台机器写的真实触达状态盖掉。

        ``synced_status``：把「上次同步进飞书的状态」对齐到当前值。

        ⚠️ 对齐**必须等飞书真的写成功**（见 ``_push_feishu_status`` 的 on_ok）：
        那个标记是回拉判断「本地改过没有」的唯一依据。
        早对齐（本地刚改、飞书还是旧值）会让回拉以为「本地没改过」→
        采纳飞书端那个**还没更新**的旧值 → 把刚跳过的线索又放回队列。

        实测 2026-11-13：一条刚跳过的线索在下一轮又被搜了一遍
        （计数 1→2），就是因为本地已对齐、飞书异步还没写进去。
        """
        if self._dry:
            return

        try:
            self.st.set_outreach_status(lead["id"], status, error)
        except Exception as e:
            self.log(f"  ⚠️ 本地状态回写失败: {e}")

        try:
            self._push_feishu_status(lead, status, synced_status)
        except Exception as e:
            # 飞书写失败不影响主流程继续跑
            self.log(f"  ⚠️ 飞书状态回写失败: {e}")

    def _control_sec_uid(self) -> str:
        """挑一个「必然存在」的对照账号（自家门店号）

        用它来判断「页面说不存在」是**他真没了**还是**我们被降级了**。
        门店官方号的主页一定在（我们自己天天在用）。

        找不到就用空字符串 —— 那时**不下**「账号没了」的结论
        （宁可多试几次，也不能冤死一个真客户）。
        """
        for m in (getattr(self.cfg, "monitors", []) or []):
            sec = (getattr(m, "sec_user_id", "") or "").strip()
            if sec:
                return sec
        return ""

    def _bump_works_fail(self) -> int:
        """记一次「作品列表抓不到」，返回**跨轮累计**的次数

        计数存在 DB 里（outreach_speed 表），所以：
          · 跨轮累计 → 即时触达每轮只处理 1 条也能累计到阈值
          · 服务重启也不丢 → 通道还坏着，重启后第一次失败就知道
        """
        try:
            return int(self.st.bump_works_fail())
        except Exception:
            return 1

    def _synced_marker(self, lead: dict, outreach_status: str) -> str:
        """生成「上次同步进飞书的状态」标记（处理状态|触达状态）

        回拉判断「本地这次有没有自己改过」全靠这个标记。
        跳过是**留给人工验证**的状态：人工在飞书表里把它改回「待触达」，
        回拉必须能采纳 —— 所以标记要跟当前值一致，
        否则回拉永远认为「本地改过」，人工的改动永远不生效。
        """
        from ..notify.bitable import STATUS_LABELS

        st = STATUS_LABELS.get(lead.get("status") or "", "待处理")
        return f"{st}|{FEISHU_STATUS.get(outreach_status, outreach_status)}"

    def _push_feishu_status(self, lead: dict, status: str,
                            synced_status: str = "") -> None:
        """把「触达状态」写回飞书多维表格（**异步**，不阻塞触达）

        复用 notify.bitable 的写入器，用 patch_fields 只改这一个字段——
        不能用整体替换（会把销售改过的「处理状态」清掉）。

        ⚠ 为什么不是直接同步调：飞书走 lark-cli 子进程，实测一次 1.4 秒，
        每条线索要写 3 次 → 每条白等 4.2 秒。改成后台线程排队写。

        ``synced_status`` 非空时，**写成功之后**才把本地的同步标记对齐
        （对齐早了会被回拉误判成「本地没改过」→ 采纳飞书的旧值）。
        """
        record_id = lead.get("bitable_record_id") or ""
        if not record_id:
            return
        text = FEISHU_STATUS.get(status, status)
        marker = synced_status

        def _on_ok() -> None:
            if not marker:
                return
            try:
                self.st.set_synced_status(lead["id"], marker)
            except Exception as e:
                self.log(f"  ⚠️ 同步标记更新失败: {e}")

        self._feishu.push(record_id, {"触达状态": text}, on_ok=_on_ok)

    # ================================================================
    # 主流程
    # ================================================================

    def run(
        self,
        limit: Optional[int] = None,
        dry_run: Optional[bool] = None,
        only: Optional[list[str]] = None,
        use_session: bool = True,
        delay_min: Optional[float] = None,
        delay_max: Optional[float] = None,
        sort_by: Optional[str] = None,
    ) -> dict:
        """跑一轮触达

        Args:
            limit: 本轮最多处理几条（默认取配置 max_per_run）
            dry_run: 干跑（默认取配置 dry_run，**默认是 True**）
            only: 只处理指定的抖音号
            use_session: 复用常驻浏览器（省掉每次重开窗口的十几秒）
            delay_min / delay_max: 本轮的两条之间间隔（秒），留空用配置里的
            sort_by: 本轮排序（recent=最近抓到优先 / intent=高意向优先），
                留空用配置里的
        """
        o = self.cfg.outreach
        dry = bool(o.dry_run if dry_run is None else dry_run)
        self._dry = dry
        self._silent_blocks = 0
        # 本轮「只处理这些抖音号」的名单（空集合 = 不限）。
        #
        # ⚠ 2026-12-22 必须有这个：插队逻辑（``_promote_hot_leads``）每处理一条
        # 之前会**重新查一遍队列**，那一查不带 only 过滤 → 会把别的线索换上来，
        # 指定的线索反被 pop 掉（实测：指定 A，实际处理了 B）。
        # 即时触达线上跑的就是 ``run(limit=1, only=[did])`` → 同一个坑。
        self._only_set: set[str] = set()
        # 每轮从头开始（同一个 worker 对象可能被复用跑多轮）
        self.stop_reason = ""
        self._stop_kind = ""
        self._stop_diag = ""
        # 本轮的临时间隔覆盖（网页上当场调，不写回配置）
        self._delay_min = delay_min
        self._delay_max = delay_max
        per_run = int(limit or o.max_per_run or 10)
        # ⚠️ 2026-11-27：daily_limit 改成 **0 = 不限**（用户要求「不要设限制，
        #   可以一直触达」）。
        #   原来写的是 `int(o.daily_limit or 30)` —— **0 会被当成 30**！
        #   （`or` 只对 None/False/空串生效，0 是 falsy → 整条被吞掉。）
        #   所以这里必须显式取值，0 就是 0（不限）。
        daily_limit = int(o.daily_limit if o.daily_limit is not None else 30)
        t_run = time.time()

        sent_today = self.st.sent_today()
        if not dry and daily_limit > 0 and sent_today >= daily_limit:
            msg = f"今天已发 {sent_today} 条，达到每日上限 {daily_limit}，收工"
            self.log(msg)
            return {"ok": True, "stopped": msg, "total": 0, "sent": 0,
                    "failed": 0, "skipped": 0, "daily_limit_reached": True}

        # ---- 1) 取名单 ----
        self.log("① 读取待触达线索…")
        # 上一轮崩了 / 被杀时，手上那条会停在「搜索中 / 已定位」——
        # 那不是终态，队列只挑 pending → 这条就永远没人管了（实测卡了 3 条）。
        # 每轮开头兜一次底。
        try:
            stuck = self.st.release_stuck_leads()
            if stuck:
                self.log(f"   ↩ 把 {stuck} 条卡住的线索退回队列（上一轮中断留下的）")
        except Exception as e:
            self.log(f"   ⚠️ 清理卡住的线索失败: {e}")
        # ⚠⚠ ``_only_set`` 必须在**查询之前**设好（2026-12-24 生产实测）
        #
        #   ``_touch_since()`` / ``_touch_until()`` 会看 ``self._only_set``，
        #   决定要不要用批次范围（created_at 的上下界）过滤。
        #   原来 ``_only_set`` 是在查询**之后**才赋值 →
        #   查询时它还是空的 → 批次范围**照样生效** → 新线索（今天创建的）
        #   被滤掉 → 后面再按 only 过滤时名单里已经没有它了。
        #
        #   后果（即时触达彻底跑不了）：
        #   新线索入队 → ``run(limit=1, only=[did])`` →
        #   日志「只处理指定的 0 条」→「跑偏了：实际处理 （一条都没处理）」
        #   → 重试 3 次 → 放弃。**新线索即时触达全部失效。**
        #
        #   顺序：先认下 only，再查询（查询才知道该不该用批次范围）。
        if only:
            only_set = {str(x).strip().lower() for x in only if str(x).strip()}
            self._only_set = only_set
        leads = self.st.pending_leads(
            intent_levels=list(o.intent_levels or []),
            stores=list(o.stores or []),
            min_score=float(o.min_score if hasattr(o, "min_score") else 0),
            # 本轮临时覆盖排序方式，留空用配置里的
            sort_by=str(sort_by or o.sort_by or "recent"),
            since=self._touch_since(),
            until=self._touch_until(),
        )
        dedupe_days = int(o.dedupe_days or 30)

        if only:
            leads = [ld for ld in leads if str(ld.get("display_id") or "").lower() in only_set]
            self.log(f"   只处理指定的 {len(leads)} 条")

        picked: list[dict] = []
        skipped = 0
        skipped_no_dm = 0
        # 私信额度还剩多少（决定「私信发不出去」的线索这轮能不能碰）
        try:
            dm_left = self._dm_quota_left()
        except Exception:
            dm_left = 0
        # 今天已经因为「私信发不出去」退回过的线索（**今天的事实**，不是历史标记）
        try:
            dm_wait_today = self.st.dm_wait_display_ids_today()
        except Exception:
            dm_wait_today = set()
        for ld in leads:
            if self.st.recent_touch_days(ld["display_id"], dedupe_days):
                skipped += 1
                continue
            # ⚠ 私信额度用完 + 这条今天已经因此退回过 → 这轮**没法触达**（2026-12-24）
            #
            # 以前照样把它挑进来 → 每条都要开主页、搜人、翻作品 →
            # 最后发现「私信额度用完」再退回队列 → **纯浪费**。
            # 实测：6 小时内产生了 240 条这样的 dm_wait 记录，
            # 每一轮都在重做这些注定失败的动作（还加重风控）。
            #
            # ⚠ 只在**批量**这一路生效：即时触达走 ``only=[某条]``，
            #   那条是用户/系统当下要处理的人，不能因为「额度用完」就当没看见
            #   （而且那样会让即时触达误判成「跑偏」）。
            #
            # 它们**不会丢**：还在 pending 里，额度恢复后自然被挑中。
            if (not only) and dm_left <= 0 \
                    and str(ld.get("display_id") or "") in dm_wait_today:
                skipped_no_dm += 1
                continue
            picked.append(ld)
            if len(picked) >= per_run:
                break

        # 不限（daily_limit <= 0）时，本轮就按 per_run 走，不用算剩余额度
        budget = (per_run if (dry or daily_limit <= 0)
                  else min(per_run, max(0, daily_limit - sent_today)))
        picked = picked[:budget]

        limit_txt = "不限" if daily_limit <= 0 else str(daily_limit)
        self.log(
            f"   待触达 {len(leads)} 条 → 本次挑 {len(picked)} 条"
            f"（跳过 {skipped} 条：{dedupe_days} 天内已触达"
            + (f"；{skipped_no_dm} 条私信额度用完，等额度恢复" if skipped_no_dm else "")
            + "）；"
            f"今日已发 {sent_today}/{limit_txt}"
        )
        self._emit(type="start", total=len(picked), dry_run=dry)

        summary = {
            "ok": True, "total": len(picked), "sent": 0, "failed": 0,
            "skipped": skipped, "dry": 0, "dry_run": dry, "stopped": "",
            "not_found": 0, "messaged": 0,
            # 这一轮实际处理了哪几条抖音号（给即时触达核对用）
            "touched": [],
            # 「退回队列」的条数（2026-11-27 加）
            #
            # 为什么要单独列出来：以前一轮跑完只显示
            # 「发 0 私信 0 干跑 0 失败 0 跳过 0」——
            # 线索其实是被**退回队列**了（通道坏了/私信停了），但那行全是 0，
            # 看着像「什么都没发生」。用户看到这种行会以为程序在装死。
            # 通道坏掉的时候，**必须一眼看得出「有东西被挡住了」**。
            "retry": 0,
        }
        if not picked:
            self.log("没有要处理的线索，结束")
            return summary

        run_id = self.st.start_run(dry)
        consecutive_errors = 0
        # 每条线索「撞验证后重试」的次数（lead_id → 次数）
        # 用来给「验证过了立刻回头重试」加个上限，防止
        # 「验证→重试→又弹验证→再验证」变成死循环。
        lead_retries: dict[int, int] = {}
        # 连续「搜不到人」的条数——只用来打日志提醒，不再拿它判断「搜索坏了」
        # （2026-11-13 用户纠正：搜不到就该跳过继续触达，别在这儿掐断整轮）
        consecutive_not_found = 0
        # 连续几条「作品列表抓不到」（2026-11-26 加）
        #
        # 跟「搜不到人」完全两回事：
        #   搜不到人 = 这个抖音号废了（正常业务结果）
        #   抓不到作品 = **平台把作品接口降级了**（我们的通道坏了）
        # 后者必须停手 + 叫人，不然每条都会走「没作品→私信」，
        # 把本来有作品的客户一个个私信消耗掉（实测 543 条误判）。
        #
        # ⚠ 计数存在 **DB** 里（跨轮累计），不是本轮的局部变量：
        #   「即时触达」每轮只处理 1 条 → 每轮最多失败 1 次 →
        #   本地变量永远到不了阈值 → 熔断从来没触发过（2026-11-27 实测）。
        sent_in_run = 0
        max_err = int(o.fail_stop_threshold or 3)

        profile_dir = pathlib.Path(o.profile_dir or "data/outreach_profile")
        if not profile_dir.is_absolute():
            profile_dir = pathlib.Path.cwd() / profile_dir
        shots = profile_dir.parent / "outreach_shots"

        # ---- 2) 开浏览器 ----
        session = Session if use_session else None
        reused = bool(session and session.alive())
        self.log("② 复用常驻浏览器…" if reused else "② 启动浏览器（窗口在屏幕外）…")

        try:
            with self._page_ctx(profile_dir, bool(o.headless), session) as page:
                self._page = page
                dy = Douyin(page, shot_dir=shots, log=self.log)
                # 告诉浏览器层「我们的 profile 在哪」——
                # 卡死救援时要靠它只杀**我们自己的**浏览器（2026-12-24）
                #
                # ⚠ 用赋值而不是构造参数：测试里把 Douyin 换成了只接受
                #   3 个参数的替身，构造参数会直接把那些测试打挂。
                try:
                    dy.profile_dir = str(profile_dir)
                except Exception:
                    pass
                # 给它一个「必然存在」的对照账号（自家门店号）——
                # 用来分清「页面说这个人不存在」是**他真没了**还是**我们被降级了**
                # （降级壳页里也写着「用户不存在」，不对照就会冤死真客户）。
                dy.set_control_account(self._control_sec_uid())
                # 存一份：等人工验证时要靠它判断「验证码是不是已经过了」
                self._dy = dy
                if not dy.cookies_ok():
                    self.stop_reason = "未登录：浏览器 profile 里没有 sessionid，先扫码登录"
                    self._stop_kind = KIND_LOGIN
                    self.log(f"❌ {self.stop_reason}")
                    self.st.finish_run(run_id, note=self.stop_reason,
                                       kind=self._stop_kind)
                    summary.update({"ok": False, "stopped": self.stop_reason, "need_login": True})
                    self._emit(type="need_login")
                    return summary

                idx = 0
                while idx < len(picked):
                    if self.stop_reason:
                        break
                    # 连续模式：新进来的线索插队（见 _promote_hot_leads）
                    if getattr(o, "auto_continuous", False):
                        self._promote_hot_leads(picked, idx)
                    lead = picked[idx]
                    idx += 1
                    # 记下这一轮**实际处理了谁**（即时触达要拿它核对：
                    # 指定的那条有没有真的被处理，见 src/outreach/instant_trigger.py）
                    summary.setdefault("touched", []).append(
                        str(lead.get("display_id") or ""))
                    # 记下「手上正在处理哪条」——
                    # 轮次异常结束时靠它把这条退回队列（见 _release_current_lead）
                    self._current_lead = lead
                    self.log(
                        f"\n[{idx}/{len(picked)}] {lead['display_id']}　{lead.get('nickname') or ''}"
                        f"　{lead.get('car_model') or '车型未知'}　{lead.get('intent_level') or ''}"
                    )
                    # 告诉控制台「现在正在处理第几条」，进度条才有东西可画
                    self._emit(type="current", lead=lead, index=idx,
                               total=len(picked))
                    # 告诉浏览器层「当前是哪条线索」——
                    # 卡死时看门狗的告警里要能看出是哪条（2026-12-24）
                    try:
                        dy.set_current_lead(
                            f"{lead.get('display_id') or ''} "
                            f"{lead.get('nickname') or ''}".strip()
                        )
                    except Exception:
                        pass
                    try:
                        self._handle_one(dy, lead, summary)
                        consecutive_errors = 0
                        consecutive_not_found = 0
                    except RiskControl as e:
                        # 优先用异常自带的类型（只有一套判据），
                        # 老异常没有 kind 时再退回关键词判断。
                        kind = normalize_kind(getattr(e, "kind", "")
                                              or self._risk_kind(str(e)))
                        self.stop_reason = f"触发风控：{e}"
                        self._stop_kind = kind
                        self.log(f"🛑 {self.stop_reason}，立即停止")
                        self._emit(type="risk", lead=lead, error=str(e), kind=kind)

                        # 撞过风控 → 间隔切慢档并记住（见 _enter_slow_mode）
                        # 抖音开始要验证/限流，说明频率踩线了，
                        # 下一轮继续按快档跑等于加速把号搞废。
                        self._enter_slow_mode(f"{kind}: {str(e)[:60]}")

                        # 验证码要人工过：叫人 + 把窗口叫回来 + 停下等他。
                        # 注意这跟「账号被限流」是两回事：
                        # 限流是平台不给过了，验证码是平台要你证明你是人。
                        if kind == KIND_VERIFY:
                            self._bring_window_back()
                            self._notify_risk(KIND_VERIFY, str(e), lead)
                            if self._wait_for_human(str(e)):
                                # 人工验证完了 → **回头重试这一条**，不是跳到下一条。
                                #
                                # 为什么（2026-11-13 用户反馈「触发了验证的抖音号好像被直接跳过了」）：
                                #   验证码就是在**搜这个人**的时候弹的——人已经找到门口了，
                                #   验证一过就该马上去敲他的门。跳到下一条 = 这个人白排一次队，
                                #   还得再等下一轮（队列里几十个人，轮到他可能是一小时后）。
                                try:
                                    # 搜索阶段这条路径以前**没清**验证状态：
                                    # 粘住的话，下一条线索刚开跑就被自己的旧状态拦死
                                    # （跟发送阶段 2026-11-11 踩的是同一个坑）。
                                    dy.clear_verify()
                                except Exception:
                                    pass
                                self._set_status(lead, STATUS_PENDING, "验证码已人工处理，重新排队")
                                self.stop_reason = ""
                                self._stop_kind = ""
                                self._notify_resumed(lead)
                                retries = lead_retries.get(lead["id"], 0) + 1
                                lead_retries[lead["id"]] = retries
                                max_retry = max(1, int(getattr(o, "verify_retry_max", 2) or 2))
                                if retries <= max_retry:
                                    # idx 在上面已经 +1 过，这里 -1 退回来 → 回头处理同一条
                                    idx -= 1
                                    self.log(f"↩ 验证已通过，回头重试这条（{retries}/{max_retry}）")
                                else:
                                    self.log(
                                        f"↩ 验证已通过，但这条重试 {retries} 次仍撞验证，"
                                        f"留在队列里下轮接着来"
                                    )
                                continue
                            self.stop_reason = f"验证码未人工处理：{e}"
                            # 没人管 → 进「验证冷却」：接下来一段时间不搜任何东西。
                            #
                            # 为什么（2026-11-13 实测）：
                            #   17:41 撞验证 → 18:00 超时结束
                            #   18:09 立刻重开一轮 → 18:10 又撞（抖音还在冷却期里）
                            #   两轮全白跑。冷却期内硬冲只是重复撞墙，
                            #   还会把冷却期越拖越长。
                            self._enter_verify_cooldown(str(e))
                        else:
                            # 限流/软风控：直接停，而且**必须通知人**。
                            # 以前只有验证码分支发飞书，软风控停了却一声不吭，
                            # 用户在网页上只看到一行日志，既不知道发生了什么，
                            # 也不知道该怎么办（扫码也没用，限流不是登录问题）。
                            self._notify_risk(kind, str(e), lead)
                            self._set_status(lead, STATUS_FAILED, str(e))
                            summary["failed"] += 1
                        break
                    except NotLoggedIn as e:
                        # 登录态没了 → 叫人扫码（这个是能解决的！）
                        self.stop_reason = f"登录失效：{e}"
                        self._stop_kind = KIND_LOGIN
                        self.log(f"🛑 {self.stop_reason}")
                        self._emit(type="risk", lead=lead, error=str(e), kind=KIND_LOGIN)
                        self._notify_risk("login", str(e), lead)
                        self._set_status(lead, STATUS_FAILED, str(e))
                        summary.update({"ok": False, "need_login": True})
                        break
                    except NoWorks as e:
                        # 没作品是正常情况（大量普通用户），记账但不打断节奏
                        # （搜到人了 → 搜索是通的，不算「搜不到」）
                        consecutive_not_found = 0
                        summary["skipped"] += 1
                        self.log(f"  ⏭️ {e}")
                        self._set_status(lead, STATUS_SKIPPED, str(e))
                        self._emit(type="skipped", lead=lead, error=str(e))
                    except DmUnavailable as e:
                        # 私信通道**临时**不可用（额度用完 / 正在冷却 / 发不出去）
                        # （2026-11-27 用户要求：「私信可以设置上限，
                        #   但是私信停了，触达不要停」）
                        #
                        # 这条要**退回 pending**，不能判死：
                        #   私信停是**我们这边**的临时状态（额度到头 / 平台限流），
                        #   跟这个人能不能被联系没关系。
                        #   以前抛 NoWorks → skipped 终态 → 这人再也不会被留言。
                        #
                        # 同时：私信停**不停整个触达** ——
                        #   有作品的线索走留言，跟私信额度毫无关系，照发。
                        #
                        # 再加一条冷却标记（outreach_records.status='dm_wait'）：
                        #   退回 pending 的线索排序位置不变 → 下一轮又从队头挑中它，
                        #   白花 20 秒重搜一遍。记一笔 dm_wait 让队列先晾它 30 分钟，
                        #   免得私信一停、整轮在原地打转把留言也拖住。
                        consecutive_not_found = 0
                        summary["retry"] = summary.get("retry", 0) + 1
                        self.log(f"  ⏭️ {e}")
                        self._set_status(lead, STATUS_PENDING, str(e))
                        try:
                            self.st.add_touch(
                                lead_id=lead["id"],
                                record_id=lead.get("bitable_record_id") or "",
                                display_id=lead["display_id"],
                                nickname=lead.get("nickname") or "",
                                sec_uid=lead.get("sec_uid") or "",
                                channel="dm", status="dm_wait", error=str(e)[:200],
                            )
                        except Exception as te:
                            # 冷却标记写不进去也不能影响触达本身
                            self.log(f"  ⚠️ 私信冷却标记写入失败（不影响本轮）: {str(te)[:80]}")
                        self._emit(type="retry", lead=lead, error=str(e))
                    except WorksUnreachable as e:
                        # 作品列表**抓不到** —— 不是「这个人没作品」（2026-11-26 加）
                        #
                        # 这条必须：
                        #   ① 退回 pending（**不消耗**：不私信、不跳过、不标记 no_works）
                        #   ② 计入「作品通道不健康」计数
                        #   ③ 连续 N 条 → 停手 + 飞书告警（平台把作品接口降级了）
                        #
                        # 以前没有这个分支：「抓不到」被当成「没作品」→
                        # 私信 + 永久标记 no_works → 有作品的人被私信顶掉，
                        # 而且再也不会留言（实测 543 条误判，抽样 64% 是错的）。
                        consecutive_not_found = 0
                        # ⚠ 计数是**跨轮**累计的（存在 DB 里），不是本轮的局部变量。
                        #   原因（2026-11-27 实测）：「即时触达」每轮只处理 1 条
                        #   新线索 → 每轮最多失败 1 次 → 永远到不了阈值 3 →
                        #   熔断从来没触发过 → 作品接口降级了大半小时，
                        #   飞书一张卡片都没发，用户完全不知情。
                        consecutive_works_fail = self._bump_works_fail()
                        summary["retry"] = summary.get("retry", 0) + 1
                        # ⚠ 这是**通道**的问题，不是这一条线索的问题（2026-12-23）
                        #
                        # 以前这条线索退回 pending 之后就**离开了即时触达队列**
                        # → 静默停在「待触达」，而通道还坏着 →
                        # 用户看到的就是「今天的线索一条都没发出去」。
                        #
                        # 触发器（instant_trigger）靠这个标记判断：
                        # 「这是会话级故障 → 全通道退避 + 这条线索放回队列等恢复」。
                        summary["session_blocked"] = True
                        summary["session_error"] = str(e)
                        self.log(f"  ⏭️ {e}")
                        self._set_status(lead, STATUS_PENDING, str(e))
                        self._emit(type="retry", lead=lead, error=str(e))
                        thr = int(getattr(o, "works_fail_stop_threshold", 3) or 3)
                        if consecutive_works_fail >= thr:
                            # ⚠ 不能在这里 raise RiskControl：
                            #   except 块里抛出的异常**不会**被同一个 try 的
                            #   其他 except 接住 → 会直接冲出整个 run()。
                            #   所以这里内联停手（跟 RiskControl 分支一个路数）。
                            #
                            # 诊断按**证据**分两种（2026-11-27 实测）：
                            #   session  → 主页压根没渲染 → 整个会话被降级
                            #   endpoint → 作品接口回空响应体 → 这一条路被挡
                            _kind = str(getattr(e, "diag", "") or "")
                            if _kind == "session":
                                _cause = ("抖音给我们看的**主页没渲染出来**"
                                          "（对照账号也打不开 → 整个会话被降级；"
                                          "资料接口说账号还在 → 只是这个页面没加载）")
                                _fix = ("这不是验证码、也不是登录问题；"
                                        "等它自己恢复，或换个网络（手机热点）再试")
                            elif _kind == "endpoint":
                                _cause = ("抖音不给作品列表的请求了"
                                          "（会话正常、资料拿得到，只有取作品这条路没响应）")
                                _fix = "等它自己恢复，或换个网络（手机热点）再试"
                            else:
                                _cause = "作品列表抓不到"
                                _fix = "等它自己恢复，或换个网络（手机热点）再试"
                            msg = (f"连续 {consecutive_works_fail} 条线索取不到作品/主页"
                                   f"（{_cause}）"
                                   f"，已停手 —— {_fix}；"
                                   "线索一条没丢（都退回队列了），别重登、别重跑")
                            self.stop_reason = msg
                            self._stop_kind = KIND_WORKS
                            self._stop_diag = _kind
                            self.log(f"🛑 {msg}")
                            self._emit(type="risk", lead=lead, error=msg,
                                       kind=KIND_WORKS, diag=_kind)
                            self._notify_risk(KIND_WORKS, msg, lead, diag=_kind)
                            # 线索保持 pending（**不是失败**）—— 它没被联系过，
                            # 通道恢复后还会走留言。
                            break
                    except LeadNotFound as e:
                        # 这个人搜不到 —— **正常业务结果，不是故障**。
                        #
                        # 以前它抛的是普通 DouyinError，落进「连续异常」计数，
                        # 3 条搜不到就停手。但线索池里大量抖音号本来就失效了
                        # （改名/注销/被隐藏），拿正常数据当异常，
                        # 等于因为坏数据把整轮掐断，效率极低。
                        #
                        # 所以这里**不计入** consecutive_errors，
                        # 也不会触发「连续 N 次异常，主动停手」。
                        consecutive_not_found += 1
                        summary["not_found"] = summary.get("not_found", 0) + 1
                        summary["skipped"] += 1
                        self.log(f"  ⏭️ {e}")
                        # 「这一次没搜到」≠「这个人没了」：
                        #   抖音一次只给 6~10 个人，目标常在第 2、3 页；
                        #   而且搜索结果是概率性的（同号 18:36 搜不到、18:50 搜得到）。
                        # 实测（2026-11-13）：抽查 4 个「搜不到」的号，3 个当场就搜到了。
                        # 所以先标成 not_found —— 留在队列里、排在一堆正常线索**后面**，
                        # 等正常线索做完了再回头重试。
                        #
                        # 但「永远可重试」也有代价：失效的抖音号每轮都被捞出来重搜，
                        # 白占名额还永远不消失。所以记一个**累计次数**：
                        # 搜够 N 次还搜不到 → 多半这人真搜不到了（改名/注销/被隐藏），
                        # 跳过（终态），留给人工验证（用户 2026-11-13 指示）。
                        nf_count = 0 if self._dry else self.st.bump_not_found(lead["id"])
                        nf_threshold = int(getattr(o, "not_found_skip_threshold", 3) or 3)
                        if nf_count >= nf_threshold:
                            note = f"连续 {nf_count} 次搜不到这个人，已跳过待人工验证"
                            self.log(f"  🚫 {note}")
                            # 同步标记对齐到当前值 —— 回拉据此判断「本地改过没」。
                            # 不对齐的话，销售在飞书表里把它改回「待触达」永远不生效，
                            # 而「跳过 → 人工验证 → 放回队列」正是这个状态存在的意义。
                            self._set_status(
                                lead, STATUS_SKIPPED, note,
                                synced_status=self._synced_marker(lead, STATUS_SKIPPED),
                            )
                            self.st.add_touch(
                                lead_id=lead["id"], record_id=lead.get("bitable_record_id") or "",
                                display_id=lead["display_id"], nickname=lead.get("nickname") or "",
                                status="skipped", error=note,
                            )
                            self._emit(type="skipped", lead=lead, error=note)
                        else:
                            self._set_status(lead, STATUS_NOT_FOUND, str(e))
                            # ⚠ 干跑**不写触达记录**（2026-11-27 修）：
                            #   「干跑完全不改状态」是这套的规矩，
                            #   但这条路径以前照写 not_found 记录 →
                            #   干跑一次，触达记录里就多一条「搜不到这个人」，
                            #   后面复盘时看着像真发生过。
                            if not self._dry:
                                self.st.add_touch(
                                    lead_id=lead["id"], record_id=lead.get("bitable_record_id") or "",
                                    display_id=lead["display_id"], nickname=lead.get("nickname") or "",
                                    status="not_found", error=str(e),
                                )
                            self._emit(type="skipped", lead=lead, error=str(e))
                        # ⚠ 这里**不停手**（2026-11-13 用户反馈纠正）：
                        #   「是不是转牛角尖了，一直在搜索搜不到的人，然后一直触发风控？
                        #     按现在的方法，搜不到应该就是真的搜不到了，继续去触达呀」
                        #
                        # 老逻辑是「连续 N 条都搜不到 → 判定搜索坏了 → 停手 + 切慢档」。
                        # 现在这个判定**既不准又致命**：
                        #   · 不准 —— 搜索正常返回 17~19 个候选，只是号码对不上，
                        #     这跟「搜索接口坏了」完全是两回事（现在能按证据分三态了）
                        #   · 致命 —— 一停手就是**整轮 0 产出**，还能顺手把账号拖进慢档
                        #     （90~120 秒一条）。实测 2026-11-13 下午：连续两轮
                        #     「发 0　跳过 5」，13 分钟一条没发出去，
                        #     而同一批里真正能触达的人排在第 30 位，一轮都轮不到。
                        #
                        # 搜索真坏了有**专门的信号**，不需要靠连续数去猜：
                        #   · 限流   → SearchUnavailable → 停手
                        #   · 没跑起来 → SearchNotReady  → 重试
                        # 「搜不到人」是**数据问题**，不是平台问题 → 跳过、继续做下一个。
                        consecutive_not_found += 1
                        if consecutive_not_found % 5 == 0:
                            self.log(
                                f"  ℹ️ 已经有 {consecutive_not_found} 条连续搜不到人"
                                f"（不是搜索坏了，是这些号在抖音上真搜不到）——继续做下一条"
                            )
                    except SearchNotReady as e:
                        # 搜索**动作没在页面上跑起来** —— 这不是限流！
                        #
                        # 为什么不能按限流处理（2026-11-13 现场日志）：
                        #   12:36:58  判「搜索接口被限流」（探针搜「小米」也空）
                        #   12:38:31  同样的搜索 **16.7 秒就成功了**
                        # 抖音的限流窗口活不过 90 秒，把它当铁证 →
                        #   · 白等 90~120 秒慢档
                        #   · 线索退回 pending
                        #   · 一轮下来少触达一批人
                        #
                        # 而「动作没跑起来」是**我们自己没把搜索做出来**
                        #（页面没渲染完 / 回车没触发 / 点 tab 没点上），
                        # 退避对它一点用没有。
                        #
                        # 所以：不切慢档，退回 pending 下一轮再试。
                        # 但仍然计入连续异常 —— 连续多次都做不出搜索，
                        # 说明浏览器/页面出了真问题，该停下来等人看一眼。
                        consecutive_errors += 1
                        consecutive_not_found = 0
                        summary["skipped"] += 1
                        self.log(f"  🔁 {e}（不是限流，下轮再试）")
                        self._set_status(
                            lead, STATUS_PENDING,
                            f"搜索没跑起来，下轮重试：{str(e)[:80]}",
                        )
                        self._emit(type="failed", lead=lead, error=str(e))
                        if consecutive_errors >= max_err:
                            self.stop_reason = (
                                f"连续 {consecutive_errors} 条都做不出搜索"
                                f"（搜索动作没跑起来，不是限流），主动停手"
                            )
                            self._stop_kind = KIND_SEARCH
                            self.log(f"🛑 {self.stop_reason}")
                            self._emit(type="risk", lead=lead,
                                       error=self.stop_reason, kind=KIND_SEARCH)
                            break
                    except SearchUnavailable as e:
                        # 搜索接口返回空、而且**没有**「要求验证」的信号
                        # → 多半是抖音 web 端搜索被限流了。
                        #
                        # 注意区分两种「搜索为空」（2026-11-12）：
                        #   · 接口明说 verify_check（要过拼图验证）
                        #     → 上面 RiskControl 分支已经接住，叫人过验证、继续跑
                        #   · 接口啥也没说，探针也空 → 这里，接口真的被限流/故障
                        #
                        # 后者必须当真故障处理：连续几次都这样就停手，
                        # 别再拿搜索次数去撞抖音的风控。
                        # （账号本身是好的，所以**不触发账号限流冷却**——
                        #   那种情况扫码也没用，方向完全错。）
                        consecutive_errors += 1
                        consecutive_not_found = 0
                        summary["failed"] += 1
                        self.log(f"  ❌ {e}")
                        # 搜索接口被限流 → 切慢档。
                        # 为什么：限流就是「你搜太频繁了」的信号，这时候继续快档
                        # 等于拿限流去撞限流，越撞越死（实测：每分钟空撞一轮，
                        # 一小时下来把 100 多条线索全判了死刑）。
                        self._enter_slow_mode(f"search: {str(e)[:60]}")
                        # ⚠ 这里**不能**把线索标成 failed。
                        #
                        # 搜索接口被限流是**平台侧的故障**，跟这个人有没有效毫无关系
                        # （同一个人换个时间可能就搜得到，限流是随机窗口）。
                        # 而待触达队列只挑 outreach_status='pending'——
                        # 一旦标成 failed，这条线索就**永久出局**，再也不会被触达。
                        # 每撞一次限流就悄悄吃掉一批线索，等于静默的数据损失
                        # （实测 2026-11-13：「测试昵称F」只是撞上一次搜索限流就被标 failed）。
                        #
                        # 所以设回 pending，下一轮接着试。
                        # 30 天去重靠 outreach_records，不靠这个状态，所以不会重复打扰。
                        self._set_status(
                            lead, STATUS_PENDING,
                            f"搜索接口被限流，稍后重试：{str(e)[:80]}",
                        )
                        self._emit(type="failed", lead=lead, error=str(e))
                        if consecutive_errors >= max_err:
                            self.stop_reason = (
                                f"搜索接口连续 {consecutive_errors} 次返回空"
                                f"（疑似被抖音限流），主动停手"
                            )
                            self._stop_kind = KIND_SEARCH
                            self.log(f"🛑 {self.stop_reason}")
                            self._emit(type="risk", lead=lead,
                                       error=self.stop_reason, kind=KIND_SEARCH)
                            self._notify_risk(KIND_SEARCH, self.stop_reason, lead)
                            break
                    except DouyinError as e:
                        consecutive_errors += 1
                        # 不是 LeadNotFound → 说明人找到了、搜索是通的
                        consecutive_not_found = 0
                        summary["failed"] += 1
                        self.log(f"  ❌ {e}")
                        if _is_transient_error(e):
                            # 偶发的（页面超时、连接被掐断）→ 留在队列里下轮再试，
                            # 别因为一次网络抖动就把这条线索判死刑。
                            self._set_status(
                                lead, STATUS_PENDING,
                                f"临时故障，稍后重试：{str(e)[:80]}",
                            )
                        else:
                            self._set_status(lead, STATUS_FAILED, str(e))
                        self.st.add_touch(
                            lead_id=lead["id"], record_id=lead.get("bitable_record_id") or "",
                            display_id=lead["display_id"], nickname=lead.get("nickname") or "",
                            status="failed", error=str(e),
                        )
                        self._emit(type="failed", lead=lead, error=str(e))
                        if consecutive_errors >= max_err:
                            self.stop_reason = f"连续 {consecutive_errors} 次异常，主动停手（防止把号跑废）"
                            self.log(f"🛑 {self.stop_reason}")
                            break
                    except Exception as e:
                        consecutive_errors += 1
                        consecutive_not_found = 0
                        summary["failed"] += 1
                        self.log(f"  ❌ 未预期错误：{type(e).__name__}: {e}")
                        if _is_transient_error(e):
                            self._set_status(
                                lead, STATUS_PENDING,
                                f"临时故障，稍后重试：{type(e).__name__}: {str(e)[:60]}",
                            )
                        else:
                            self._set_status(
                                lead, STATUS_FAILED,
                                f"{type(e).__name__}: {str(e)[:120]}",
                            )
                        self._emit(type="failed", lead=lead, error=str(e))
                        if consecutive_errors >= max_err:
                            self.stop_reason = f"连续 {consecutive_errors} 次异常，主动停手"
                            break
                    else:
                        if summary.get("sent"):
                            sent_in_run += 1
                            # 干干净净的一条 → 计数够了就把慢档撤掉
                            self._clean_streak += 1
                            self._maybe_exit_slow_mode()

                    # 节奏控制
                    if idx < len(picked) and not self.stop_reason:
                        # ⚠ 新线索优先（2026-11-27 用户要求「及时触达」）：
                        #   批量触达连续跑的时候，即时触达会被
                        #   「已有触达任务在跑」挡住 → 新线索要等整轮跑完
                        #   （一轮 30 条可能十几分钟），那就不叫「及时」了。
                        #   所以这里**主动让路**：有新线索排队就先收工，
                        #   让即时触达先发（剩下的老线索下一轮再说）。
                        if self._有新线索在排队():
                            self.log("  ↩ 有新线索排队，先让即时触达发（老线索下一轮）")
                            break
                        rest_every = int(o.rest_every or 0)
                        if rest_every and sent_in_run and sent_in_run % rest_every == 0:
                            rest = random.randint(int(o.rest_min or 120), int(o.rest_max or 240))
                            self.log(f"  ☕ 已发 {sent_in_run} 条，休息 {rest}s")
                            self._sleep(rest)
                        else:
                            self._sleep_between()

        finally:
            # 轮次异常结束（撞验证超时、进程被杀、抛异常）时，
            # 手上那条线索会停在「搜索中 / 已定位」——这俩都不是终态，
            # 而待触达队列只挑 pending → 这条线索就**永远没人管了**。
            # 实测（2026-11-13）：有 3 条卡在 searching/found 里出不来。
            self._release_current_lead()
            self._page = None
            # ⚠⚠ 必须停掉这个实例的看门狗（2026-12-24 生产实测）
            #
            #   看门狗线程是 daemon 且**永不退出** → 每轮触达新建一个 Douyin
            #   实例，就多一个永生的看门狗。
            #   后果实测（救援阈值修好之后才暴露）：
            #   · 4 个旧实例的看门狗**同时**报陈旧卡死
            #     （elapsed 3156 秒 / 3818 秒，线索却是几小时前的）
            #   · 更危险：旧实例的看门狗会**杀掉新实例正在用的浏览器**
            #     —— 救援是按 profile 杀进程的，不区分新旧实例！
            dy = getattr(self, "_dy", None)
            if dy is not None:
                try:
                    dy.stop_watchdog()
                except Exception:
                    pass
            self._dy = None
            # 飞书状态是后台线程写的 → 收尾时等它排空，
            # 别让「已留言」这种关键状态丢在半路（多机同步要靠它）
            if not self._feishu.flush(timeout=30.0):
                self.log("  ⚠️ 飞书状态还有没写完的（不影响本轮结果）")

        note = self.stop_reason or ("干跑" if dry else "")
        self.st.finish_run(
            run_id, sent=summary["sent"], failed=summary["failed"],
            skipped=summary["skipped"], note=note, kind=self._stop_kind,
            diag=self._stop_diag,
        )
        summary["stopped"] = self.stop_reason
        # 停手的**种类**要结构化带出去（不是靠文案猜）——
        # 自动调度器靠它判断「是等人验证」还是「只是这轮跑完了」，
        # 决定要不要暂停自动触达。靠解析文案迟早会漂。
        summary["stop_kind"] = self._stop_kind
        elapsed = time.time() - t_run
        done = len(picked) or 1
        self.log(
            f"\n本轮结束：发 {summary['sent']}　干跑 {summary['dry']}　"
            f"失败 {summary['failed']}　跳过 {summary['skipped']}"
            f"　退回 {summary.get('retry', 0)}"
            + (f"　停止原因：{self.stop_reason}" if self.stop_reason else "")
        )
        self.log(
            f"⏱ 总耗时 {elapsed/60:.1f} 分钟　平均每条 {elapsed/done:.0f} 秒"
            f"（含条间等待；每条的明细看上面「⏱ 找人/发送/回查」）"
        )
        self._emit(type="done", summary=summary)
        return summary

    # ================================================================
    # 单条线索
    # ================================================================

    def _touch_since(self) -> str:
        """本轮的「只要这个日期之后的线索」限制（空 = 不限）

        ⚠ 指定了抖音号（only）时**不生效** ——
        即时触达走的就是 ``only=[某条]``：那条线索可能早于这个日期
        （比如它昨天被会话故障退回队列、今天才重试），
        被日期卡住就等于「永远发不出去」。
        """
        if getattr(self, "_only_set", None):
            return ""
        return str(
            getattr(self.cfg.outreach, "touch_since", "") or "").strip()

    def _touch_until(self) -> str:
        """本轮的「只要这个时间点之前的线索」限制（空 = 不限）

        ⚠ 指定了抖音号（only）时**不生效** —— 同 ``_touch_since``。

        为什么需要（2026-12-24 实测）：
        用户批的是「只发近 3 天的那一批」，但排序是「最近优先」
        且新线索持续进来 → 每轮挑的都是新线索 → **老积压永远排不上**
        （实测老积压一小时一条没动）。
        """
        if getattr(self, "_only_set", None):
            return ""
        return str(
            getattr(self.cfg.outreach, "touch_until", "") or "").strip()

    def _promote_hot_leads(self, picked: list[dict], idx: int) -> int:
        """把「新进来的线索」换到当前这条前面（连续模式）

        为什么需要
        ----------
        用户要求（2026-11-12）：「包括有新进的也会自动触达」。

        一轮开始时挑好的名单是个**快照**，而一轮要跑十几分钟。
        期间新抓到的线索——尤其是刚在直播间问价的那种——
        要等到下一轮才被处理，转化窗口就过了。

        所以每处理一条之前重新看一眼队列：
        有**比当前这条更新**、且这轮还没碰过的人，就把他换到最前面先做。

        换下来的那条不丢，排到队尾，本轮照样会处理到（总数不变）。

        代价：每条一次 DB 查询（毫秒级）。
        换来的是：热线索几分钟内被触达，而不是等一整轮。
        """
        o = self.cfg.outreach
        try:
            fresh = self.st.pending_leads(
                intent_levels=list(o.intent_levels or []),
                stores=list(o.stores or []),
                min_score=float(getattr(o, "min_score", 0) or 0),
                sort_by=str(o.sort_by or "recent"),
                since=self._touch_since(),
                until=self._touch_until(),
            )
        except Exception as e:
            # ⚠ 这里不能静默：查询失败 = 插队功能整个失效，
            # 而外面看起来一切正常（只是新线索没被提前）。
            # 记一条日志，别让这种问题无声无息。
            self.log(f"  ⚠️ 插队检查失败（不影响本轮继续）: {str(e)[:80]}")
            return 0

        current = picked[idx] if idx < len(picked) else {}
        cur_hit = str(current.get("last_hit_at") or "")
        in_batch = {str(ld.get("display_id") or "") for ld in picked}
        dedupe_days = int(o.dedupe_days or 30)
        # 本轮「只处理这些抖音号」的名单（空 = 不限，见 run() 里的说明）
        only_set = getattr(self, "_only_set", set()) or set()
        skipped_by_only = 0
        # ⚠ 私信额度与「今天因私信发不出去而退回过」的名单 ——
        #   判据必须和「挑名单」那一步一致，否则两处标准打架
        #   （挑的时候放过它、插队的时候又顶它上来 → 它白占名额，
        #    真正能发的人被挤掉）。
        try:
            dm_left = self._dm_quota_left()
        except Exception:
            dm_left = 0
        try:
            dm_wait_today = self.st.dm_wait_display_ids_today()
        except Exception:
            dm_wait_today = set()
        skipped_no_dm_promote = 0

        for ld in fresh:
            did = str(ld.get("display_id") or "")
            if not did or did in in_batch:
                continue
            # ⚠ 2026-12-22：指定了名单时，插队只能在名单里插。
            #
            # 不加这道闸的后果（实测复现）：
            #   run(limit=1, only=["A"]) → 名单里只有 A，
            #   插队却把更新的 B 换上来、同时 pop 掉 A →
            #   **实际处理了 B，A 被静默跳过**（A 还留在 pending，但没人知道）。
            #
            # 即时触达线上跑的就是 run(limit=1, only=[did]) → 同一个坑：
            # 新线索会被更新的线索顶掉，错失即时触达窗口。
            if only_set and did.lower() not in only_set:
                skipped_by_only += 1
                continue
            # ⚠ 别插队「搜不到」的人（2026-11-13 现场踩到的坑）
            #
            # 插队只看「谁更新」，不看状态。而这些号 last_hit_at 最晚
            # （今天还在直播间被抓到），于是每次都被顶到队头——
            # 而它们在抖音上根本搜不到，插队 = 每轮第一个就去搜一个不存在的人。
            #
            # 实测 2026-11-13 下午：连着两轮「发 0　跳过 5」，13 分钟一条没发出去，
            # 队列里真正能触达的人排在第 30 位，一轮都轮不到。
            if ld.get("outreach_status") == STATUS_NOT_FOUND:
                continue
            # ⚠⚠ 别插队「私信额度用完、注定失败」的人（2026-12-24 生产实测）
            #
            #   插队只看「谁更新」→ 这些号的 last_hit_at 最晚
            #   （今天还在直播间被抓到）→ 每次都被顶到队头。
            #   而它们**这轮根本发不出去**（没作品 + 私信额度用完 =
            #   没有任何动作能发出去）→ 每轮第一个就去开主页搜人，
            #   最后又退回队列 → **白花 30 秒，还把真正能发的人挤掉了**。
            #
            #   实测：批次里 #1835（有作品、能留言）一直排不上，
            #   因为每轮都被 last_hit_at 更晚、但注定失败的 Chills 插队顶掉。
            #
            #   判据要和「挑名单」那一步**完全一致**（同一天的事实），
            #   否则两处标准不一致，就会互相打架。
            if dm_left <= 0 and str(did) in dm_wait_today:
                skipped_no_dm_promote += 1
                continue
            # 30 天内真的发出去过的不再打扰
            try:
                if self.st.recent_touch_days(did, dedupe_days):
                    continue
            except Exception:
                pass
            # 只提升「比当前这条更新」的——把老的换上来没意义
            hit = str(ld.get("last_hit_at") or "")
            if cur_hit and hit and hit <= cur_hit:
                continue
            # 换上去：**总数不变**（轮次上限不能被插队撑破）
            # 插入到当前这条前面，被挤下来的顺延到本轮后面；
            # 队尾那条本轮不做（它还是 pending，下轮会被重新挑中）。
            picked.insert(idx, ld)
            picked.pop()
            self.log(
                f"  ⏫ 新进来的线索插到前面：{did}　{ld.get('nickname') or ''}"
            )
            if skipped_by_only:
                self.log(f"     （另有 {skipped_by_only} 条不在本轮指定名单里，没插队）")
            if skipped_no_dm_promote:
                self.log(f"     （另有 {skipped_no_dm_promote} 条私信额度用完，这轮发不出去，没插队）")
            return 1
        if skipped_by_only:
            self.log(f"  ⏫ 插队已跳过 {skipped_by_only} 条（不在本轮指定的名单里）")
        if skipped_no_dm_promote:
            self.log(f"  ⏫ 插队已跳过 {skipped_no_dm_promote} 条（私信额度用完，这轮发不出去）")
        return 0

    def _post_with_human_help(self, dy: Douyin, aweme_id: str, text: str,
                              lead: dict) -> dict:
        """发评论；如果抖音要人工验证，就叫人，处理完再发

        为什么要有这一层
        ----------------
        抖音发评论时可能弹「身份验证」（短信验证码 / 扫码），
        这时评论**根本没发出去**。如果只是抛异常让整轮结束，
        这条线索就白跑了——人验完了，评论还是没发。

        所以：叫人 → 等他验完 → **先回查**评论到底发出去没有：
        - 发出去了（验证通过后抖音自动提交）→ 直接算成功
        - 没发出去 → 补发一次

        为什么要先回查再补发：重复评论在抖音是明确的限流/封号风险。
        """
        for _attempt in (1, 2):
            try:
                return dy.post_comment(aweme_id, text)
            except RiskControl as e:
                if normalize_kind(getattr(e, "kind", "")) != KIND_VERIFY:
                    raise
                # 要人工验证 → 叫人
                self.stop_reason = f"触发风控：{e}"
                self._stop_kind = KIND_VERIFY
                self.log(f"🛑 {self.stop_reason}")
                self._emit(type="risk", lead=lead, error=str(e), kind=KIND_VERIFY)
                self._bring_window_back()
                self._notify_risk(KIND_VERIFY, str(e), lead)
                if not self._wait_for_human(str(e)):
                    raise DouyinError(f"验证码未人工处理：{e}") from e
                self.stop_reason = ""
                self._stop_kind = ""

                # ⚠️ 必须清掉「要验证」状态！
                # 不清的话它会一直挂着，下一条线索**刚开跑就被拦死**
                # （实测 2026-11-11：验证完第 1 条，第 2 条在搜索阶段就停了）。
                try:
                    dy.clear_verify()
                except Exception:
                    pass

                # 验证完了：这条评论到底发出去了没有？
                found = False
                try:
                    chk = dy.check_comment(aweme_id, text, nickname=None, scrolls=4)
                    found = bool(chk.get("found"))
                except Exception as e:
                    self.log(f"  （回查出错：{str(e)[:60]}）")
                if found:
                    self.log("  ✓ 验证通过，回查发现评论已经发出去了")
                    return {"ok": True, "status_code": 0, "verified": True}
                # 没发出去 → 补发一次
                self.log("  ↻ 验证通过了，但评论没发出去，补发一次")
                continue
        return {"ok": False, "status_code": -1, "msg": "验证后仍没能发出评论"}

    def _cache_sec_uids(self, dy: Douyin, lead: dict) -> None:
        """把定位到的 sec_uid 存下来（下次就不用再搜索了）

        为什么值得专门做（2026-11-12）：
        抖音 web 端搜索接口会**静默限流**——不报错、不提示，
        就是给你一个空的 user_list。首页推荐流完全正常，
        手机 App 也能搜到同一个号，只有 web 端搜索这一条路被掐了。

        搜索次数本身就是被限流的资源，所以能省就省：
          1. 目标自己的 sec_uid 存下来 → 下次直接开主页
          2. 这一页里其他用户的 sec_uid 也存下来（抖音一次返回十几个）
             → 线索池里**同名同号**的那些以后也不用搜了

        存的是「查表用的技术缓存」，不碰 outreach_status，
        所以干跑时也存（干跑要跑跟真发一样的路径才有参考价值）。
        """
        sec_uid = str(lead.get("sec_uid") or "").strip()
        if sec_uid:
            try:
                self.st.set_sec_uid(lead["id"], sec_uid, lead.get("nickname") or "")
            except Exception as e:
                self.log(f"  （缓存 sec_uid 失败：{str(e).splitlines()[0][:60]}）")
        mapping: dict[str, str] = {}
        for u in (getattr(dy, "last_search_users", None) or []):
            if not isinstance(u, dict):
                continue
            su = str(u.get("sec_uid") or "").strip()
            if not su:
                continue
            for key in (u.get("unique_id"), u.get("short_id")):
                k = str(key or "").strip()
                if k:
                    mapping.setdefault(k, su)
        if not mapping:
            return
        try:
            n = self.st.cache_sec_uid_map(mapping)
            if n:
                self.log(f"  💾 顺手缓存了 {n} 条线索的 sec_uid（以后不用再搜这些号）")
        except Exception as e:
            self.log(f"  （批量缓存 sec_uid 失败：{str(e).splitlines()[0][:60]}）")

    def _harvest_profile_contact(self, info: dict, lead: dict) -> None:
        """从抖音主页简介里补联系方式

        为什么要有这一步（用户 2026-11-13 要求）：
        有些客户**不在弹幕里留电话**，直接把自己的联系方式写在**个人简介**里。
        弹幕里没有联系方式 ≠ 这个人没法联系 —— 只看弹幕会漏掉一大半。

        合并规则（跟弹幕来源的联系方式放一起）：
        - 简介里的**同类**联系方式**不覆盖**弹幕里已有的
          （弹幕是客户当场说的，更贴近这次问价；简介只负责「补」）
        - 简介里的**不同类**（弹幕给了电话、简介给了微信）→ 追加，两个都留着

        简介本身如果是广告引流（"加微信了解"那种），**照样记**：
        那个微信号是他本人的，是真是同行让销售自己看内容判断，
        程序替他们做主反而会漏掉真客户。
        """
        signature = str(info.get("signature") or "").strip()
        if not signature:
            return
        c = extract_contacts([signature])
        if not c.has_contact:
            return
        try:
            changed, m_type, m_value = self.st.set_contact(
                lead["id"], c.contact_type, c.value, prefer_new_same_type=False)
        except Exception as e:
            self.log(f"  （写联系方式失败：{str(e)[:60]}）")
            return
        if not changed:
            # 联系方式本来就有（而且类型一样）→ 不用动，也不用同步飞书
            self.log(f"  📞 简介里有联系方式，但已有的是同类型，保留原来的：{m_value}")
            return
        lead["contact_type"] = m_type
        lead["contact_value"] = m_value
        hint = "（像是引流内容，销售自己判断）" if c.is_spam else ""
        self.log(f"  📞 简介里有联系方式：{m_value}{hint}")
        # 同步飞书「联系方式」列（异步写，不阻塞触达）
        record_id = lead.get("bitable_record_id") or ""
        if record_id:
            self._feishu.push(record_id, {"联系方式": m_value})

        # ---- 简介里的**新电话** → 飞书告警（用户 2026-12-13 要求）----
        #
        # 简介来源的电话以前只在飞书表的「联系方式」列里躺着，
        # **没人会主动去看那一列** —— 电话是最值钱的线索（能马上打），
        # 必须主动推给用户。
        #
        # 这里天然就是「新的」：``set_contact`` 返回 changed=True，
        # 说明这个类型以前**没有**（同类不覆盖、不同类才追加）。
        self._notify_profile_phone(lead, c)

    def _notify_profile_phone(self, lead: dict, c) -> None:
        """简介里拿到新电话 → 告警群 @ 一下（失败只记日志，不影响触达）"""
        try:
            if not getattr(self.cfg.notify, "alert_new_phone", True):
                return
            phone = getattr(c, "phone", "") or ""
            if not phone:
                return
            from ..notify.alerts import notify_new_phone

            ok, err = _run_coro_blocking(
                notify_new_phone(
                    phone=phone,
                    nickname=lead.get("nickname") or "",
                    display_id=lead.get("display_id") or "",
                    intent_level=lead.get("intent_level") or "",
                    source=f"主页简介（{lead.get('monitor_name') or '未知直播间'}）",
                    comment="",
                ),
                timeout=30,
            )
            if ok:
                self.log(f"  📞 新电话已通知：{phone}")
            else:
                self.log(f"  （新电话通知没发出去：{err}）")
        except Exception as e:
            self.log(f"  （新电话通知异常：{str(e)[:60]}）")

    # ============================================================
    # 私信兜底：没作品 → 改发私信
    # ============================================================
    #
    # 用户 2026-11-14：「如果一个抖音号没有作品，那就发私信」。
    #
    # 为什么这个兜底值得做：
    #   留言的载体是**作品**。没作品（作品数 0，或作品全是私密）的人
    #   压根没法留言 —— 以前一律「跳过」，等于白捡的客户白丢掉。
    #   而这些人**确实在直播间问过价**，私信照样发得出去。
    #
    # 为什么私信的额度/间隔/熔断要跟留言**分开**：
    #   陌生人私信是抖音管得最严的动作（对方回复/关注前只能发一条，
    #   内容还会被审核、可能进「陌生人消息」列表对方暂时看不到）。
    #   跟留言共用额度 → 留言跑满的同时把私信也发出去 → 私信功能被限
    #   → 连留言一起废。

    def _dm_quota_left(self) -> int:
        """今天还能发多少条私信"""
        o = self.cfg.outreach
        limit = int(getattr(o, "dm_daily_limit", 10) or 0)
        if limit <= 0:
            return 0
        try:
            return max(0, limit - self.st.dm_sent_today())
        except Exception:
            return 0

    def _fallback_to_dm(self, dy: Douyin, lead: dict, summary: dict,
                        why: str = "") -> None:
        """没作品 → 改发私信

        失败了就退回「跳过」（终态，留给人工）——
        跟「没搜到人」不一样，私信发不出去通常是对方关了私信，
        重试也没用。

        【2026-11-15 修正】失败要**分清是谁的问题**：

          对方主页上没有「私信」按钮 → 对方关了私信 → 这条永远发不出去
            → 跳过这条，**不计数、不停手**（账号好得很）
          输入框没渲染 / 内容没输进去 → 我们自己的环境问题
            → 跳过这条，**不计数、不停手**
          平台把私信拦了（页面提示限流/操作频繁）
            → **只有这一种**才可能是账号被限流 → 连续 N 次才暂停私信通道

        以前不分这三种，连续 2 条失败就「判定私信被限」并**停掉整个触达**：
        2026-11-15 实测那 4 条失败全是「对方关了私信」，
        而停手之后评论照样连发 3 条全成功 —— 停手纯属白停。
        """
        o = self.cfg.outreach
        dry = self._dry

        # ---- 私信通道暂停中？（平台把私信限了）----
        # 只停私信，**评论照发** —— 这跟「私信被限会连留言一起废」正好相反：
        # 陌生人私信和评论是两个通道，账号被限私信不代表评论也发不出去。
        #
        # ⚠ 2026-11-27：这里以前抛 NoWorks → 线索被判 skipped 终态 →
        #   这人就**再也不会被留言**了。而私信被限是我们这边的临时状态，
        #   跟这个人能不能联系没关系 → 属于冤案。
        #   改成 DmUnavailable → 退回 pending 等冷却过去再来。
        if self._dm_paused_until > time.time():
            left_min = int((self._dm_paused_until - time.time()) // 60) + 1
            self.log(f"  ⏭️ 私信通道暂停中（还剩 {left_min} 分钟），"
                     "这条退回队列等私信恢复，**留言通道不受影响**")
            raise DmUnavailable(
                f"{why}；私信通道暂停中（抖音把私信限了，还剩 {left_min} 分钟）".strip("；")
            )

        # 记下「这个人确认没作品」。
        #
        # ⚠ 2026-11-26：这个标记**不再用来跳过作品列表**。
        #   以前靠它「下次直接转私信」，而那个标记有 64% 是误判
        #   （抖音把作品接口降级成「200 + 0 字节」，我们把「抓不到」当成了「没有」）
        #   → 有作品的老客户被私信顶掉、再也不会留言。
        #   现在每次都以**本次实际抓取结果**为准；这个标记只留作记录。
        try:
            self.st.mark_no_works(lead["id"], True)
            lead["no_works"] = 1
        except Exception:
            pass

        if not bool(getattr(o, "dm_fallback", True)):
            raise NoWorks(why or "该用户没有公开作品")

        # ---- 额度 ----
        #
        # ⚠ 2026-11-27：以前这里抛 NoWorks → 线索被判 skipped 终态，
        #   这个人就**再也不会被留言**了。可私信额度用完是**今天额度到头了**，
        #   跟这个人能不能联系没关系 → 冤案。
        #   改成 DmUnavailable → 退回 pending，明天额度有了再来。
        #
        # ⚠⚠ 另一个坑：**dm_daily_limit <= 0 不是「今天发完了」，是「私信关了」**
        #   （配置成 0 / 负数 = 不发私信）。
        #   这两种必须分开，否则关掉私信的机器上，
        #   每条「没作品」的线索都会永远退回队列 → 队列被塞满、永远转不完。
        #   私信关掉了 + 没作品 → **确实没渠道了** → 跳过是对的。
        dm_limit = int(getattr(o, "dm_daily_limit", 20) or 0)
        if dm_limit <= 0:
            self.log(f"  ⏭️ 没有作品，而且私信已关闭（dm_daily_limit={dm_limit}）"
                     f"—— 这条没有可用的触达渠道，跳过")
            raise NoWorks(f"{why}；私信已关闭（dm_daily_limit={dm_limit}）".strip("；"))
        left = self._dm_quota_left()
        if left <= 0:
            self.log(f"  ⏭️ 没有作品，今天的私信额度用完了（{dm_limit} 条），"
                     "这条退回队列等明天，**留言通道不受影响**")
            raise DmUnavailable(f"{why}；私信额度已用完（今天 {dm_limit} 条）".strip("；"))

        # ---- 私密账号：先认出来，销售那边要区别对待 ----
        #
        # ⚠ 发送**前**的判断只作参考：这时页面可能还停在搜索结果页，
        #   搜索结果页上没有「私密账号」那行字 → 会判成「不是」。
        #   真正准的判断在 ``send_dm`` 里（它一定打开过对方主页）。
        private = self._detect_private_account(dy, lead)

        # ---- 话术（私信版：120 字，一次说清来意）----
        c = self.cw.generate(self._as_copywriter_lead(lead), channel="dm")
        if not c.get("ok"):
            raise NoWorks(f"{why}；私信文案不合格：{c.get('reason')}")
        text = c["text"]
        self.log(f"  ✍️ [私信/{c['template_id']}] {text}")

        if dry:
            self.st.add_touch(
                lead_id=lead["id"], record_id=lead.get("bitable_record_id") or "",
                display_id=lead["display_id"], nickname=lead.get("nickname") or "",
                sec_uid=lead["sec_uid"], comment_text=text,
                template_id=c["template_id"], channel="dm", status="dry_run",
            )
            summary["dry"] += 1
            self._emit(type="dry", lead=lead, text=text)
            self.log("  🧪 干跑，不发送、不回写")
            return

        # ---- 发 ----
        self.log(f"  💬 没有作品，改发私信（今天还剩 {left} 条额度）")
        res = dy.send_dm(lead["sec_uid"], text)
        # 发送过程一定打开过对方主页 → 这时的私密判断才是准的
        if res.get("is_private"):
            private = True
            lead["is_private_account"] = True
        if not res.get("ok"):
            # 【2026-11-15】分清是谁的问题 —— 只有「平台拦了」才可能是我们被限流
            fail_kind = res.get("kind") or DM_FAIL_BLOCKED
            msg = str(res.get("msg") or "")
            if fail_kind == DM_FAIL_TARGET:
                self.log(f"  ⏭️ 私信发不出去：{msg}"
                         f"（对方侧的问题，账号没事，这条跳过）")
            elif fail_kind == DM_FAIL_ENV:
                # 我们自己的环境问题（输入框没渲染 / 内容没输进去）→ **临时**，
                # 这条退回队列下次再来，不能判死（对方没问题，是我们没发出去）
                self.log(f"  ⏭️ 私信发不出去：{msg}"
                         f"（我们自己的环境问题，这条退回队列，**留言通道不受影响**）")
            else:
                # 跨轮累计（存 DB）——worker 每轮都新建，
                # 只放内存的话「连续 N 条被拦」的熔断永远触发不了
                try:
                    self._dm_failed = int(self.st.bump_dm_fail())
                except Exception:
                    self._dm_failed += 1
                self.log(f"  ❌ 私信被拦：{msg}"
                         f"（连续 {self._dm_failed} 次，账号的私信功能可能被限）")

            self.st.add_touch(
                lead_id=lead["id"], record_id=lead.get("bitable_record_id") or "",
                display_id=lead["display_id"], nickname=lead.get("nickname") or "",
                sec_uid=lead["sec_uid"], comment_text=text,
                template_id=c["template_id"], channel="dm", status="failed",
                error=msg[:200],
            )
            if fail_kind == DM_FAIL_BLOCKED:
                thr = int(getattr(o, "dm_fail_threshold", 2) or 2)
                if self._dm_failed >= thr:
                    # 只暂停**私信通道**，整个触达不停 —— 评论是另一个通道，
                    # 账号被限私信不代表评论也发不出去。
                    pause_min = int(getattr(o, "dm_pause_minutes", 60) or 60)
                    self._dm_paused_until = time.time() + pause_min * 60
                    # 写进 DB：worker 每轮都新建，只放内存的话
                    # 这个「暂停 60 分钟」下一轮就失效了（2026-11-27 修）
                    try:
                        self.st.set_dm_pause_until(self._dm_paused_until)
                    except Exception:
                        pass
                    self._dm_failed = 0
                    try:
                        self.st.clear_dm_fail()
                    except Exception:
                        pass
                    reason = (f"连续 {thr} 条私信被平台拦了，私信功能多半被限了，"
                              f"已暂停私信 {pause_min} 分钟（**评论照发，不影响留言**）")
                    self.log(f"  🛑 {reason}")
                    self._emit(type="risk", lead=lead, error=reason, kind=KIND_DM)
                    self._notify_risk(KIND_DM, reason, lead)
            # ⚠ 2026-11-27：失败要**分清是暂时还是永久**（用户要求：
            #   「私信可以设置上限，但是私信停了，触达不要停」）。
            #
            #   对方关了私信（DM_FAIL_TARGET）→ **永久** → 跳过是对的，
            #     这个人我们永远发不出私信，留给人工。
            #   我们环境的问题 / 平台把私信限了（ENV / BLOCKED）→ **暂时** →
            #     以前抛 NoWorks → skipped 终态 → 这人就再也不会被联系了，
            #     而私信停是我们这边的状态，跟这个人没关系 → 冤案。
            #     改成 DmUnavailable → 退回 pending，私信恢复后还能再试。
            if fail_kind == DM_FAIL_TARGET:
                raise NoWorks(f"{why}；私信也没发出去（{msg}）".strip("；"))
            raise DmUnavailable(f"{why}；私信暂时发不出去（{msg}）".strip("；"))

        # ---- 成功 ----
        self._dm_failed = 0
        try:
            self.st.clear_dm_fail()
        except Exception:
            pass
        # 私信发得出去 → 通道是好的 → 解除暂停
        try:
            self.st.clear_dm_pause()
            self._dm_paused_until = 0.0
        except Exception:
            pass
        self.st.add_touch(
            lead_id=lead["id"], record_id=lead.get("bitable_record_id") or "",
            display_id=lead["display_id"], nickname=lead.get("nickname") or "",
            sec_uid=lead["sec_uid"], comment_text=text,
            template_id=c["template_id"], channel="dm", status="sent",
        )
        summary["messaged"] = summary.get("messaged", 0) + 1
        self._last_channel = "dm"
        note = "已私信（对方需通过陌生人消息才能看到）"
        if private:
            note += "；私密账号·网页版加不了好友，销售要用抖音 App 手动加"
        self._set_status(lead, STATUS_MESSAGED, note)
        self._emit(type="messaged", lead=lead, text=text)
        self.log(f"  ✅ 已私信（陌生人消息，对方通过后才互看得到）")
        if private:
            self.log("  🔒 这是私密账号：网页版没有「加好友」按钮，"
                     "需要销售用抖音 App 手动加好友")

    def _detect_private_account(self, dy: Douyin, lead: dict) -> bool:
        """这个人是不是「私密账号」（作品设为仅自己可见）

        怎么判（2026-11-14 实测）：
        - 主页上有一行字「**私密账号**」→ 就是它
        - **没有**「加好友 / 添加朋友」按钮 —— 抖音的好友功能只在 App 里，
          网页版根本没有这个入口（实测 8 个主页 0 个有）。
          所以「加好友」这条路在当前架构下走不通，
          私密账号只能靠私信 + 销售手动用 App 加。

        判据要**精确匹配**：页面上还有「私密作品」这类别的文案，
        跟「私密账号」不是一回事。

        ⚠ 必须在**用户主页**上判才有意义 —— 搜索结果页上没有那行字，
        判了就是「不是」。所以 send_dm 打开主页之后还会再判一次。
        """
        sec = str(lead.get("sec_uid") or "").strip()
        if not sec:
            return False
        try:
            is_private = bool(dy.detect_private_account())
        except Exception:
            return False
        if is_private:
            lead["is_private_account"] = True
            self.log("  🔒 私密账号（作品仅自己可见，网页版没法留言）")
            return True
        return False

    def _handle_one(self, dy: Douyin, lead: dict, summary: dict) -> None:
        """处理一条线索：找人 → 挑作品 → 生成话术 → 发送 → 回查

        没作品的人走**私信兜底**（见 ``_fallback_to_dm``）。
        """
        o = self.cfg.outreach
        dry = self._dry

        # ---- 逐阶段计时 ----
        #
        # 为什么加这个：一轮触达要十几分钟，光看「⏳ 等 62s」这种日志
        # 根本看不出时间花在哪。以前只能靠翻日志猜，现在每条都直接报出来。
        t_lead = time.time()
        _stage = [t_lead]

        def _mark(name: str) -> None:
            now = time.time()
            self.log(f"     ⏱ {name} {now - _stage[0]:.1f}s")
            _stage[0] = now

        # a. 找人
        self._set_status(lead, STATUS_SEARCHING)
        known_sec = str(lead.get("sec_uid") or "").strip()
        if known_sec:
            # 已知 sec_uid → 直接开主页，**跳过搜索**。
            #
            # 为什么（2026-11-12）：抖音 web 端搜索接口会静默限流，
            # 不报错、不提示，就是给你一个空的 user_list；
            # 但主页 /user/{sec_uid} 完全不受影响。
            # 搜索次数本身就是被限流的资源，能省就省。
            info = dy.resolve_by_sec_uid(known_sec)
        else:
            info = dy.resolve(lead["display_id"], nickname=lead.get("nickname"))
        dy.check_risk()
        if not info:
            raise LeadNotFound("没搜到这个人（抖音号可能已改名/注销/被平台隐藏）")

        lead["nickname"] = info.get("nickname") or lead.get("nickname")
        lead["sec_uid"] = info.get("sec_uid") or known_sec
        self._set_status(lead, STATUS_FOUND)
        self.log(f"  ✓ 定位到 {lead['nickname']}（作品 {info.get('aweme_count')} 条）")
        # 顺手把这次搜索拿到的 sec_uid 都存下来（下次不用再搜）
        self._cache_sec_uids(dy, lead)
        # 简介里的联系方式（有人习惯把电话写在简介里，不在弹幕里说）
        self._harvest_profile_contact(info, lead)
        _mark("找人")

        # b. 挑作品
        #
        # ⚠⚠ 2026-11-26 改掉的一个真 bug（伤害面很大，务必别改回去）：
        #
        #   以前这里有两个「判他没作品」的口子：
        #     ① lead["no_works"] 历史标记 → 直接转私信（**连作品列表都不拉**）
        #     ② aweme_count == 0            → 直接转私信
        #   而 `fetch_works()` 返回空有**两种完全不同的含义**：
        #     · 真没作品（接口正常返回、列表就是空的）
        #     · **我们抓不到**（抖音把作品接口降级：HTTP 200 + 0 字节、页面也没渲染）
        #   以前两种都当成「没作品」→ 改发私信 + 永久标记 no_works。
        #
        #   后果（实测）：543 条线索被误判成「没作品」（抽样 14 条里 9 条实际有
        #   5~107 条作品），其中 23 条已经被私信消耗掉；而 no_works 标记让它们
        #   **再也不会去留言** —— 有视频的客户，就这样被私信顶掉了。
        #
        #   现在一律以**本次实际抓取结果**为准：
        #     抓到了作品 → 留言
        #     接口可信地说没有 → 私信（这才是真的没作品）
        #     抓不到 → 抛 WorksUnreachable 退回队列，**绝不私信消耗**
        #
        #   （顺带说明：快路径本来就已经把主页打开过、作品已缓存，
        #     这里再取一次不花额外时间，所以删掉 no_works 的跳过分支不亏。）
        works = dy.fetch_works(lead["sec_uid"], limit=20)
        dy.check_risk()
        wst = (getattr(dy, "last_works_fetch", None) or {}).get("status") or ""
        if wst != "failed":
            # 作品通道这次是通的 → 「连续抓不到」的计数清零
            # （跨轮累计的，通道一恢复就得清，否则下一条失败会被误报成
            #   「连续 N 次」——那个 N 里混着几小时前的老账）
            try:
                self.st.clear_works_fail()
            except Exception:
                pass
        work = self._pick_work(works)
        if not work:
            if wst == "failed":
                # 「抓不到」≠「没有」→ 退回队列等通道恢复，别私信消耗这条线索
                #
                # ⚠ 诊断**按对照账号的结论**来（2026-11-28 实测纠正）：
                #   之前是按 hits 猜的（hits=0 → 说是整个会话降级），
                #   但实测证明 hits=0 也可能发生在**会话完全正常**的时候
                #   （对照账号渲染正常、目标主页昵称也拿到了，
                #     只是作品 XHR 一次都没发出来）。
                #   → 判据只有一个：**对照账号（自家门店号）能不能渲染**。
                wst_ev = getattr(dy, "last_works_fetch", None) or {}
                _diag_kind = str(wst_ev.get("diag") or "")
                if _diag_kind == "session":
                    _diag = ("抖音把**整个会话**降级了（对照账号也打不开，"
                             "主页被换成「用户不存在」的壳页）")
                elif _diag_kind == "endpoint":
                    _diag = ("抖音没有给我们发作品列表的请求"
                             "（会话正常、资料能拿到，只有取作品这条路没响应）")
                else:
                    _diag = f"作品列表抓不到（{wst_ev.get('detail') or '没有可用响应'}）"
                raise WorksUnreachable(
                    f"作品列表抓不到（{_diag}）"
                    "—— 这条退回队列等通道恢复，不能当成「这个人没作品」",
                    diag=_diag_kind,
                )
            self._fallback_to_dm(dy, lead, summary, why="该用户没有可用的公开作品")
            return
        self.log(
            f"  ✓ 选中作品 {work['aweme_id']}　{(work.get('desc') or '')[:24]}"
        )
        _mark("挑作品")

        # c. 生成话术
        c = self.cw.generate(self._as_copywriter_lead(lead))
        if not c.get("ok"):
            raise DouyinError(f"文案不合格：{c.get('reason')}")
        text = c["text"]
        self.log(f"  ✍️ [{c['template_id']}] {text}")
        _mark("生成话术")

        if dry:
            self.st.add_touch(
                lead_id=lead["id"], record_id=lead.get("bitable_record_id") or "",
                display_id=lead["display_id"], nickname=lead.get("nickname") or "",
                sec_uid=lead["sec_uid"], aweme_id=work["aweme_id"],
                aweme_desc=work.get("desc"), comment_text=text,
                template_id=c["template_id"], status="dry_run",
            )
            summary["dry"] += 1
            self._emit(type="dry", lead=lead, text=text, work=work)
            self.log("  🧪 干跑，不发送、不回写")
            return

        # d. 发送
        res = self._post_with_human_help(dy, work["aweme_id"], text, lead)
        if not res.get("ok"):
            raise DouyinError(f"发送失败：{res.get('msg')}（code={res.get('status_code')}）")
        _mark("发送")

        touch_id = self.st.add_touch(
            lead_id=lead["id"], record_id=lead.get("bitable_record_id") or "",
            display_id=lead["display_id"], nickname=lead.get("nickname") or "",
            sec_uid=lead["sec_uid"], aweme_id=work["aweme_id"],
            aweme_desc=work.get("desc"), comment_text=text,
            template_id=c["template_id"], status="sent",
        )
        self.log(f"  ✅ 已留言（cid={res.get('comment_id')}）")

        # e. 回查：抖音会静默删/屏蔽营销评论，
        #    「点完发送没报错」不等于「评论真的在」。
        need_verify = bool(o.verify_after_post) and bool(res.get("unconfirmed"))
        if need_verify:
            self.log("  🔍 回查评论是否真的在页面上…")
            try:
                v = dy.check_comment(
                    work["aweme_id"], text, nickname=None, scrolls=int(o.verify_scrolls or 1)
                )
            except Exception as e:
                v = {"found": None, "total": 0}
                self.log(f"  （回查出错，按已发处理：{str(e)[:60]}）")
            _mark("回查")

            if v.get("found") is False:
                if res.get("comment_id"):
                    # 抖音收到了（有 cid）但没展示：多半是作者开了评论审核，
                    # 或者被判广告删了。这不算发送失败，记「待审核」，过一阵再回查。
                    self.st.mark_verified(touch_id, False, "评论已提交但未展示（作者审核/被判广告）",
                                           status="unshown")
                    self._set_status(lead, STATUS_COMMENTED, "已提交，评论区暂未展示")
                    summary["unshown"] = summary.get("unshown", 0) + 1
                    self.log("  ⚠️ 已提交但暂时不展示（大概率作者开了评论审核），稍后 verify 会再查")
                    self._emit(type="unshown", lead=lead, text=text)
                else:
                    self.st.mark_verified(touch_id, False, "无发送回执且回查不到，判定未发出",
                                           status="failed")
                    self._set_status(lead, STATUS_PENDING, "评论未发出，待重发")
                    summary["failed"] += 1
                    self.log("  ⚠️ 评论没发出去（无回执），已退回「待触达」")

                    # 抖音的**软风控**：页面不弹验证码、不提示「操作频繁」，
                    # 只是把评论静默吞掉——发送按钮点了、没报错、回查也没有。
                    # 单次可能是偶发，连续出现就是账号被限流了，
                    # 必须停手，不能继续发把号搞废。
                    self._silent_blocks += 1
                    thr = int(o.silent_block_threshold or 2)
                    self.log(f"  ⚠️ 静默拦截计数 {self._silent_blocks}/{thr}")
                    if self._silent_blocks >= thr:
                        raise RiskControl(
                            f"连续 {self._silent_blocks} 条评论发出去但页面看不到，"
                            f"判定账号被限流（软风控），已停手。冷却 "
                            f"{int(o.risk_cooldown_minutes or 120)} 分钟后再试"
                        )
                    self._emit(type="failed", lead=lead, error="回查未出现在评论区")
                    return
            if v.get("found"):
                self.st.mark_verified(touch_id, True, "发完回查确认在页面上")
                self.log(f"  ✓ 回查确认在页面上（读到 {v.get('total')} 条评论）")

        self._set_status(lead, STATUS_COMMENTED)
        summary["sent"] += 1
        self._last_channel = "comment"
        self._emit(type="sent", lead=lead, text=text, res=res)
        self.log(f"     ⏱ 本条合计 {time.time() - t_lead:.1f}s")

    @staticmethod
    def _as_copywriter_lead(lead: dict) -> dict:
        """兼容旧调用点"""
        return lead_to_copywriter_input(lead)

    # ================================================================
    # 浏览器
    # ================================================================

    def _page_ctx(self, profile_dir: pathlib.Path, headless: bool, session):
        """拿一个可用的页面：有常驻浏览器就复用，没有就自己开一个"""
        from contextlib import contextmanager

        # 窗口模式：background（看得见但在后面跑）/ offscreen（藏起来）/ visible
        mode = str(getattr(self.cfg.outreach, "window_mode", "background") or "background").strip()
        if mode not in ("background", "offscreen", "visible"):
            mode = "background"
        # 别下载视频（省流量省 CPU）。静音另有 JS 兜底，不依赖这一项。
        block_media = bool(getattr(self.cfg.outreach, "block_media", True))

        @contextmanager
        def _ctx():
            if session is not None and session.alive():
                page = session.page
                try:
                    page.goto("about:blank")
                    page.wait_for_timeout(300)
                except Exception:
                    pass
                yield page
                return
            # ⚠ slow_mo=0：以前是 120ms，也就是**每个** Playwright 动作都硬等
            #   120 毫秒。一条线索要走 40~60 个动作，光这一项就白等 5~7 秒。
            #   那个 120 是均匀延迟，既不像真人（真人快慢不均），
            #   又白白吃掉每条好几秒 —— 真人节奏靠代码里那些随机等待体现，
            #   不靠这个均匀延迟。
            with Browser(profile_dir, headless=headless, slow_mo=0,
                         window_mode=mode,
                         block_media=block_media) as (_c, page):
                yield page

        return _ctx()
